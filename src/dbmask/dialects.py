"""The dialect seam: everything PostgreSQL and MySQL do differently lives here.

Two real dialects justify this module and nothing else in dbmask gets an abstraction
layer. Raw `text()` is allowed here alone, always with bound parameters; identifiers are
never interpolated, they come from reflected `sa.Table` objects and go through
SQLAlchemy's quoting.

The batched UPDATE has two shapes because the databases do: PostgreSQL rewrites a whole
batch in one statement with `UPDATE ... FROM (VALUES ...)`, while MySQL has no portable
VALUES-in-UPDATE form and takes an executemany of UPDATE-by-primary-key instead.
"""

from __future__ import annotations

import hashlib
import heapq
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql import FromClause, Select

from .errors import DbmaskError, ErrorCode
from .logging import log_event

POSTGRESQL: Final = "postgresql"
MYSQL: Final = "mysql"
SUPPORTED_DIALECTS: Final = (POSTGRESQL, MYSQL)

# MySQL names the constraint in the message text only: "Duplicate entry '...' for key
# 'users.ix_users_email'", "Check constraint 'ck_x' is violated.", "... CONSTRAINT `fk_x`
# FOREIGN KEY ...". The duplicate entry quotes the row's value first, so only the last match
# is taken, and nothing else of the message is ever used.
_MYSQL_CONSTRAINT: Final = re.compile(r"(?:for key|constraint) [`']([^`']+)[`']", re.IGNORECASE)

_LOCK_PREFIX: Final = "dbmask:"
_MYSQL_LOCK_NAME_LIMIT: Final = 64


def require_supported(connection: Connection) -> str:
    """The dialect name, or E_CONFIG naming the two dbmask supports."""
    name = connection.dialect.name
    if name not in SUPPORTED_DIALECTS:
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            f'dialect "{name}" is not supported; dbmask supports '
            + " and ".join(SUPPORTED_DIALECTS),
        )
    return name


def constraint_name(exc: SQLAlchemyError) -> str | None:
    """The constraint a driver error names, if it names one. Never any other part of it.

    Driver messages can quote the refused row's values, so an error shown to the operator
    carries this name and the exception class, not the message.
    """
    original = getattr(exc, "orig", None)
    name = getattr(getattr(original, "diag", None), "constraint_name", None)
    if isinstance(name, str) and name:
        return name  # psycopg reports it as a structured field
    args: tuple[object, ...] = tuple(getattr(original, "args", ()))
    message = args[1] if len(args) >= 2 else None
    if isinstance(message, str):
        found = _MYSQL_CONSTRAINT.findall(message)
        if found:
            return str(found[-1])
    return None


def lock_key(database: str) -> int:
    """A stable signed 64-bit key for pg_try_advisory_lock, derived from the database name."""
    digest = hashlib.sha256((_LOCK_PREFIX + database).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def lock_name(database: str) -> str:
    """The MySQL lock name for a database, at most 64 characters as GET_LOCK requires.

    A name that fits is used as it is. A longer one is not cut short: two databases whose
    names share their first 57 characters (`..._eu_staging` and `..._us_staging`) would then
    share a lock, and a run on one would refuse to start while the other ran. It is replaced
    by a digest of the name instead.
    """
    name = _LOCK_PREFIX + database
    if len(name) <= _MYSQL_LOCK_NAME_LIMIT:
        return name
    digest = hashlib.sha256(database.encode("utf-8")).hexdigest()
    return (_LOCK_PREFIX + digest)[:_MYSQL_LOCK_NAME_LIMIT]


@contextmanager
def advisory_lock(connection: Connection, database: str) -> Iterator[None]:
    """Hold the single-runner lock for the whole run, or refuse with E_SAFETY.

    Both locks are session scoped, so they survive the per-batch commits and are released
    when this block exits or the connection dies. Zero wait by design: a second dbmask
    process must fail fast rather than queue behind a long destructive run.
    """
    dialect = require_supported(connection)
    if dialect == POSTGRESQL:
        acquire = sa.text("SELECT pg_try_advisory_lock(:key)")
        release = sa.text("SELECT pg_advisory_unlock(:key)")
        params: dict[str, object] = {"key": lock_key(database)}
    else:
        acquire = sa.text("SELECT GET_LOCK(:name, 0)")
        release = sa.text("SELECT RELEASE_LOCK(:name)")
        params = {"name": lock_name(database)}

    try:
        acquired = connection.execute(acquire, params).scalar()
        connection.rollback()
    except SQLAlchemyError as exc:
        raise DbmaskError(
            ErrorCode.E_MASK, f"could not take the dbmask lock ({type(exc).__name__})"
        ) from None
    if not acquired:
        raise DbmaskError(
            ErrorCode.E_SAFETY, "another dbmask process holds the lock on this database"
        )
    try:
        yield
    finally:
        try:
            connection.rollback()
            connection.execute(release, params)
            connection.rollback()
        except SQLAlchemyError as exc:
            # Losing the lock release is not worth masking the error that got us here:
            # the lock dies with the session anyway.
            log_event("mask.lock_release_failed", error=type(exc).__name__)


def partition_names(connection: Connection) -> frozenset[str]:
    """PostgreSQL partitions in the current schema; MySQL has none that are tables.

    The catalog lists a partition as a table of its own beside its partitioned parent. The
    parent's statements already reach every partition's rows, so a partition handled as a
    table too would be masked a second time, or pumped twice.
    """
    if connection.dialect.name != POSTGRESQL:
        return frozenset()
    names = connection.execute(
        sa.text(
            "SELECT c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relispartition AND n.nspname = current_schema()"
        )
    ).scalars()
    return frozenset(str(name) for name in names)


def inheritance_parents(connection: Connection) -> frozenset[str]:
    """PostgreSQL tables in the current schema that other tables inherit from (`INHERITS`).

    A plain statement on such a parent reaches every inheriting table's rows too: `SELECT`
    returns them and `UPDATE` rewrites them. Unlike a partition, the inheriting table has its
    own primary key and columns and is masked as a table of its own, so every statement
    dbmask runs on a parent names it `ONLY`. A partitioned parent is not one of these: it
    holds no rows of its own, and `ONLY` on it would see none.
    """
    if connection.dialect.name != POSTGRESQL:
        return frozenset()
    names = connection.execute(
        sa.text(
            "SELECT DISTINCT c.relname FROM pg_catalog.pg_inherits i "
            "JOIN pg_catalog.pg_class c ON c.oid = i.inhparent "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'r' AND n.nspname = current_schema()"
        )
    ).scalars()
    return frozenset(str(name) for name in names)


ONLY_HINT: Final = "ONLY"


def only_rows[T: tuple[Any, ...]](statement: Select[T], table: FromClause, only: bool) -> Select[T]:
    """`statement` reading `table`'s own rows alone when `only` (an inheritance parent)."""
    return statement.with_hint(table, ONLY_HINT, POSTGRESQL) if only else statement


@dataclass(frozen=True, slots=True)
class MaterializedView:
    """A PostgreSQL materialized view: a stored copy of its query's rows."""

    name: str
    # False for one created or refreshed WITH NO DATA: it holds no rows, real or masked.
    populated: bool
    # Only the owner (and, from PostgreSQL 17, a MAINTAIN grantee) may refresh it.
    refreshable: bool
    # Materialized views in this schema that it reads, directly or through plain views.
    depends_on: tuple[str, ...] = ()


# Each rewrite rule (a view's query) and the relations it reads, followed through plain views
# so a materialized view reading another one through a view still waits for it.
_VIEW_READS: Final = """
WITH RECURSIVE reads (view_oid, rel_oid) AS (
    SELECT r.ev_class, d.refobjid
    FROM pg_catalog.pg_rewrite r
    JOIN pg_catalog.pg_depend d
      ON d.classid = 'pg_catalog.pg_rewrite'::regclass AND d.objid = r.oid
     AND d.refclassid = 'pg_catalog.pg_class'::regclass AND d.refobjid <> r.ev_class
), matview_reads (matview_oid, rel_oid) AS (
    SELECT c.oid, reads.rel_oid
    FROM pg_catalog.pg_class c JOIN reads ON reads.view_oid = c.oid
    WHERE c.relkind = 'm'
  UNION
    SELECT matview_reads.matview_oid, reads.rel_oid
    FROM matview_reads
    JOIN pg_catalog.pg_class v ON v.oid = matview_reads.rel_oid AND v.relkind = 'v'
    JOIN reads ON reads.view_oid = v.oid
)
SELECT DISTINCT m.relname, d.relname
FROM matview_reads
JOIN pg_catalog.pg_class m ON m.oid = matview_reads.matview_oid
JOIN pg_catalog.pg_class d ON d.oid = matview_reads.rel_oid AND d.relkind = 'm'
WHERE m.relnamespace = d.relnamespace
  AND m.relnamespace = (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = current_schema())
"""

# PostgreSQL 17 lets a MAINTAIN grantee refresh too; older servers do not know the privilege.
_MAINTAIN_SINCE: Final = 170000


def materialized_views(connection: Connection) -> tuple[MaterializedView, ...]:
    """The current schema's materialized views, each after the views it reads.

    MySQL has none. A materialized view stores its query's rows: after the tables under it
    are masked it still holds the real ones until it is refreshed.
    """
    if connection.dialect.name != POSTGRESQL:
        return ()
    version = int(connection.execute(sa.text("SHOW server_version_num")).scalar_one())
    refreshable = "pg_catalog.pg_has_role(c.relowner, 'USAGE')"
    if version >= _MAINTAIN_SINCE:
        refreshable += " OR pg_catalog.has_table_privilege(c.oid, 'MAINTAIN')"
    rows = connection.execute(
        sa.text(
            f"SELECT c.relname, c.relispopulated, {refreshable} "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'm' AND n.nspname = current_schema()"
        )
    ).all()
    reads: dict[str, set[str]] = {str(row[0]): set() for row in rows}
    for view, dependency in connection.execute(sa.text(_VIEW_READS)).all():
        if view in reads and dependency in reads:
            reads[str(view)].add(str(dependency))
    views = {
        str(name): MaterializedView(
            str(name), bool(populated), bool(allowed), tuple(sorted(reads[str(name)]))
        )
        for name, populated, allowed in rows
    }
    return tuple(views[name] for name in _dependencies_first(reads))


def _dependencies_first(reads: dict[str, set[str]]) -> list[str]:
    """Names with each after every name it reads; ties alphabetical, so runs repeat."""
    waiting = {name: len(dependencies) for name, dependencies in reads.items()}
    readers: dict[str, list[str]] = {name: [] for name in reads}
    for name, dependencies in reads.items():
        for dependency in dependencies:
            readers[dependency].append(name)
    ready = [name for name, count in waiting.items() if count == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        name = heapq.heappop(ready)
        order.append(name)
        for reader in readers[name]:
            waiting[reader] -= 1
            if waiting[reader] == 0:
                heapq.heappush(ready, reader)
    # PostgreSQL refuses circular view definitions, so nothing is left over; if anything
    # were, it still gets refreshed rather than silently keeping its rows.
    return order + sorted(set(reads) - set(order))


def refresh_materialized_views(connection: Connection) -> list[str]:
    """Refresh every populated materialized view, dependencies first. Returns their names.

    One that holds no rows (WITH NO DATA) is left so: it holds nothing real, and populating
    it is not a masking decision. Runs in the caller's transaction; the caller commits.
    """
    refreshed: list[str] = []
    preparer = connection.dialect.identifier_preparer
    for view in materialized_views(connection):
        if not view.populated:
            continue
        try:
            connection.execute(
                sa.text(f"REFRESH MATERIALIZED VIEW {preparer.format_table(sa.table(view.name))}")
            )
        except SQLAlchemyError as exc:
            constraint = constraint_name(exc)
            detail = type(exc).__name__ + (f", constraint {constraint}" if constraint else "")
            raise DbmaskError(
                ErrorCode.E_MASK, f"refreshing materialized view {view.name} failed ({detail})"
            ) from None
        refreshed.append(view.name)
        log_event("run.matview_refreshed", view=view.name)
    return refreshed


def set_read_only(connection: Connection) -> None:
    """Make every later transaction on this session read-only, so verify cannot write.

    Session scoped on both databases, so it holds across the commits and rollbacks that
    follow. It is committed, not rolled back: PostgreSQL undoes a SET made inside a
    transaction that rolls back, which would leave the session writable without a word.
    """
    if require_supported(connection) == POSTGRESQL:
        statement = sa.text("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    else:
        statement = sa.text("SET SESSION TRANSACTION READ ONLY")
    connection.execute(statement)
    connection.commit()


def begin_snapshot(connection: Connection) -> bool:
    """Open one REPEATABLE READ transaction for every later read; True if it was opened.

    PostgreSQL takes the snapshot at the first query of that transaction and keeps it until
    the transaction ends, so a source read table by table still shows every table as of
    the same moment: a parent and the children referring to it always arrive together. MySQL
    is left as before, each table read in its own transaction.
    """
    if connection.dialect.name != POSTGRESQL:
        return False
    connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    return True


# What pg_export_snapshot() returns, e.g. 00000003-0000001B-1. Checked before it is written
# into SET TRANSACTION SNAPSHOT, which takes a literal and no bound parameter.
_SNAPSHOT_ID: Final = re.compile(r"[0-9A-F]+-[0-9A-F]+-[0-9]+")


def export_snapshot(connection: Connection) -> str | None:
    """The id of the snapshot transaction `begin_snapshot` opened, for `use_snapshot`, or None.

    Call it before the first read. A server that refuses to export one (PostgreSQL exports
    none from a subtransaction, so no savepoint can shield the refusal) has its transaction
    ended and a fresh snapshot transaction opened: the reads stay consistent with each
    other, the snapshot is only not shareable.
    """
    if connection.dialect.name != POSTGRESQL:
        return None
    try:
        value = str(connection.execute(sa.text("SELECT pg_export_snapshot()")).scalar_one())
    except SQLAlchemyError as exc:
        log_event("run.snapshot_not_exported", error=type(exc).__name__)
        connection.rollback()
        begin_snapshot(connection)
        return None
    return value if _SNAPSHOT_ID.fullmatch(value) else None


def use_snapshot(connection: Connection, snapshot: str) -> None:
    """Read this session's next transaction as of `snapshot`, which another session exported
    and still holds open (PostgreSQL)."""
    if not _SNAPSHOT_ID.fullmatch(snapshot):
        raise DbmaskError(ErrorCode.E_INTERNAL, "malformed snapshot id")
    connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    connection.execute(sa.text(f"SET TRANSACTION SNAPSHOT '{snapshot}'"))


def batch_select(
    table: sa.Table,
    pk_names: Sequence[str],
    column_names: Sequence[str],
    last_pk: Sequence[object] | None,
    limit: int,
    only: bool = False,
) -> Select[tuple[object, ...]]:
    """One batch of rows in primary key order, after `last_pk`.

    Composite primary keys use a row-value comparison, which both dialects support and
    which keeps the resume cursor to one comparison instead of an OR-chain per key column.
    `only` keeps an inheritance parent's batch to its own rows (see `inheritance_parents`).
    """
    pk_columns = [table.c[name] for name in pk_names]
    statement = only_rows(
        sa.select(*(table.c[name] for name in column_names)).order_by(*pk_columns).limit(limit),
        table,
        only,
    )
    if last_pk is None:
        return statement
    bounds = [
        sa.literal(value, type_=column.type)
        for column, value in zip(pk_columns, last_pk, strict=True)
    ]
    if len(pk_columns) == 1:
        return statement.where(pk_columns[0] > bounds[0])
    return statement.where(sa.tuple_(*pk_columns) > sa.tuple_(*bounds))


def update_batch(
    connection: Connection,
    table: sa.Table,
    pk_names: Sequence[str],
    masked_names: Sequence[str],
    rows: Sequence[Mapping[str, object]],
    only: bool = False,
) -> int:
    """Write one batch of masked rows, keyed by primary key. Returns rows written.

    `only` keeps the UPDATE off the rows of tables that inherit from this one, which carry
    keys of their own that can equal this table's (PostgreSQL; MySQL has no inheritance).
    """
    if not rows or not masked_names:
        return 0
    if connection.dialect.name == POSTGRESQL:
        return _update_from_values(connection, table, pk_names, masked_names, rows, only)
    return _update_executemany(connection, table, pk_names, masked_names, rows)


def _update_from_values(
    connection: Connection,
    table: sa.Table,
    pk_names: Sequence[str],
    masked_names: Sequence[str],
    rows: Sequence[Mapping[str, object]],
    only: bool,
) -> int:
    # A VALUES column holding nothing but NULL is typed `text`, and PostgreSQL will not
    # assign text to a date, timestamp, numeric, boolean or any other non-text column. Every
    # `null` rule produces exactly such a column (it is what init proposes for a date of
    # birth), so a column that is NULL throughout the batch is set to a literal NULL, which
    # takes the target column's own type, and is left out of VALUES.
    nulled = [name for name in masked_names if all(row[name] is None for row in rows)]
    carried = [name for name in masked_names if name not in nulled]
    names = [*pk_names, *carried]
    columns = [sa.column(f"c{index}", table.c[name].type) for index, name in enumerate(names)]
    batch = sa.values(*columns, name="dbmask_batch").data(
        [tuple(row[name] for name in names) for row in rows]
    )
    assignments: dict[str, object] = {
        name: batch.c[f"c{index}"] for index, name in enumerate(names) if index >= len(pk_names)
    }
    assignments.update({name: sa.null() for name in nulled})
    statement = (
        sa.update(table)
        .values(assignments)
        .where(
            sa.and_(*(table.c[name] == batch.c[f"c{index}"] for index, name in enumerate(pk_names)))
        )
    )
    if only:
        statement = statement.with_hint(ONLY_HINT, dialect_name=POSTGRESQL)
    return connection.execute(statement).rowcount


def _update_executemany(
    connection: Connection,
    table: sa.Table,
    pk_names: Sequence[str],
    masked_names: Sequence[str],
    rows: Sequence[Mapping[str, object]],
) -> int:
    statement = (
        sa.update(table)
        .where(
            sa.and_(
                *(
                    table.c[name] == sa.bindparam(f"dbmask_pk_{index}")
                    for index, name in enumerate(pk_names)
                )
            )
        )
        .values(
            {name: sa.bindparam(f"dbmask_v_{index}") for index, name in enumerate(masked_names)}
        )
    )
    parameters = [
        {
            **{f"dbmask_pk_{index}": row[name] for index, name in enumerate(pk_names)},
            **{f"dbmask_v_{index}": row[name] for index, name in enumerate(masked_names)},
        }
        for row in rows
    ]
    return connection.execute(statement, parameters).rowcount


def sync_sequences(connection: Connection, table: sa.Table) -> None:
    """Move each PostgreSQL sequence owned by `table` past the highest value now in it.

    Pumped rows carry their own keys, which a `serial` or identity column's sequence does
    not see, so the first row the staging app inserts afterwards would reuse key 1 and fail.
    MySQL's AUTO_INCREMENT already advances past explicit values, so it needs nothing.
    """
    if connection.dialect.name != POSTGRESQL:
        return
    qualified = connection.dialect.identifier_preparer.format_table(table)
    for column in table.columns:
        if not isinstance(column.type, sa.Integer):
            continue
        sequence = connection.execute(
            sa.text("SELECT pg_get_serial_sequence(:table, :column)"),
            {"table": qualified, "column": column.name},
        ).scalar()
        if sequence is None:
            continue
        highest = connection.execute(sa.select(sa.func.max(column))).scalar()
        if highest is not None:
            connection.execute(
                sa.text("SELECT setval(:sequence, :value)"),
                {"sequence": sequence, "value": highest},
            )
