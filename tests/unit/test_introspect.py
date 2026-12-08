"""PII name patterns, type families, and URL parsing. No database is touched here."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql, postgresql

from dbmask.dialects import _dependencies_first
from dbmask.errors import DbmaskError, ErrorCode
from dbmask.introspect import (
    ENUM_FAMILY,
    JSON_FAMILY,
    OWNED_TABLES,
    PII_PATTERNS,
    TEXT_FAMILY,
    UniqueIndexInfo,
    classify,
    connect,
    database_name,
    match_pii,
    pii_reason,
    type_family,
)

PII_CASES = [
    ("email", "email"),
    ("customer_email", "email"),
    ("e_mail", "email"),
    ("phone", "phone"),
    ("mobile_number", "phone"),
    ("password_hash", "password"),
    ("api_token", "secret"),
    ("session_id", "secret"),
    ("ssn", "ssn"),
    ("passport_no", "government_id"),
    ("card_number", "payment"),
    ("date_of_birth", "dob"),
    ("birthday", "dob"),
    ("street", "address"),
    ("city", "address"),
    ("postal_code", "address"),
    ("full_name", "name"),
    ("surname", "name"),
    # Deliberate false positive: the tool cannot tell a person's name from a file's, so
    # it flags both. The cost is one explicit keep in review.
    ("file_name", "name"),
]

NOT_PII = ["id", "user_id", "order_id", "line_no", "sku", "age", "total_cents", "created_at"]


@pytest.mark.parametrize(("column", "label"), PII_CASES)
def test_pii_pattern_matches_with_its_label(column: str, label: str) -> None:
    matched = match_pii(column)
    assert matched is not None
    assert matched.label == label


@pytest.mark.parametrize("column", NOT_PII)
def test_non_pii_column_names_do_not_match(column: str) -> None:
    assert match_pii(column) is None


def test_every_pattern_proposes_a_known_strategy() -> None:
    from dbmask.config import STRATEGY_NAMES

    assert {pattern.strategy for pattern in PII_PATTERNS} <= set(STRATEGY_NAMES)


def test_pattern_labels_are_unique() -> None:
    labels = [pattern.label for pattern in PII_PATTERNS]
    assert len(labels) == len(set(labels))


@pytest.mark.parametrize(
    ("column_type", "family"),
    [
        (sa.String(20), TEXT_FAMILY),
        (sa.Text(), TEXT_FAMILY),
        (sa.Enum("a", "b", name="e"), ENUM_FAMILY),
        (postgresql.ENUM("a", "b", name="e"), ENUM_FAMILY),
        (mysql.ENUM("a", "b"), ENUM_FAMILY),
        (mysql.SET("a", "b"), ENUM_FAMILY),
        (postgresql.CITEXT(), TEXT_FAMILY),
        (sa.CHAR(5), TEXT_FAMILY),
        (sa.Integer(), "integer"),
        (sa.BigInteger(), "integer"),
        (sa.Boolean(), "boolean"),
        (sa.Numeric(10, 2), "numeric"),
        (sa.Float(), "numeric"),
        (sa.DateTime(), "datetime"),
        (sa.Date(), "date"),
        (sa.Time(), "time"),
        (sa.LargeBinary(), "binary"),
        (sa.JSON(), JSON_FAMILY),
        (postgresql.JSONB(), JSON_FAMILY),
        (postgresql.JSON(), JSON_FAMILY),
        (mysql.JSON(), JSON_FAMILY),
        (postgresql.UUID(), "other"),
    ],
)
def test_type_family_classification(column_type: sa.types.TypeEngine[object], family: str) -> None:
    assert type_family(column_type) == family


FREE_TEXT_NAMES = [
    "notes",
    "internal_note",
    "comment",
    "review_comments",
    "remarks",
    "memo",
    "message",
    "body",
    "bio",
    "description",
    "customer_feedback",
    "webhook_payload",
    "free_text",
]


@pytest.mark.parametrize("column", FREE_TEXT_NAMES)
def test_free_text_columns_are_flagged_on_text_columns(column: str) -> None:
    # Support notes and comments hold whatever was typed into them: names, phone numbers,
    # addresses. They used to be proposed as a silent keep.
    matched = classify(column, TEXT_FAMILY)
    assert matched is not None
    assert matched.label == "free_text"
    assert matched.strategy == "redact"


@pytest.mark.parametrize("family", ["integer", "boolean", "datetime", "numeric"])
def test_free_text_names_do_not_flag_non_text_columns(family: str) -> None:
    assert classify("message_count", family) is None
    assert classify("has_notes", family) is None


@pytest.mark.parametrize("column", ["profile", "metadata", "settings", "data"])
def test_json_columns_are_flagged_by_type_whatever_their_name(column: str) -> None:
    matched = classify(column, JSON_FAMILY)
    assert matched is not None
    assert matched.label == "json"
    assert matched.strategy == "null"
    assert classify(column, TEXT_FAMILY) is None


def test_name_patterns_win_over_the_content_shape() -> None:
    matched = classify("email_body", TEXT_FAMILY)
    assert matched is not None and matched.label == "email"
    matched = classify("contact_phone", JSON_FAMILY)
    assert matched is not None and matched.label == "phone"


@pytest.mark.parametrize("column", NOT_PII)
def test_plain_columns_stay_unflagged_by_classification(column: str) -> None:
    assert classify(column, TEXT_FAMILY) is None


def test_pii_reason_names_the_cause() -> None:
    assert pii_reason("email") == 'name matches pattern "email"'
    assert "free-text column" in pii_reason("free_text")
    assert "JSON column" in pii_reason("json")


def test_database_name_reads_the_url_without_connecting() -> None:
    assert database_name("postgresql+psycopg://u:p@localhost:5432/app_staging") == "app_staging"
    assert database_name("mysql+pymysql://u:p@localhost:3306/app_staging") == "app_staging"


def test_database_name_rejects_a_url_without_a_database() -> None:
    with pytest.raises(DbmaskError) as caught:
        database_name("postgresql+psycopg://u:p@localhost:5432/")
    assert caught.value.code is ErrorCode.E_CONFIG


def test_database_name_rejects_an_unparseable_url() -> None:
    with pytest.raises(DbmaskError) as caught:
        database_name("not a url at all")
    assert caught.value.code is ErrorCode.E_CONFIG


def test_database_name_rejects_a_non_numeric_port_as_a_config_error() -> None:
    # make_url raises a bare ValueError here, which used to escape as E_INTERNAL, exit 1.
    with pytest.raises(DbmaskError) as caught:
        database_name("postgresql+psycopg://app:s3cr3t@localhost:notaport/app_staging")
    assert caught.value.code is ErrorCode.E_CONFIG
    assert "s3cr3t" not in caught.value.message


def test_connect_maps_a_driver_failure_that_is_not_a_sqlalchemy_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PyMySQL raises AttributeError on an unknown charset; a missing driver raises
    ModuleNotFoundError. Neither is a SQLAlchemyError, and both must still be E_CONNECT."""

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AttributeError("'NoneType' object has no attribute 'encoding'")

    monkeypatch.setattr(sa, "create_engine", boom)
    with pytest.raises(DbmaskError) as caught:
        connect("mysql+pymysql://app:s3cr3t@localhost:3306/app_staging?charset=bogus")
    assert caught.value.code is ErrorCode.E_CONNECT
    assert "cannot connect to mysql+pymysql://app:***@localhost:3306/app_staging" in (
        caught.value.message
    )
    assert "s3cr3t" not in caught.value.message


def test_unique_index_covers_the_columns_it_names() -> None:
    index = UniqueIndexInfo("uq_users_tenant_email", ("tenant_id", "email"))
    assert index.covers("email")
    assert not index.covers("phone")


def test_expression_unique_index_covers_the_column_inside_its_expression() -> None:
    # UNIQUE (lower(email)) reports no column name at all, so a masked email column would
    # otherwise never be told it needs unique = true, and the run would collide mid-write.
    index = UniqueIndexInfo("ix_users_lower_email", (), ("lower(email::text)",))
    assert index.covers("email")


def test_expression_match_is_whole_word_so_a_substring_is_not_coverage() -> None:
    index = UniqueIndexInfo("ix_users_lower_nickname", (), ("lower(nickname)",))
    assert not index.covers("name")


def test_dbmask_owned_tables_are_named_so_they_never_read_as_drift() -> None:
    assert set(OWNED_TABLES) == {"dbmask_audit", "dbmask_progress"}


def test_materialized_views_refresh_after_the_views_they_read() -> None:
    reads = {"a_report": {"m_base"}, "m_base": {"z_root"}, "z_root": set(), "b_free": set()}
    assert _dependencies_first(reads) == ["b_free", "z_root", "m_base", "a_report"]
