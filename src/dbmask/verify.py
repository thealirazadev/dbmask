"""Consistency checks over a masked database: read-only, repeatable, counts only.

Five kinds of check, as designed in docs/architecture.md:

- `fk`: every declared foreign key, as an orphan scan (child rows whose non-NULL key has no
  parent row). Keys are `keep` in v1, so an orphan here means the copy was broken before or
  during the run, not by a strategy.
- `join`: every `[[verify.joins]]` pair, as the same orphan scan over the logical pair. The
  right side plays the child: a non-NULL right value that no left row carries is an orphan.
  This is the check that proves determinism kept the join.
- `unique`: every unique index covering a masked column, as a duplicate-group scan. The
  database enforces the index at write time; this re-check is what catches an index that was
  dropped or disabled for the load.
- `rowcount`: per configured table, `count(*)` against a source database, only when one is
  given.
- `matview`: every PostgreSQL materialized view that holds rows has to be one this user can
  refresh. A run refreshes them after writing the tables; one it cannot refresh keeps the rows
  it was built from, which on a masked copy are the real ones.

A PostgreSQL inheritance parent is scanned `ONLY`, over its own rows: its keys and indexes
do not cover the rows of the tables that inherit from it, which are checked as their own.

The orphan scans use NOT EXISTS rather than a LEFT JOIN, so a left side that is not unique
(logical join pairs carry no constraint) cannot multiply rows into a false count.

Nothing here reads a value into Python: every query returns one integer, and results carry
identifiers and counts only, so they are safe to log and to put in a report.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.selectable import NamedFromClause

from .config import JoinPair, MaskPlan
from .dialects import materialized_views, only_rows, set_read_only, use_snapshot
from .errors import DbmaskError, ErrorCode
from .introspect import ForeignKeyInfo, SchemaModel, UniqueIndexInfo
from .logging import log_event

CHECK_FK: Final = "fk"
CHECK_JOIN: Final = "join"
CHECK_UNIQUE: Final = "unique"
CHECK_ROWCOUNT: Final = "rowcount"
CHECK_MATVIEW: Final = "matview"

# Shown when a table the target has is missing from the source.
MISSING: Final = "missing"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One check's outcome: what was checked and the counts that decided it."""

    check: str
    fields: tuple[tuple[str, str | int], ...]
    passed: bool

    def log(self) -> None:
        event = "verify.check_passed" if self.passed else "verify.check_failed"
        log_event(event, check=self.check, **dict(self.fields))


@dataclass(frozen=True, slots=True)
class VerifyOutcome:
    results: tuple[CheckResult, ...]

    @property
    def failed(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if not result.passed)

    @property
    def passed(self) -> bool:
        return not self.failed

    def summary(self) -> str:
        """`1 of 9 checks failed` or `9 checks`, for the closing stdout or error line."""
        total = len(self.results)
        noun = "check" if total == 1 else "checks"
        if self.passed:
            return f"{total} {noun}"
        return f"{len(self.failed)} of {total} {noun} failed"


def require_join_columns(plan: MaskPlan, schema: SchemaModel) -> None:
    """A join pair naming a column the schema lacks is drift; `check` explains it in full."""
    for join in plan.joins:
        for table, column in (
            (join.left_table, join.left_column),
            (join.right_table, join.right_column),
        ):
            info = schema.tables.get(table)
            if info is None or column not in info.columns:
                raise DbmaskError(
                    ErrorCode.E_DRIFT,
                    f"verify join {join.label} references {table}.{column}, which is not in "
                    "the schema; run dbmask check",
                )


def verify_database(
    engine: Engine,
    plan: MaskPlan,
    schema: SchemaModel,
    source: Engine | None = None,
    source_snapshot: str | None = None,
) -> VerifyOutcome:
    """Run every check against `engine` (and `source` for row counts), logging each result.

    Both sessions are set read-only before the first query, so verify cannot write even if
    a future check is wrong. `source_snapshot`, the snapshot a pump read the source in, makes
    the source's row counts those of the rows that were pumped, even on a live source.
    """
    require_join_columns(plan, schema)
    results: list[CheckResult] = []
    with _read_only_session(engine, "the database") as connection:
        for result in _consistency_checks(connection, plan, schema):
            result.log()
            results.append(result)
        if source is not None:
            with _read_only_session(
                source, "the source database", source_snapshot
            ) as source_connection:
                for result in _rowcount_checks(connection, source_connection, plan, schema):
                    result.log()
                    results.append(result)
    return VerifyOutcome(tuple(results))


@contextmanager
def _read_only_session(
    engine: Engine, what: str, snapshot: str | None = None
) -> Iterator[Connection]:
    """A connection that cannot write, discarded afterwards instead of pooled.

    The read-only setting is session scoped, so returning the connection to the pool would
    hand a read-only session to the next caller of the same engine (the mask runner, when
    verification follows a run).
    """
    with engine.connect() as connection:
        try:
            try:
                set_read_only(connection)
                if snapshot is not None:
                    use_snapshot(connection, snapshot)
            except SQLAlchemyError as exc:
                raise DbmaskError(
                    ErrorCode.E_CONNECT,
                    f"could not open a read-only session on {what} ({type(exc).__name__})",
                ) from None
            yield connection
        finally:
            connection.invalidate()


def _consistency_checks(
    connection: Connection, plan: MaskPlan, schema: SchemaModel
) -> Iterator[CheckResult]:
    parents = schema.inheritance_parents
    for table_name in sorted(schema.tables):
        for key in schema.tables[table_name].foreign_keys:
            if key.referred_table not in schema.tables:
                # A key into another schema: the parent is outside what dbmask introspects.
                log_event("verify.check_skipped", check=CHECK_FK, fk=key.name, reason="parent")
                continue
            orphans = _count(connection, f"{CHECK_FK} {key.name}", fk_orphans(key, parents))
            yield CheckResult(CHECK_FK, (("fk", key.name), ("orphans", orphans)), orphans == 0)

    for join in plan.joins:
        orphans = _count(connection, f"{CHECK_JOIN} {join.label}", join_orphans(join, parents))
        yield CheckResult(CHECK_JOIN, (("pair", join.label), ("orphans", orphans)), orphans == 0)

    for table_name, index in _masked_unique_indexes(plan, schema):
        if index.expressions or not index.columns:
            # GROUP BY over the plain columns cannot reproduce an expression index; the
            # database still enforces it.
            log_event(
                "verify.check_skipped", check=CHECK_UNIQUE, index=index.name, reason="expression"
            )
            continue
        duplicates = _count(
            connection,
            f"{CHECK_UNIQUE} {index.name}",
            duplicate_groups(table_name, index.columns, table_name in parents),
        )
        yield CheckResult(
            CHECK_UNIQUE, (("index", index.name), ("duplicates", duplicates)), duplicates == 0
        )

    yield from _matview_checks(connection)


def _matview_checks(connection: Connection) -> Iterator[CheckResult]:
    """Populated materialized views, read from this database: a pump verifies its target,
    whose views are not the source schema's."""
    try:
        views = materialized_views(connection)
    except SQLAlchemyError as exc:
        raise DbmaskError(
            ErrorCode.E_INTERNAL,
            f"verify query for materialized views failed ({type(exc).__name__})",
        ) from None
    for view in views:
        if not view.populated:
            continue
        yield CheckResult(
            CHECK_MATVIEW,
            (("view", view.name), ("refreshable", "yes" if view.refreshable else "no")),
            view.refreshable,
        )


def _masked_unique_indexes(
    plan: MaskPlan, schema: SchemaModel
) -> Iterator[tuple[str, UniqueIndexInfo]]:
    """Each unique index covering at least one masked column, once, in a stable order."""
    for table_name in sorted(plan.tables):
        table = schema.tables.get(table_name)
        if table is None:
            continue
        masked = [
            name
            for name, rule in plan.tables[table_name].items()
            if rule.strategy != "keep" and name in table.columns
        ]
        for index in table.unique_indexes:
            if any(index.covers(name) for name in masked):
                yield table_name, index


def _rowcount_checks(
    target: Connection, source: Connection, plan: MaskPlan, schema: SchemaModel
) -> Iterator[CheckResult]:
    try:
        source_tables = set(sa.inspect(source).get_table_names())
    except SQLAlchemyError as exc:
        raise DbmaskError(
            ErrorCode.E_CONNECT,
            f"could not list the source database's tables ({type(exc).__name__})",
        ) from None
    for table_name in sorted(plan.tables):
        if table_name not in schema.tables:
            continue
        only = table_name in schema.inheritance_parents
        target_rows = _count(target, table_name, row_count(table_name, only))
        if table_name not in source_tables:
            yield CheckResult(
                CHECK_ROWCOUNT,
                (("table", table_name), ("source", MISSING), ("target", target_rows)),
                False,
            )
            continue
        source_rows = _count(source, table_name, row_count(table_name, only))
        yield CheckResult(
            CHECK_ROWCOUNT,
            (("table", table_name), ("source", source_rows), ("target", target_rows)),
            source_rows == target_rows,
        )


def _count(connection: Connection, label: str, statement: sa.Select[tuple[int]]) -> int:
    try:
        value = connection.execute(statement).scalar_one()
    except SQLAlchemyError as exc:
        # Only the class: a driver message can quote the statement and its bound values.
        raise DbmaskError(
            ErrorCode.E_INTERNAL,
            f"verify query for {label} failed ({type(exc).__name__})",
        ) from None
    return int(value)


def _table(name: str, columns: Sequence[str], alias: str) -> NamedFromClause:
    # Aliased so a self-referencing key (employees.manager_id -> employees.id) still has
    # two distinct sides in one statement.
    return sa.table(name, *(sa.column(column) for column in columns)).alias(alias)


def _orphans(
    child_table: str,
    child_columns: Sequence[str],
    parent_table: str,
    parent_columns: Sequence[str],
    parents: frozenset[str] = frozenset(),
) -> sa.Select[tuple[int]]:
    """Child rows whose key is fully non-NULL and matches no parent row.

    A key with any NULL column is not checked, which is MATCH SIMPLE, the default both
    databases apply to the foreign key itself. A side that is an inheritance parent (in
    `parents`) is read ONLY, as the foreign key itself reads it.
    """
    child = _table(child_table, child_columns, "dbmask_child")
    parent = _table(parent_table, parent_columns, "dbmask_parent")
    match = only_rows(
        sa.select(sa.literal(1))
        .select_from(parent)
        .where(
            *(
                parent.c[p_name] == child.c[c_name]
                for c_name, p_name in zip(child_columns, parent_columns, strict=True)
            )
        ),
        parent,
        parent_table in parents,
    ).exists()
    return only_rows(
        sa.select(sa.func.count())
        .select_from(child)
        .where(*(child.c[name].is_not(None) for name in child_columns), ~match),
        child,
        child_table in parents,
    )


def fk_orphans(key: ForeignKeyInfo, parents: frozenset[str] = frozenset()) -> sa.Select[tuple[int]]:
    return _orphans(key.table, key.columns, key.referred_table, key.referred_columns, parents)


def join_orphans(join: JoinPair, parents: frozenset[str] = frozenset()) -> sa.Select[tuple[int]]:
    return _orphans(
        join.right_table, (join.right_column,), join.left_table, (join.left_column,), parents
    )


def duplicate_groups(
    table_name: str, columns: Sequence[str], only: bool = False
) -> sa.Select[tuple[int]]:
    """Distinct key values held by more than one row. Rows with a NULL key part are exempt,
    as they are from the index itself."""
    table = _table(table_name, columns, "dbmask_t")
    keys = [table.c[name] for name in columns]
    groups = only_rows(
        sa.select(*keys)
        .where(*(key.is_not(None) for key in keys))
        .group_by(*keys)
        .having(sa.func.count() > 1),
        table,
        only,
    ).subquery("dbmask_groups")
    return sa.select(sa.func.count()).select_from(groups)


def row_count(table_name: str, only: bool = False) -> sa.Select[tuple[int]]:
    table = sa.table(table_name)
    return only_rows(sa.select(sa.func.count()).select_from(table), table, only)
