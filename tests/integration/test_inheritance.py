"""PostgreSQL table inheritance: each table masks and pumps its own rows, exactly once.

A table created `INHERITS (parent)` is a table of its own, with its own primary key and
columns, but a plain statement on the parent reaches the child's rows as well: `SELECT`
returns them and `UPDATE` rewrites them. dbmask used to mask the child's rows through the
parent and then again through the child, and pump copied them into the parent too. Every
statement on an inheritance parent now names it `ONLY`.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask.cli import main
from dbmask.config import MaskPlan, load_plan
from dbmask.errors import EXIT_OK
from dbmask.introspect import introspect
from dbmask.strategies import StrategyEngine
from tests.conftest import TEST_SECRET

pytestmark = pytest.mark.integration

PEOPLE = [(1, "first.real@example.org"), (2, "second.real@example.org")]
# The child's key 1 repeats the parent's key 1 on purpose: primary keys are not inherited,
# so a keyed UPDATE on the parent also matched this row.
# Key 5 repeats a parent row's email: the parent's unique index does not cover the child.
STAFF = [(1, "staff.real@example.org", "ops"), (5, "first.real@example.org", "it")]

DDL = (
    "CREATE TABLE people (id integer PRIMARY KEY, email varchar(120))",
    "CREATE UNIQUE INDEX ix_people_email ON people (email)",
    "CREATE TABLE staff (team varchar(20)) INHERITS (people)",
    "ALTER TABLE staff ADD PRIMARY KEY (id)",
)


def create(engine: Engine, rows: bool) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("DROP TABLE IF EXISTS staff, people"))
        for statement in DDL:
            connection.execute(sa.text(statement))
        if rows:
            for key, email in PEOPLE:
                connection.execute(
                    sa.text("INSERT INTO people VALUES (:id, :email)"), {"id": key, "email": email}
                )
            for key, email, team in STAFF:
                connection.execute(
                    sa.text("INSERT INTO staff VALUES (:id, :email, :team)"),
                    {"id": key, "email": email, "team": team},
                )


def drop(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("DROP TABLE IF EXISTS staff, people"))


@pytest.fixture
def inherited(
    fixture_schema: Engine, dialect: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    if dialect != "postgresql":
        pytest.skip("table inheritance is PostgreSQL behaviour")
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    create(fixture_schema, rows=True)
    try:
        yield fixture_schema
    finally:
        drop(fixture_schema)


def expected(plan: MaskPlan, table: str, original: str) -> object:
    return StrategyEngine(TEST_SECRET).mask(plan.tables[table]["email"], original)


def only_emails(engine: Engine, table: str) -> list[object]:
    with engine.connect() as connection:
        return list(
            connection.execute(sa.text(f"SELECT email FROM ONLY {table} ORDER BY id")).scalars()
        )


def init(url: str, path: Path) -> MaskPlan:
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    return load_plan(path)


def test_both_tables_are_introspected(inherited: Engine) -> None:
    tables = introspect(inherited).tables
    assert {"people", "staff"} <= set(tables)
    assert introspect(inherited).inheritance_parents == frozenset({"people"})


def test_mask_rewrites_each_inherited_row_once(inherited: Engine, tmp_path: Path) -> None:
    url = inherited.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    plan = init(url, path)
    assert main(["--config", str(path), "mask", "--url", url]) == EXIT_OK
    assert only_emails(inherited, "people") == [expected(plan, "people", e) for _, e in PEOPLE]
    assert only_emails(inherited, "staff") == [expected(plan, "staff", e) for _, e, _ in STAFF]


def test_pump_copies_each_inherited_row_once(
    inherited: Engine, pump_target: Engine, tmp_path: Path
) -> None:
    create(pump_target, rows=False)
    try:
        source = inherited.url.render_as_string(hide_password=False)
        target = pump_target.url.render_as_string(hide_password=False)
        path = tmp_path / "dbmask.toml"
        plan = init(source, path)
        args = ["--source-url", source, "--target-url", target]
        assert main(["--config", str(path), "pump", *args]) == EXIT_OK
        assert only_emails(pump_target, "people") == [
            expected(plan, "people", e) for _, e in PEOPLE
        ]
        assert only_emails(pump_target, "staff") == [
            expected(plan, "staff", e) for _, e, _ in STAFF
        ]
    finally:
        drop(pump_target)


def test_verify_checks_a_parent_index_over_its_own_rows(inherited: Engine, tmp_path: Path) -> None:
    # The child shares an email with a parent row, which the parent's unique index allows:
    # a duplicate scan over the parent with the child's rows mixed in reported one.
    url = inherited.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    init(url, path)
    assert main(["--config", str(path), "verify", "--url", url]) == EXIT_OK
