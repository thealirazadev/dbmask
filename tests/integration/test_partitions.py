"""PostgreSQL declarative partitions are masked through their parent, exactly once.

The catalog lists a partitioned table and each of its partitions as tables, so dbmask used to
configure and mask all three: the parent's UPDATE rewrote every partition's rows, then each
partition's own pass masked the masked values again. The copy no longer matched any other
table (a join to the same real email broke) or a pump, and pump itself inserted every row
twice, once through the parent and once into the partition.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask.cli import main
from dbmask.config import ColumnRule
from dbmask.errors import EXIT_OK
from dbmask.introspect import introspect
from dbmask.strategies import StrategyEngine
from tests.conftest import TEST_SECRET

pytestmark = pytest.mark.integration

ROWS = [(1, "eu", "first.real@example.org"), (2, "us", "second.real@example.org")]

DDL = (
    "CREATE TABLE events (id integer NOT NULL, region varchar(8) NOT NULL, "
    "email varchar(120), PRIMARY KEY (id, region)) PARTITION BY LIST (region)",
    "CREATE TABLE events_eu PARTITION OF events FOR VALUES IN ('eu')",
    "CREATE TABLE events_us PARTITION OF events FOR VALUES IN ('us')",
)


def create(engine: Engine, rows: bool) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("DROP TABLE IF EXISTS events"))
        for statement in DDL:
            connection.execute(sa.text(statement))
        if rows:
            for key, region, email in ROWS:
                connection.execute(
                    sa.text("INSERT INTO events VALUES (:id, :region, :email)"),
                    {"id": key, "region": region, "email": email},
                )


def drop(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("DROP TABLE IF EXISTS events"))


@pytest.fixture
def partitioned(
    fixture_schema: Engine, dialect: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    if dialect != "postgresql":
        pytest.skip("declarative partitions as separate tables are PostgreSQL behaviour")
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    create(fixture_schema, rows=True)
    try:
        yield fixture_schema
    finally:
        drop(fixture_schema)


def expected_email(original: str) -> object:
    rule = ColumnRule("events", "email", "fake_email")
    return StrategyEngine(TEST_SECRET).mask(rule, original)


def emails(engine: Engine) -> list[object]:
    with engine.connect() as connection:
        return list(connection.execute(sa.text("SELECT email FROM events ORDER BY id")).scalars())


def test_partitions_are_not_separate_tables(partitioned: Engine) -> None:
    tables = introspect(partitioned).tables
    assert "events" in tables
    assert "events_eu" not in tables
    assert "events_us" not in tables


def test_mask_rewrites_each_partitioned_row_once(partitioned: Engine, tmp_path: Path) -> None:
    url = partitioned.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    assert main(["--config", str(path), "mask", "--url", url]) == EXIT_OK
    assert emails(partitioned) == [expected_email(email) for _, _, email in ROWS]


def test_pump_copies_each_partitioned_row_once(
    partitioned: Engine, pump_target: Engine, tmp_path: Path
) -> None:
    create(pump_target, rows=False)
    try:
        source = partitioned.url.render_as_string(hide_password=False)
        target = pump_target.url.render_as_string(hide_password=False)
        path = tmp_path / "dbmask.toml"
        assert main(["init", "--url", source, "-o", str(path)]) == EXIT_OK
        args = ["--source-url", source, "--target-url", target]
        assert main(["--config", str(path), "pump", *args]) == EXIT_OK
        assert emails(pump_target) == [expected_email(email) for _, _, email in ROWS]
    finally:
        drop(pump_target)
