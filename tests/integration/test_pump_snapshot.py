"""pump reads a live PostgreSQL source as of one moment, for every table.

Each table used to be read in its own transaction, so a write committed on the source while
pump was part way through showed up in the tables read after it and not in those read
before: an order pumped for a user that was never pumped failed the run on its foreign key,
or, without one, landed in the target as an orphan. The whole pump now reads one REPEATABLE
READ snapshot of the source, and the post-run verification counts the source's rows in that
same snapshot, so a pump of a live source is not failed for the rows written after it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask import runner_pump
from dbmask.cli import main
from dbmask.config import load_plan
from dbmask.dialects import begin_snapshot, export_snapshot
from dbmask.errors import EXIT_OK
from dbmask.introspect import introspect
from dbmask.strategies import StrategyEngine
from tests.conftest import ORDER_ROWS, TEST_SECRET, USER_ROWS

pytestmark = pytest.mark.integration


def write_after_users(source: Engine) -> Callable[..., None]:
    """A log_event that, once users is copied, commits a new user and an order for it."""
    logged = runner_pump.log_event

    def log_event(event: str, **fields: object) -> None:
        logged(event, **fields)
        if event == "pump.table_done" and fields.get("table") == "users":
            with source.begin() as other:
                other.execute(
                    sa.text(
                        "INSERT INTO users (id, email, full_name, street, password_hash, "
                        "api_token, short_code, age, file_name, created_at) VALUES (4, "
                        "'late@example.org', 'Late Comer', '4 Late Road', 'h', 't', 'SC4', 30, "
                        "'f', now())"
                    )
                )
                other.execute(sa.text("INSERT INTO orders VALUES (5, 4, 'late@example.org', 100)"))

    return log_event


def counts(engine: Engine) -> tuple[int, int]:
    with engine.connect() as connection:
        users = connection.execute(sa.text("SELECT count(*) FROM users")).scalar_one()
        orders = connection.execute(sa.text("SELECT count(*) FROM orders")).scalar_one()
    return int(users), int(orders)


def test_a_write_between_tables_is_not_seen_by_later_tables(
    fixture_schema: Engine,
    pump_target: Engine,
    dialect: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if dialect != "postgresql":
        pytest.skip("the single source snapshot is PostgreSQL behaviour")
    monkeypatch.delenv("DBMASK_URL", raising=False)
    path = tmp_path / "dbmask.toml"
    url = fixture_schema.url.render_as_string(hide_password=False)
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    plan = load_plan(path)
    schema = introspect(fixture_schema)

    monkeypatch.setattr(runner_pump, "log_event", write_after_users(fixture_schema))
    with fixture_schema.connect() as source, pump_target.connect() as target:
        result = runner_pump.pump_plan(
            source, target, StrategyEngine(TEST_SECRET), plan, schema, TEST_SECRET
        )
        source.invalidate()

    assert counts(pump_target) == (len(USER_ROWS), len(ORDER_ROWS))
    assert result.rows_written > 0


def test_pump_of_a_live_source_verifies_against_the_rows_it_read(
    fixture_schema: Engine,
    pump_target: Engine,
    dialect: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if dialect != "postgresql":
        pytest.skip("the single source snapshot is PostgreSQL behaviour")
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    source = fixture_schema.url.render_as_string(hide_password=False)
    target = pump_target.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", source, "-o", str(path)]) == EXIT_OK
    monkeypatch.setattr(runner_pump, "log_event", write_after_users(fixture_schema))

    args = ["--source-url", source, "--target-url", target]
    assert main(["--config", str(path), "pump", *args]) == EXIT_OK

    assert counts(pump_target) == (len(USER_ROWS), len(ORDER_ROWS))
    assert counts(fixture_schema) == (len(USER_ROWS) + 1, len(ORDER_ROWS) + 1)
    err = capsys.readouterr().err
    assert f"check=rowcount table=users source={len(USER_ROWS)} target={len(USER_ROWS)}" in err


def test_a_refused_export_leaves_a_fresh_snapshot_transaction(
    fixture_schema: Engine, dialect: str
) -> None:
    if dialect != "postgresql":
        pytest.skip("snapshot export is PostgreSQL behaviour")
    with fixture_schema.connect() as connection:
        assert begin_snapshot(connection)
        connection.begin_nested()  # PostgreSQL exports no snapshot from a subtransaction
        assert export_snapshot(connection) is None
        level = connection.execute(sa.text("SHOW transaction_isolation")).scalar_one()
        assert level == "repeatable read"
        connection.rollback()
