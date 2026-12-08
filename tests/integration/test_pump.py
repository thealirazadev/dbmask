"""pump end to end: read-only source into an empty target, through the CLI."""

import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from dbmask.cli import main
from dbmask.errors import EXIT_OK, EXIT_SAFETY
from tests.conftest import SENTINELS, TEST_SECRET, USER_ROWS, users_table
from tests.integration.test_mask import rows, rows_by_pk

pytestmark = pytest.mark.integration

TABLES = ("users", "addresses", "orders")


def render(engine: Engine) -> str:
    return engine.url.render_as_string(hide_password=False)


@pytest.fixture
def urls(
    fixture_schema: Engine, pump_target: Engine, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    return render(fixture_schema), render(pump_target)


@pytest.fixture
def config(urls: tuple[str, str], tmp_path: Path) -> Path:
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", urls[0], "-o", str(path)]) == EXIT_OK
    return path


def pump(config: Path, urls: tuple[str, str], *extra: str) -> int:
    source, target = urls
    return main(
        ["--config", str(config), "pump", "--source-url", source, "--target-url", target, *extra]
    )


def test_pump_masks_into_the_target_exactly_as_mask_does_in_place(
    fixture_schema: Engine,
    pump_target: Engine,
    urls: tuple[str, str],
    config: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = {table: rows(fixture_schema, table) for table in TABLES}
    report = tmp_path / "report.json"

    assert pump(config, urls, "--report", str(report)) == EXIT_OK

    # The source is read, never written.
    assert {table: rows(fixture_schema, table) for table in TABLES} == original
    pumped = {table: rows(pump_target, table) for table in TABLES}
    pumped_items = sorted(rows_by_pk(pump_target, "order_items"), key=str)
    dumped = json.dumps([pumped, pumped_items], default=str)
    assert not any(sentinel in dumped for sentinel in SENTINELS)
    data = json.loads(report.read_text())
    assert (data["mode"], data["status"], data["verification_failed"]) == (
        "pump",
        "completed",
        False,
    )
    assert data["rows_masked"] == sum(len(table) for table in original.values()) + len(pumped_items)
    output = capsys.readouterr()
    assert not any(sentinel in output.out + output.err for sentinel in SENTINELS)

    # Same secret, same config: masking the source in place gives the very same rows.
    assert main(["--config", str(config), "mask", "--url", urls[0]]) == EXIT_OK
    assert {table: rows(fixture_schema, table) for table in TABLES} == pumped
    assert sorted(rows_by_pk(fixture_schema, "order_items"), key=str) == pumped_items


def test_a_target_with_rows_is_refused_and_left_alone(
    pump_target: Engine, urls: tuple[str, str], config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pump_target.begin() as connection:
        connection.execute(sa.insert(users_table), USER_ROWS[1:2])

    assert pump(config, urls) == EXIT_SAFETY

    assert "these tables have rows: users" in capsys.readouterr().err
    assert len(rows(pump_target, "users")) == 1
    assert "dbmask_audit" not in sa.inspect(pump_target).get_table_names()


def test_dry_run_lists_the_load_order_and_writes_nothing(
    pump_target: Engine, urls: tuple[str, str], config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert pump(config, urls, "--dry-run") == EXIT_OK

    out = capsys.readouterr().out
    order = [line.strip() for line in out.splitlines() if line.startswith("  ")]
    assert order.index("users") < order.index("orders") < order.index("order_items")
    assert all(not rows(pump_target, table) for table in TABLES)
    assert "dbmask_audit" not in sa.inspect(pump_target).get_table_names()


def test_a_pumped_serial_column_hands_out_the_next_free_key(pump_target: Engine) -> None:
    if pump_target.dialect.name != "postgresql":
        pytest.skip("MySQL AUTO_INCREMENT advances past explicit keys by itself")
    from dbmask.dialects import sync_sequences

    table = sa.Table("pump_serial", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True))
    table.create(pump_target)
    try:
        with pump_target.begin() as connection:
            connection.execute(sa.insert(table), [{"id": 1}, {"id": 7}])
            sync_sequences(connection, table)
            inserted = connection.execute(sa.insert(table).returning(table.c.id)).scalar_one()
        assert inserted == 8
    finally:
        table.drop(pump_target)


def test_identity_keys_are_kept_and_generated_columns_recomputed(
    engine: Engine, target_engine: Engine
) -> None:
    """GENERATED ALWAYS columns refuse explicit values: keys are overridden, computed skipped."""
    if engine.dialect.name != "postgresql":
        pytest.skip("identity columns are PostgreSQL syntax")
    from dbmask.introspect import SchemaModel, introspect
    from dbmask.runner_pump import pump_plan
    from dbmask.strategies import StrategyEngine
    from tests.conftest import make_plan

    ddl = (
        "CREATE TABLE pump_ident ("
        " id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY, label TEXT NOT NULL,"
        " shout TEXT GENERATED ALWAYS AS (upper(label)) STORED)"
    )
    for created in (engine, target_engine):
        with created.begin() as connection:
            connection.execute(sa.text("DROP TABLE IF EXISTS pump_ident"))
            connection.execute(sa.text(ddl))
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("INSERT INTO pump_ident (label) VALUES ('a'), ('b'), ('c')"))
            connection.execute(sa.text("DELETE FROM pump_ident WHERE id = 2"))
        full = introspect(engine)
        schema = SchemaModel(
            database=full.database,
            dialect=full.dialect,
            tables={"pump_ident": full.tables["pump_ident"]},
        )
        plan = make_plan({"pump_ident": {"id": "keep", "label": "keep", "shout": "keep"}})

        with engine.connect() as source, target_engine.connect() as target:
            try:
                result = pump_plan(
                    source, target, StrategyEngine(TEST_SECRET), plan, schema, TEST_SECRET
                )
            finally:
                source.invalidate()  # the session is read-only; keep it out of the pool

        assert result.rows_written == 2
        with target_engine.begin() as connection:
            copied = connection.execute(
                sa.text("SELECT id, label, shout FROM pump_ident ORDER BY id")
            ).all()
            assert [tuple(row) for row in copied] == [(1, "a", "A"), (3, "c", "C")]
            # The identity sequence was moved past the pumped keys.
            next_id = connection.execute(
                sa.text("INSERT INTO pump_ident (label) VALUES ('d') RETURNING id")
            ).scalar_one()
            assert next_id == 4
    finally:
        from dbmask.audit import metadata as audit_metadata

        for created in (engine, target_engine):
            with created.begin() as connection:
                connection.execute(sa.text("DROP TABLE IF EXISTS pump_ident"))
        with target_engine.begin() as connection:
            audit_metadata.drop_all(connection, checkfirst=True)
