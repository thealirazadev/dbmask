"""Live schema introspection into a SchemaModel, plus the PII name-pattern list.

Detection is name-pattern heuristics only. dbmask never samples column values to guess
sensitivity: reading production values to classify them would put real data in the tool's
path, which is the one thing this tool exists to avoid.

The patterns err toward false positives on purpose (`file_name` matches `name`). The cost
of a false positive is one explicit `keep` in the config; the cost of a false negative is
unmasked PII in staging, so a pattern is never narrowed just to reduce noise.

Two kinds of column carry PII whatever they are called, so they are flagged by content
shape rather than by a PII name: free-text columns (`notes`, `comment`, `message`, ...),
where support staff and users type names, phone numbers and addresses, and JSON columns,
whose documents routinely embed a whole customer profile. Neither can be masked field by
field, so init proposes wiping them and the operator keeps the ones that are safe.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import ArgumentError

from .dialects import MaterializedView, inheritance_parents, materialized_views, partition_names
from .errors import DbmaskError, ErrorCode
from .logging import scrub_password, scrub_url

# Tables dbmask owns in the masked database. They are not part of the operator's schema,
# so they must not appear as drift the moment a run has created them.
OWNED_TABLES: Final = frozenset({"dbmask_audit", "dbmask_progress"})

TEXT_FAMILY: Final = "text"
JSON_FAMILY: Final = "json"
ENUM_FAMILY: Final = "enum"


@dataclass(frozen=True, slots=True)
class PiiPattern:
    """A column-name pattern, its operator-facing label, and the strategy init proposes."""

    label: str
    regex: re.Pattern[str]
    strategy: str


def _pattern(label: str, expression: str, strategy: str) -> PiiPattern:
    return PiiPattern(label, re.compile(expression, re.IGNORECASE), strategy)


# First match wins, so the specific patterns come before the broad ones.
PII_PATTERNS: Final = (
    _pattern("email", r"e_?mail", "fake_email"),
    _pattern("phone", r"phone|mobile|msisdn|fax", "fake_phone"),
    _pattern("password", r"password|passwd|pwd", "redact"),
    _pattern("secret", r"secret|token|api_?key|credential|private_?key|session_?id", "hash"),
    _pattern("ssn", r"ssn|social_security|national_id", "hash"),
    _pattern("government_id", r"passport|driver_?licen[cs]e|tax_?id|vat_?number", "hash"),
    _pattern("payment", r"card_?number|cardholder|iban|bic|account_?number|routing", "hash"),
    _pattern("dob", r"dob|date_?of_?birth|birth_?date|birthday", "null"),
    _pattern("address", r"address|street|postcode|postal|zip_?code|city|county", "fake_address"),
    _pattern("name", r"name|surname|given|first_?nm|last_?nm", "fake_name"),
    _pattern("ip", r"(^|_)ip(_|$)|ip_?addr", "hash"),
)


# Content patterns: checked only after every name pattern missed, and only for columns
# of the matching type family. A free-text name on an integer (`message_count`) is not
# free text, and a JSON column needs no particular name to hold a profile.
FREE_TEXT_PATTERN: Final = _pattern(
    "free_text",
    r"note|comment|remark|memo|message|body|(^|_)bio(_|$)|description|feedback|payload"
    r"|free_?text",
    "redact",
)
# Flagged by type alone; `(?!)` never matches, so the name plays no part.
JSON_PATTERN: Final = _pattern("json", r"(?!)", "null")

CONTENT_PATTERNS: Final = (FREE_TEXT_PATTERN, JSON_PATTERN)


def match_pii(column_name: str) -> PiiPattern | None:
    """The first PII pattern the column name matches, or None."""
    for pattern in PII_PATTERNS:
        if pattern.regex.search(column_name):
            return pattern
    return None


def classify(column_name: str, family: str) -> PiiPattern | None:
    """The PII pattern for a column: a name pattern first, then its content shape."""
    named = match_pii(column_name)
    if named is not None:
        return named
    if family == JSON_FAMILY:
        return JSON_PATTERN
    if family == TEXT_FAMILY and FREE_TEXT_PATTERN.regex.search(column_name):
        return FREE_TEXT_PATTERN
    return None


def pii_reason(label: str) -> str:
    """Why a column was flagged, for finding messages and init comments."""
    if label == JSON_PATTERN.label:
        return "JSON column, its documents can hold any PII"
    if label == FREE_TEXT_PATTERN.label:
        return f'free-text column, name matches pattern "{label}"'
    return f'name matches pattern "{label}"'


@dataclass(frozen=True, slots=True)
class ColumnInfo:
    table: str
    name: str
    family: str
    type_name: str
    length: int | None
    nullable: bool
    pii: str | None
    # Computed by the database (GENERATED ALWAYS AS (...)): it takes no written value.
    generated: bool = False

    @property
    def ref(self) -> str:
        return f"{self.table}.{self.name}"

    @property
    def is_text(self) -> bool:
        return self.family == TEXT_FAMILY


@dataclass(frozen=True, slots=True)
class ForeignKeyInfo:
    name: str
    table: str
    columns: tuple[str, ...]
    referred_table: str
    referred_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UniqueIndexInfo:
    name: str
    columns: tuple[str, ...]
    expressions: tuple[str, ...] = ()

    def covers(self, column: str) -> bool:
        """Whether masking this column has to satisfy this index.

        An expression index (`UNIQUE (lower(email))`) names no column in the catalog, so
        the column name is looked for inside the expression text instead. Over-matching is
        the safe direction: it asks for a `unique = true` that was not strictly needed,
        never the reverse, and the reverse is a unique violation mid-run.
        """
        if column in self.columns:
            return True
        word = re.compile(rf"\b{re.escape(column)}\b")
        return any(word.search(expression) for expression in self.expressions)


@dataclass(frozen=True, slots=True)
class TableInfo:
    name: str
    columns: dict[str, ColumnInfo]
    primary_key: tuple[str, ...]
    foreign_keys: tuple[ForeignKeyInfo, ...]
    unique_indexes: tuple[UniqueIndexInfo, ...]

    @property
    def foreign_key_columns(self) -> frozenset[str]:
        return frozenset(name for key in self.foreign_keys for name in key.columns)

    def unique_indexes_covering(self, column: str) -> tuple[UniqueIndexInfo, ...]:
        return tuple(index for index in self.unique_indexes if index.covers(column))


@dataclass(frozen=True, slots=True)
class SchemaModel:
    database: str
    dialect: str
    tables: dict[str, TableInfo]
    # PostgreSQL tables other tables inherit from; statements on them must name them ONLY.
    inheritance_parents: frozenset[str] = frozenset()
    # PostgreSQL materialized views, dependencies first: not tables, but stored copies of rows.
    materialized_views: tuple[MaterializedView, ...] = ()

    def columns(self) -> list[ColumnInfo]:
        return [column for table in self.tables.values() for column in table.columns.values()]

    def pii_columns(self) -> list[ColumnInfo]:
        return [column for column in self.columns() if column.pii is not None]

    def referring_keys(self) -> dict[tuple[str, str], tuple[str, ...]]:
        """Each `(table, column)` a foreign key in this schema refers to, with the keys' names.

        A foreign key may point at any unique column, not only a primary key, and the column
        it points at is a key either way: rewriting it orphans every child row that refers
        to it, and the child side has to stay `keep`.
        """
        found: dict[tuple[str, str], list[str]] = {}
        for table in self.tables.values():
            for key in table.foreign_keys:
                for column in key.referred_columns:
                    names = found.setdefault((key.referred_table, column), [])
                    if key.name not in names:
                        names.append(key.name)
        return {ref: tuple(names) for ref, names in found.items()}


# Query parameters the drivers pass straight through as the database to open. Each one wins
# over the name in the URL path (psycopg's `dbname`, PyMySQL's `database`), so a URL such as
# `.../shop_staging?dbname=shop` would pass the safety pattern on `shop_staging` and then
# connect to, and mask, `shop`.
DATABASE_QUERY_KEYS: Final = frozenset({"dbname", "database", "db"})


def database_name(url: str) -> str:
    """The database name in a connection URL, without connecting to it.

    A URL whose query string also names a database is refused: the name that would be
    checked against the safety pattern would not be the one the connection uses.
    """
    try:
        parsed = sa.engine.make_url(url)
    except (ArgumentError, ValueError):
        # make_url raises a bare ValueError on a non-numeric port, which would otherwise
        # surface as E_INTERNAL, exit 1, for what is a typo in a URL: a config error.
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            "database URL is not a valid SQLAlchemy URL "
            "(expected postgresql+psycopg://... or mysql+pymysql://...)",
        ) from None
    if not parsed.database:
        raise DbmaskError(ErrorCode.E_CONFIG, "database URL does not name a database")
    overriding = sorted(key for key in parsed.query if key.lower() in DATABASE_QUERY_KEYS)
    if overriding:
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            f"database URL names a database in its query string ({', '.join(overriding)}), "
            "which the driver would use instead of the one in the path; name the database "
            "only in the path",
        )
    return parsed.database


def connect(url: str) -> Engine:
    """An engine with a proven connection, or DbmaskError(E_CONNECT)."""
    try:
        engine = sa.create_engine(url, pool_pre_ping=True, future=True)
        with engine.connect():
            pass
    except Exception as exc:  # noqa: BLE001 - drivers raise their own types before SQLAlchemy
        # Not every connect failure arrives as a SQLAlchemyError: PyMySQL raises
        # AttributeError on an unknown charset and a missing driver raises
        # ModuleNotFoundError, both before SQLAlchemy can wrap them. Letting those escape
        # would report a connection problem as an internal error, so every failure of this
        # call becomes E_CONNECT.
        # The driver message can embed the URL, so the password is scrubbed out of it and
        # the whole thing is collapsed to the single line the error contract allows.
        detail = " ".join(scrub_password(str(exc), url).split())
        raise DbmaskError(
            ErrorCode.E_CONNECT, f"cannot connect to {scrub_url(url)}: {detail}"
        ) from None
    return engine


def introspect(engine: Engine) -> SchemaModel:
    """Read the live schema. Reads catalog metadata only, never a row of user data."""
    try:
        with engine.connect() as connection:
            partitions = partition_names(connection)
            parents = inheritance_parents(connection)
            views = materialized_views(connection)
        inspector = sa.inspect(engine)
        names = sorted(
            name
            for name in inspector.get_table_names()
            if name not in OWNED_TABLES and name not in partitions
        )
        tables = {name: _table(inspector, name) for name in names}
    except Exception as exc:  # noqa: BLE001 - same reason as connect(); only the class is kept
        raise DbmaskError(
            ErrorCode.E_CONNECT,
            f"schema introspection failed on {scrub_url(str(engine.url))}: {type(exc).__name__}",
        ) from None
    return SchemaModel(
        database=engine.url.database or "",
        dialect=engine.dialect.name,
        tables=tables,
        inheritance_parents=parents & frozenset(tables),
        materialized_views=views,
    )


def _table(inspector: sa.Inspector, name: str) -> TableInfo:
    columns = {
        raw["name"]: _column(name, raw) for raw in inspector.get_columns(name)  # type: ignore[arg-type]
    }
    primary_key = tuple(inspector.get_pk_constraint(name).get("constrained_columns") or ())
    foreign_keys = tuple(
        ForeignKeyInfo(
            name=raw.get("name") or f"{name}_fk_{index}",
            table=name,
            columns=tuple(raw.get("constrained_columns") or ()),
            referred_table=raw.get("referred_table") or "",
            referred_columns=tuple(raw.get("referred_columns") or ()),
        )
        for index, raw in enumerate(inspector.get_foreign_keys(name))
    )
    return TableInfo(
        name=name,
        columns=columns,
        primary_key=primary_key,
        foreign_keys=foreign_keys,
        unique_indexes=_unique_indexes(inspector, name),
    )


def _unique_indexes(inspector: sa.Inspector, table: str) -> tuple[UniqueIndexInfo, ...]:
    """Unique indexes and unique constraints, merged by name; the PK is excluded by both.

    An expression index reports `column_names = [None]` with the expression text beside
    it; those None entries are dropped rather than stringified, and the expressions are
    kept so `UniqueIndexInfo.covers` can still tie the index to a column.
    """
    found: dict[str, UniqueIndexInfo] = {}
    for index, raw in enumerate(inspector.get_indexes(table)):
        if not raw.get("unique"):
            continue
        label = raw.get("name") or f"{table}_uq_{index}"
        found[label] = UniqueIndexInfo(
            label,
            _named_columns(raw.get("column_names")),
            tuple(str(expression) for expression in raw.get("expressions") or ()),
        )
    for index, constraint in enumerate(inspector.get_unique_constraints(table)):
        label = constraint.get("name") or f"{table}_uc_{index}"
        columns = _named_columns(constraint.get("column_names"))
        found.setdefault(label, UniqueIndexInfo(label, columns))
    return tuple(found[label] for label in sorted(found))


def _named_columns(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(name) for name in raw if name is not None)


def _column(table: str, raw: dict[str, Any]) -> ColumnInfo:
    column_type = raw["type"]
    family = type_family(column_type)
    pattern = classify(raw["name"], family)
    enum = family == ENUM_FAMILY
    return ColumnInfo(
        table=table,
        name=raw["name"],
        family=family,
        # An enum renders as VARCHAR(n) (n = its longest label), which reads as free text.
        type_name=_enum_type_name(column_type) if enum else str(column_type),
        length=None if enum else getattr(column_type, "length", None),
        nullable=bool(raw.get("nullable", True)),
        pii=pattern.label if pattern is not None else None,
        generated=raw.get("computed") is not None,
    )


def _enum_type_name(column_type: sa.types.TypeEngine[Any]) -> str:
    kind = "SET" if isinstance(column_type, mysql.SET) else "ENUM"
    name = getattr(column_type, "name", None)
    return f"{kind} {name}" if name else kind


def type_family(column_type: sa.types.TypeEngine[Any]) -> str:
    """Coarse type family used for strategy compatibility. Text is the only one that masks."""
    if isinstance(column_type, sa.Enum | mysql.SET):
        # Both subclass String, but they accept only their own labels: a generated or
        # redacted value is refused (PostgreSQL even refuses a valid label written from
        # text), so they are not text for masking purposes.
        return ENUM_FAMILY
    if isinstance(column_type, sa.String):
        return TEXT_FAMILY
    if isinstance(column_type, sa.JSON):
        # PostgreSQL JSON and JSONB and MySQL JSON all subclass sa.JSON.
        return JSON_FAMILY
    if isinstance(column_type, sa.Boolean):
        return "boolean"
    if isinstance(column_type, sa.Integer):
        return "integer"
    if isinstance(column_type, sa.Numeric):
        return "numeric"
    if isinstance(column_type, sa.DateTime):
        return "datetime"
    if isinstance(column_type, sa.Date):
        return "date"
    if isinstance(column_type, sa.Time):
        return "time"
    if isinstance(column_type, sa.LargeBinary):
        return "binary"
    return "other"
