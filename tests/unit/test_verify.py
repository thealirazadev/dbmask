"""The verify queries and outcome logic.

The query builders are plain SQLAlchemy Core, so their semantics (NULL handling, self
references, a non-unique left side) are pinned here against in-memory SQLite. The full
command, read-only sessions included, runs against both real dialects in the integration
suite.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection

from dbmask.config import JoinPair
from dbmask.errors import DbmaskError, ErrorCode
from dbmask.introspect import ForeignKeyInfo, UniqueIndexInfo
from dbmask.verify import (
    CHECK_FK,
    CHECK_UNIQUE,
    CheckResult,
    VerifyOutcome,
    _masked_unique_indexes,
    duplicate_groups,
    fk_orphans,
    join_orphans,
    require_join_columns,
    row_count,
)
from tests.conftest import make_column, make_plan, make_schema, make_table


@pytest.fixture
def db() -> Iterator[Connection]:
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        for statement in (
            "CREATE TABLE parent (id INTEGER, region TEXT, email TEXT)",
            "CREATE TABLE child (id INTEGER, parent_id INTEGER, region TEXT, email TEXT)",
            "CREATE TABLE employee (id INTEGER, manager_id INTEGER)",
            "INSERT INTO parent VALUES (1, 'eu', 'a@x'), (2, 'us', 'a@x'), (3, 'eu', 'b@x')",
            # child 10 matches, 11 is an orphan, 12 has a NULL key (exempt), 13 matches on id
            # but not on the composite (id, region).
            "INSERT INTO child VALUES (10, 1, 'eu', 'a@x'), (11, 99, 'eu', 'c@x'),"
            " (12, NULL, NULL, NULL), (13, 2, 'eu', 'a@x')",
            "INSERT INTO employee VALUES (1, NULL), (2, 1), (3, 42)",
        ):
            connection.execute(sa.text(statement))
        yield connection
    engine.dispose()


def count(connection: Connection, statement: sa.Select[tuple[int]]) -> int:
    return int(connection.execute(statement).scalar_one())


def fk(columns: tuple[str, ...], referred: tuple[str, ...]) -> ForeignKeyInfo:
    return ForeignKeyInfo("fk_child_parent", "child", columns, "parent", referred)


def test_a_single_column_key_counts_orphans_and_skips_null_keys(db: Connection) -> None:
    assert count(db, fk_orphans(fk(("parent_id",), ("id",)))) == 1


def test_a_composite_key_needs_every_column_to_match(db: Connection) -> None:
    assert count(db, fk_orphans(fk(("parent_id", "region"), ("id", "region")))) == 2


def test_a_self_referencing_key_is_scanned_against_itself(db: Connection) -> None:
    key = ForeignKeyInfo("fk_manager", "employee", ("manager_id",), "employee", ("id",))
    assert count(db, fk_orphans(key)) == 1


def test_a_join_pair_counts_right_side_values_missing_on_the_left(db: Connection) -> None:
    # parent.email holds a@x twice: a LEFT JOIN would double-count, NOT EXISTS does not.
    assert count(db, join_orphans(JoinPair("parent", "email", "child", "email"))) == 1
    assert count(db, join_orphans(JoinPair("child", "email", "parent", "email"))) == 1


def test_duplicate_groups_count_values_not_rows_and_ignore_nulls(db: Connection) -> None:
    db.execute(sa.text("INSERT INTO child VALUES (14, NULL, NULL, NULL)"))
    assert count(db, duplicate_groups("parent", ("email",))) == 1
    assert count(db, duplicate_groups("parent", ("email", "region"))) == 0
    assert count(db, duplicate_groups("child", ("email",))) == 1


def test_row_count(db: Connection) -> None:
    assert count(db, row_count("child")) == 4


def test_only_unique_indexes_over_masked_columns_are_checked() -> None:
    users = make_table(
        "users",
        [
            make_column("users", "id", family="integer", type_name="INTEGER", length=None),
            make_column("users", "email"),
            make_column("users", "code", pii=None),
        ],
        primary_key=("id",),
        unique_indexes=(
            UniqueIndexInfo("ix_users_email", ("email",)),
            UniqueIndexInfo("ix_users_code", ("code",)),
            UniqueIndexInfo("ix_users_lower_email", (), ("lower((email)::text)",)),
        ),
    )
    plan = make_plan(
        {
            "users": {
                "id": "keep",
                "email": {"strategy": "fake_email", "unique": True},
                "code": "keep",
            }
        }
    )

    found = [index.name for _, index in _masked_unique_indexes(plan, make_schema(users))]

    assert found == ["ix_users_email", "ix_users_lower_email"]


def test_a_join_pair_outside_the_schema_is_drift() -> None:
    users = make_table("users", [make_column("users", "email")])
    plan = make_plan(
        {"users": {"email": "fake_email"}},
        joins=[{"left": "users.email", "right": "orders.customer_email"}],
    )

    with pytest.raises(DbmaskError) as excinfo:
        require_join_columns(plan, make_schema(users))

    assert excinfo.value.code is ErrorCode.E_DRIFT
    assert "orders.customer_email" in excinfo.value.message


def test_the_outcome_summary_counts_failures() -> None:
    passed = CheckResult(CHECK_FK, (("fk", "a"), ("orphans", 0)), True)
    failed = CheckResult(CHECK_UNIQUE, (("index", "b"), ("duplicates", 2)), False)

    assert VerifyOutcome((passed,)).summary() == "1 check"
    assert VerifyOutcome((passed, passed)).summary() == "2 checks"
    assert VerifyOutcome((passed, failed)).summary() == "1 of 2 checks failed"
    assert not VerifyOutcome((passed, failed)).passed
    assert VerifyOutcome(()).passed


def test_a_result_logs_identifiers_and_counts(capsys: pytest.CaptureFixture[str]) -> None:
    CheckResult(CHECK_FK, (("fk", "fk_orders_user"), ("orphans", 3)), False).log()
    assert capsys.readouterr().err == "verify.check_failed check=fk fk=fk_orders_user orphans=3\n"
