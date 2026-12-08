"""Plan versus schema diff and strategy compatibility, as a list of findings.

This module is the whole of `check` and the preflight of every run, so a clean result
here is the promise that a run will get past its own preflight on the same schema.

Findings carry identifiers, constraint names and counts only. No cell value reaches a
finding message, and neither does the secret: findings are printed and logged, and that
output often ends up in CI logs.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Final

from .config import PLACEHOLDER_PATTERN, ColumnRule, MaskPlan, template_placeholders
from .errors import DbmaskError, ErrorCode
from .introspect import ColumnInfo, SchemaModel, TableInfo, pii_reason
from .strategies import max_output_length

SEVERITY_PII: Final = "pii-drift"
SEVERITY_DRIFT: Final = "drift"
SEVERITY_COMPAT: Final = "compat"

_SEVERITY_ORDER: Final = {SEVERITY_PII: 0, SEVERITY_DRIFT: 1, SEVERITY_COMPAT: 2}

MODE_MASK: Final = "mask"
MODE_PUMP: Final = "pump"
MODE_ALL: Final = "all"


@dataclass(frozen=True, slots=True)
class Finding:
    severity: str
    subject: str
    message: str

    def format(self, severity_width: int = 0, subject_width: int = 0) -> str:
        prefix = f"finding[{self.severity}]".ljust(len("finding[]") + severity_width + 2)
        return f"{prefix}{self.subject.ljust(subject_width)}  {self.message}"


def format_findings(findings: Sequence[Finding]) -> list[str]:
    """Aligned, greppable finding lines: `finding[SEVERITY]  subject  explanation`."""
    severity_width = max((len(f.severity) for f in findings), default=0)
    subject_width = max((len(f.subject) for f in findings), default=0)
    return [finding.format(severity_width, subject_width) for finding in findings]


def pii_count(findings: Sequence[Finding]) -> int:
    return sum(1 for finding in findings if finding.severity == SEVERITY_PII)


def check_database_name(plan: MaskPlan, database: str) -> None:
    """Refuse a database whose name fails the safety pattern, before anything is read."""
    if plan.database_name_pattern is None:
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            "safety.database_name_pattern is required before masking; add it to "
            f"{plan.path.name}",
        )
    if re.search(plan.database_name_pattern, database) is None:
        raise DbmaskError(
            ErrorCode.E_SAFETY,
            f'database "{database}" does not match safety.database_name_pattern '
            f'"{plan.database_name_pattern}"',
        )


def find_findings(plan: MaskPlan, schema: SchemaModel, mode: str = MODE_ALL) -> list[Finding]:
    """Every drift and compatibility problem, PII findings first, then drift, then compat."""
    findings = [
        *_drift(plan, schema),
        *_compatibility(plan, schema, mode),
        *_join_findings(plan, schema),
    ]
    return sorted(findings, key=lambda f: (_SEVERITY_ORDER[f.severity], f.subject))


def _drift(plan: MaskPlan, schema: SchemaModel) -> Iterator[Finding]:
    for name, table in schema.tables.items():
        configured = plan.tables.get(name)
        if configured is None:
            yield Finding(
                SEVERITY_DRIFT,
                name,
                f"table not in config; {len(table.columns)} columns need a strategy "
                "(dbmask init drafts them)",
            )
            # PII columns stay individually visible even when the whole table is missing:
            # deny-by-default must not hide behind one table-level line.
            for column in table.columns.values():
                if column.pii is not None:
                    yield _unconfigured(column)
            continue
        for column_name, column in table.columns.items():
            if column_name not in configured:
                yield _unconfigured(column)

    for name, columns in plan.tables.items():
        table_info = schema.tables.get(name)
        if table_info is None:
            yield Finding(SEVERITY_DRIFT, name, "configured but not in schema; remove it")
            continue
        for column_name in columns:
            if column_name not in table_info.columns:
                yield Finding(
                    SEVERITY_DRIFT,
                    f"{name}.{column_name}",
                    "configured but not in schema; remove it",
                )


def _unconfigured(column: ColumnInfo) -> Finding:
    if column.pii is not None:
        return Finding(
            SEVERITY_PII,
            column.ref,
            f"not in config; {pii_reason(column.pii)}; strategy required",
        )
    return Finding(SEVERITY_DRIFT, column.ref, "not in config; add a strategy or explicit keep")


def _compatibility(plan: MaskPlan, schema: SchemaModel, mode: str) -> Iterator[Finding]:
    referring = schema.referring_keys()
    for name, columns in plan.tables.items():
        table = schema.tables.get(name)
        if table is None:
            continue
        masked = [
            column
            for column, rule in columns.items()
            if rule.strategy != "keep" and column in table.columns
        ]
        if mode in (MODE_MASK, MODE_ALL) and masked and not table.primary_key:
            yield Finding(
                SEVERITY_COMPAT,
                name,
                f"{len(masked)} masked columns but the table has no primary key; "
                "in-place mask batches by primary key",
            )
        for column_name, rule in columns.items():
            column = table.columns.get(column_name)
            if column is not None:
                yield from _column_findings(
                    rule, column, table, referring.get((name, column_name), ())
                )
        yield from _template_findings(columns, table)
    if mode in (MODE_MASK, MODE_ALL):
        yield from unrefreshable_view_findings(schema)
    if mode in (MODE_PUMP, MODE_ALL):
        yield from _cycle_findings(schema)


def unrefreshable_view_findings(schema: SchemaModel) -> list[Finding]:
    """Populated materialized views this user cannot refresh.

    A run refreshes every populated materialized view once the tables are written, because
    each holds its own copy of the rows it was built from. One the run cannot refresh would
    keep that copy, real values included, so it is refused before anything is written.
    """
    return [
        Finding(
            SEVERITY_COMPAT,
            view.name,
            "materialized view holds rows but this user cannot refresh it (only its owner "
            "can), so they would keep their real values; run dbmask as its owner, or empty it "
            "first with REFRESH MATERIALIZED VIEW ... WITH NO DATA",
        )
        for view in schema.materialized_views
        if view.populated and not view.refreshable
    ]


def _column_findings(
    rule: ColumnRule, column: ColumnInfo, table: TableInfo, referred_by: tuple[str, ...] = ()
) -> Iterator[Finding]:
    key = rule.strategy
    if key != "keep" and column.generated:
        # The database refuses any written value; it recomputes the column from the masked
        # columns it reads, which is where the masking belongs.
        yield _compat(
            column,
            f'generated column must use "keep", not "{key}"; mask the columns it is '
            "computed from",
        )
        return
    if key != "keep":
        # Key stability is an invariant, not a preference: masked keys would break
        # referential integrity, and key translation is backlogged for v2.
        if column.name in table.primary_key:
            yield _compat(column, f'primary key column must use "keep" in v1, not "{key}"')
            return
        if column.name in table.foreign_key_columns:
            yield _compat(column, f'foreign key column must use "keep" in v1, not "{key}"')
            return
        if referred_by:
            # A unique column a foreign key points at: the children keep the real value, so
            # the first rewritten parent row fails the key (mask) or orphans them (pump).
            yield _compat(
                column,
                f"referenced by foreign key {', '.join(referred_by)}; a referenced key "
                f'column must use "keep" in v1, not "{key}"',
            )
            return
    if rule.strategy == "keep":
        return
    if rule.strategy == "null":
        if not column.nullable:
            yield _compat(column, 'strategy "null" but the column is NOT NULL')
        return

    if not column.is_text:
        yield _compat(
            column,
            f'strategy "{rule.strategy}" generates text but the column type is '
            f"{column.type_name}",
        )
    budget = max_output_length(rule)
    if column.length is not None and budget is not None and budget > column.length:
        yield _compat(
            column,
            f'strategy "{rule.strategy}" may generate up to {budget} characters but the '
            f"column holds {column.length}",
        )
    for index in table.unique_indexes_covering(column.name):
        if not rule.unique:
            yield _compat(
                column,
                f"unique index {index.name} covers this masked column but unique = true "
                "is not set",
            )


def _template_findings(columns: dict[str, ColumnRule], table: TableInfo) -> Iterator[Finding]:
    """A template may only read primary key or `keep` columns, so it cannot re-embed PII.

    A template under a unique index also has to be unique by construction, because it gets
    no suffix: `"{country}"` passes every other check and then collides at the index on the
    second row of a destructive run.
    """
    for name, rule in columns.items():
        if rule.strategy != "template" or rule.template is None:
            continue
        subject = f"{table.name}.{name}"
        if table.unique_indexes_covering(name) and not _template_is_unique(
            rule.template, columns, table
        ):
            yield Finding(
                SEVERITY_COMPAT,
                subject,
                "unique index covers this template but it is not unique by construction; "
                "reference every primary key column ("
                + ", ".join(table.primary_key)
                + ") or a NOT NULL keep column with its own unique index, with literal text "
                "between placeholders",
            )
        for placeholder in template_placeholders(rule.template):
            if placeholder in table.primary_key:
                continue
            referenced = columns.get(placeholder)
            if placeholder not in table.columns:
                yield Finding(
                    SEVERITY_COMPAT,
                    subject,
                    f'template references "{placeholder}", which is not in the schema',
                )
            elif referenced is None or referenced.strategy != "keep":
                yield Finding(
                    SEVERITY_COMPAT,
                    subject,
                    f'template references "{placeholder}", which is not a primary key or '
                    "keep column",
                )


def _template_is_unique(template: str, columns: dict[str, ColumnRule], table: TableInfo) -> bool:
    """Whether distinct rows always render distinct values.

    Templates get no unique suffix, so the rendered text itself has to identify the row:
    either it carries the whole primary key, or a NOT NULL `keep` column that a single-
    column unique index already makes distinct (NULL renders as "", and unique indexes
    allow many NULLs). Adjacent placeholders are rejected too: `"{a}{b}"` renders the keys
    (1, 12) and (11, 2) as the same "112".
    """
    if any(not literal for literal in PLACEHOLDER_PATTERN.split(template)[2:-1:2]):
        return False
    placeholders = set(template_placeholders(template))
    if table.primary_key and set(table.primary_key) <= placeholders:
        return True
    for placeholder in placeholders:
        column = table.columns.get(placeholder)
        rule = columns.get(placeholder)
        if column is None or column.nullable or rule is None or rule.strategy != "keep":
            continue
        if any(
            index.columns == (placeholder,) and not index.expressions
            for index in table.unique_indexes
        ):
            return True
    return False


def _join_findings(plan: MaskPlan, schema: SchemaModel) -> Iterator[Finding]:
    """`[[verify.joins]]` pairs, checked before a run rather than after it.

    Both sides have to exist, and both have to mask identically: determinism preserves a
    logical join only when the two columns carry the same rule, so `unique = true` on one
    side alone appends a suffix the other side never gets. Caught here it is one config
    edit; caught by the post-run verification it is a database that has already been
    rewritten and can no longer be trusted.
    """
    for join in plan.joins:
        sides = ((join.left_table, join.left_column), (join.right_table, join.right_column))
        absent = [
            f"{table}.{column}" for table, column in sides if not _in_schema(schema, table, column)
        ]
        if absent:
            yield Finding(
                SEVERITY_DRIFT,
                join.label,
                f"verify join references {', '.join(absent)}, which is not in the schema",
            )
            continue
        left = plan.tables.get(join.left_table, {}).get(join.left_column)
        right = plan.tables.get(join.right_table, {}).get(join.right_column)
        if left is None or right is None:
            continue  # the drift pass already names the unconfigured column
        if _mask_signature(left) != _mask_signature(right):
            yield Finding(SEVERITY_COMPAT, join.label, _join_mismatch(left, right))


def _in_schema(schema: SchemaModel, table: str, column: str) -> bool:
    info = schema.tables.get(table)
    return info is not None and column in info.columns


def _mask_signature(rule: ColumnRule) -> tuple[str, str | None, str | None, bool]:
    return (rule.strategy, rule.value, rule.template, rule.unique)


def _join_mismatch(left: ColumnRule, right: ColumnRule) -> str:
    if left.strategy != right.strategy:
        detail = f'strategies "{left.strategy}" and "{right.strategy}"'
    else:
        detail = f'strategy "{left.strategy}" with different options'
    return (
        f"verify join sides use {detail}; a join survives only when both sides mask "
        "identically, so give both columns the same rule"
    )


def _cycle_findings(schema: SchemaModel) -> Iterator[Finding]:
    graph = {
        name: sorted(
            {
                key.referred_table
                for key in table.foreign_keys
                if key.referred_table in schema.tables
            }
        )
        for name, table in schema.tables.items()
    }
    cycle = _find_cycle(graph)
    if cycle is not None:
        yield Finding(
            SEVERITY_COMPAT,
            cycle[0],
            "foreign key cycle " + " -> ".join(cycle) + "; pump cannot order these tables",
        )


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """One cycle in the FK graph, as a table path that returns to its start."""
    state: dict[str, int] = {}
    path: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        path.append(node)
        for neighbour in graph.get(node, []):
            if state.get(neighbour) == 1:
                return [*path[path.index(neighbour) :], neighbour]
            if state.get(neighbour, 0) == 0:
                found = visit(neighbour)
                if found is not None:
                    return found
        path.pop()
        state[node] = 2
        return None

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            found = visit(node)
            if found is not None:
                return found
    return None


def _compat(column: ColumnInfo, message: str) -> Finding:
    return Finding(SEVERITY_COMPAT, column.ref, message)
