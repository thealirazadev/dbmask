"""Pump: stream rows from a read-only source, mask them in memory, insert into an empty target.

The source session is made read-only before the first row is read, so no code path here
can write to it. On PostgreSQL every table is read in one REPEATABLE READ transaction, so a
live source is copied as of a single moment and a child row never arrives without its
parent. Tables load parents first (foreign key order; `check` already refused a cycle),
each one streamed from a server-side cursor in primary key order and inserted in
`batch_size` chunks. Every chunk commits on its own: a pump that fails part way is not
resumed but re-run into a fresh target, so a table-wide transaction would buy nothing
except a long-lived transaction on the target.

Masking goes through the same StrategyEngine as `mask`, so a value pumped and the same
value masked in place come out identical.
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.dml import Insert

from . import __version__
from .audit import (
    MODE_PUMP,
    STATUS_COMPLETED,
    STATUS_FAILED,
    completed_run,
    ensure_tables,
    finish_run,
    incomplete_run,
    insert_run,
    secret_fingerprint,
    tables_exist,
    utcnow,
)
from .config import ColumnRule, MaskPlan
from .dialects import (
    advisory_lock,
    begin_snapshot,
    constraint_name,
    export_snapshot,
    only_rows,
    refresh_materialized_views,
    require_supported,
    set_read_only,
    sync_sequences,
    update_batch,
)
from .errors import DbmaskError, ErrorCode
from .introspect import SchemaModel, TableInfo
from .logging import log_event
from .strategies import StrategyEngine


class _OverridingInsert(Insert):
    """`INSERT ... OVERRIDING SYSTEM VALUE`: keeps explicit keys in GENERATED ALWAYS columns.

    PostgreSQL refuses any value for a `GENERATED ALWAYS AS IDENTITY` column unless the insert
    says so, and pumped rows must keep their source keys for their children's foreign keys.
    """

    inherit_cache = True


@compiles(_OverridingInsert, "postgresql")
def _compile_overriding_insert(
    element: _OverridingInsert, compiler: SQLCompiler, **kw: object
) -> str:
    # The clause sits between the column list and VALUES; the batched multi-row form
    # SQLAlchemy sends repeats only the VALUES tuple, so the clause stays in place.
    sql: str = compiler.visit_insert(element, **kw)
    return sql.replace(") VALUES (", ") OVERRIDING SYSTEM VALUE VALUES (", 1)


def _insert_for(table: sa.Table) -> Insert:
    """The INSERT for `table`, overriding identity columns that refuse explicit values."""
    if any(column.identity is not None and column.identity.always for column in table.columns):
        return _OverridingInsert(table)
    return sa.insert(table)


@dataclass(frozen=True)
class PumpResult:
    run_id: str
    rows_written: int
    tables_done: int
    # The source snapshot every table was read in, still open when `hold_snapshot` was asked
    # for, so verification can count the source's rows as of the same moment.
    snapshot: str | None = None


def load_order(schema: SchemaModel) -> list[str]:
    """Tables with every parent before its children; ties alphabetical, so runs repeat.

    A table left over after the sort sits on a foreign key cycle, which `check` reports
    for pump; it is refused here as well rather than loaded in an order that fails.
    """
    parents = {
        name: {
            key.referred_table
            for key in table.foreign_keys
            if key.referred_table in schema.tables and key.referred_table != name
        }
        for name, table in schema.tables.items()
    }
    children: dict[str, list[str]] = {name: [] for name in schema.tables}
    for name, referred in parents.items():
        for parent in referred:
            children[parent].append(name)
    waiting = {name: len(referred) for name, referred in parents.items()}
    ready = [name for name, count in waiting.items() if count == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        name = heapq.heappop(ready)
        order.append(name)
        for child in children[name]:
            waiting[child] -= 1
            if waiting[child] == 0:
                heapq.heappush(ready, child)
    if len(order) != len(schema.tables):
        stuck = sorted(set(schema.tables) - set(order))
        raise DbmaskError(
            ErrorCode.E_DRIFT,
            "foreign key cycle between " + ", ".join(stuck) + "; pump cannot order these tables",
        )
    return order


def target_drift(source: SchemaModel, target: SchemaModel) -> list[str]:
    """Where the target's tables and columns differ from the source's, by name only."""
    problems = [
        f"table {name} is missing in the target"
        for name in sorted(source.tables)
        if name not in target.tables
    ]
    problems += [
        f"table {name} exists only in the target"
        for name in sorted(target.tables)
        if name not in source.tables
    ]
    for name in sorted(set(source.tables) & set(target.tables)):
        source_columns = set(source.tables[name].columns)
        target_columns = set(target.tables[name].columns)
        problems += [
            f"column {name}.{column} is missing in the target"
            for column in sorted(source_columns - target_columns)
        ]
        problems += [
            f"column {name}.{column} exists only in the target"
            for column in sorted(target_columns - source_columns)
        ]
    return problems


def require_empty_target(target: Connection, schema: SchemaModel) -> None:
    """Refuse a target that holds any row or any earlier dbmask run.

    A partly filled target cannot be completed safely (rows would collide or be counted
    twice), so the operator empties it deliberately; dbmask never truncates anything.
    """
    filled = [
        name
        for name in sorted(schema.tables)
        if target.execute(sa.select(sa.literal(1)).select_from(sa.table(name)).limit(1)).first()
    ]
    target.rollback()
    if filled:
        raise DbmaskError(
            ErrorCode.E_SAFETY,
            "the pump target must be empty; these tables have rows: " + ", ".join(filled),
        )


def pump_plan(
    source: Connection,
    target: Connection,
    engine: StrategyEngine,
    plan: MaskPlan,
    schema: SchemaModel,
    secret: str,
    *,
    hold_snapshot: bool = False,
) -> PumpResult:
    """Copy every configured table from `source` to `target`, masked. `schema` is the source's.

    With `hold_snapshot`, a completed pump leaves the source transaction open and returns
    its snapshot id (PostgreSQL), and the caller ends it with `source.rollback()`.
    """
    require_supported(source)
    require_supported(target)
    order = load_order(schema)
    set_read_only(source)
    try:
        result = _pump(source, target, engine, plan, schema, secret, order)
    except BaseException:
        source.rollback()
        raise
    if not (hold_snapshot and result.snapshot):
        source.rollback()  # end the source snapshot
    return result


def _pump(
    source: Connection,
    target: Connection,
    engine: StrategyEngine,
    plan: MaskPlan,
    schema: SchemaModel,
    secret: str,
    order: list[str],
) -> PumpResult:
    with advisory_lock(target, target.engine.url.database or ""):
        # Both refusals come before the audit tables are created: a refused target is
        # left exactly as it was found.
        require_empty_target(target, schema)
        if tables_exist(target) and (completed_run(target) or incomplete_run(target)):
            raise DbmaskError(
                ErrorCode.E_SAFETY,
                "the pump target already records a dbmask run; recreate it empty",
            )
        ensure_tables(target)
        target.commit()

        run_id = str(uuid4())
        insert_run(
            target,
            run_id=run_id,
            mode=MODE_PUMP,
            tool_version=__version__,
            config_hash=plan.config_hash,
            fingerprint=secret_fingerprint(secret),
            locale=plan.locale,
            started_at=utcnow(),
        )
        target.commit()
        log_event("pump.started", run_id=run_id)

        written = 0
        try:
            one_snapshot = begin_snapshot(source)
            snapshot = export_snapshot(source) if one_snapshot else None
            for name in order:
                rows = _pump_table(source, target, engine, plan, schema, name, one_snapshot)
                written += rows
                log_event("pump.table_done", table=name, rows=rows)
            # A target materialized view that holds rows was built before the load; rebuild it
            # from the masked rows now in the target (it is committed with the audit row).
            refresh_materialized_views(target)
        except Exception as exc:
            target.rollback()
            # Chunks commit as they go, so the audit row records what the target now holds.
            committed = sum(
                _row_count(target, name, name in schema.inheritance_parents) for name in order
            )
            finish_run(target, run_id, STATUS_FAILED, committed)
            target.commit()
            log_event("pump.failed", run_id=run_id, rows=committed, error=type(exc).__name__)
            raise
        finish_run(target, run_id, STATUS_COMPLETED, written)
        target.commit()
        log_event("pump.completed", run_id=run_id, rows=written)
        return PumpResult(
            run_id=run_id, rows_written=written, tables_done=len(order), snapshot=snapshot
        )


def _self_references(info: TableInfo, rules: Mapping[str, ColumnRule]) -> list[str]:
    """Columns of foreign keys from `info` to itself that can be loaded in a second pass.

    Rows load in primary key order, so a row whose parent has a higher key (a manager hired
    after the report, a category re-parented under a newer one) would reach the target before
    its parent and fail the key. Such columns are written as NULL first and set once every row
    is in. Only nullable, non-key columns copied as they are qualify; any other self-reference
    is loaded in one pass as before.
    """
    deferred: list[str] = []
    for key in info.foreign_keys:
        if key.referred_table != info.name:
            continue
        columns = [info.columns[name] for name in key.columns if name in info.columns]
        if len(columns) != len(key.columns):
            continue
        if all(
            column.nullable
            and not column.generated
            and column.name not in info.primary_key
            and rules[column.name].strategy == "keep"
            for column in columns
        ):
            deferred.extend(name for name in key.columns if name not in deferred)
    return deferred


def _row_count(connection: Connection, name: str, only: bool) -> int:
    table = sa.table(name)
    statement = only_rows(sa.select(sa.func.count()).select_from(table), table, only)
    return int(connection.execute(statement).scalar_one())


def _pump_table(
    source: Connection,
    target: Connection,
    engine: StrategyEngine,
    plan: MaskPlan,
    schema: SchemaModel,
    name: str,
    one_snapshot: bool,
) -> int:
    rules = plan.tables[name]
    info = schema.tables[name]
    columns = list(info.columns)
    source_table = sa.Table(name, sa.MetaData(), autoload_with=source)
    target_table = sa.Table(name, sa.MetaData(), autoload_with=target)
    # An inheritance parent is read ONLY: the inheriting tables' rows are pumped as their own.
    statement = only_rows(
        sa.select(*(source_table.c[column] for column in columns)).order_by(
            *(source_table.c[column] for column in info.primary_key)
        ),
        source_table,
        name in schema.inheritance_parents,
    ).execution_options(yield_per=plan.settings.batch_size)
    # A generated column (GENERATED ALWAYS AS (...) STORED, or MySQL's generated columns)
    # takes no value at all: the target computes it from the masked columns it derives from.
    written = [column for column in columns if target_table.c[column].computed is None]
    deferred = [column for column in _self_references(info, rules) if column in written]
    only = name in schema.inheritance_parents
    insert = _insert_for(target_table)
    total = 0
    try:
        for chunk in source.execute(statement).partitions():
            originals = [dict(record._mapping) for record in chunk]
            rows = [
                {
                    column: (
                        None if column in deferred else engine.mask(rules[column], row[column], row)
                    )
                    for column in written
                }
                for row in originals
            ]
            target.execute(insert, rows)
            target.commit()
            total += len(rows)
            log_event("pump.batch_done", table=name, rows_in_batch=len(rows), rows_total=total)
        if deferred:
            _set_self_references(
                source,
                target,
                (source_table, target_table),
                info,
                deferred,
                only,
                plan.settings.batch_size,
            )
            log_event("pump.self_references_set", table=name, columns=len(deferred))
        sync_sequences(target, target_table)
        target.commit()
    except SQLAlchemyError as exc:
        # Only the class and the constraint name: a driver message can quote the row.
        constraint = constraint_name(exc)
        detail = type(exc).__name__ + (f", constraint {constraint}" if constraint else "")
        raise DbmaskError(ErrorCode.E_MASK, f"pumping table {name} failed ({detail})") from None
    finally:
        if not one_snapshot:
            source.rollback()  # end the read snapshot of this table
    return total


def _set_self_references(
    source: Connection,
    target: Connection,
    tables: tuple[sa.Table, sa.Table],
    info: TableInfo,
    deferred: list[str],
    only: bool,
    batch_size: int,
) -> None:
    """Second pass for `_self_references`: copy the deferred columns now that every row is in.

    Read in the same source transaction as the rows themselves, so the values match the rows
    that were loaded. The columns are `keep`, so they are written exactly as read.
    """
    source_table, target_table = tables
    pk = [source_table.c[column] for column in info.primary_key]
    statement = only_rows(
        sa.select(*pk, *(source_table.c[column] for column in deferred))
        .where(sa.or_(*(source_table.c[column].is_not(None) for column in deferred)))
        .order_by(*pk),
        source_table,
        only,
    ).execution_options(yield_per=batch_size)
    for chunk in source.execute(statement).partitions():
        rows = [dict(record._mapping) for record in chunk]
        update_batch(target, target_table, info.primary_key, deferred, rows, only)
        target.commit()
