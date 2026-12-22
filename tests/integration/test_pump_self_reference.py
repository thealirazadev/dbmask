"""pump of a table whose foreign key points at the table itself.

Rows load in primary key order, so a row whose parent has a higher key used to reach the
target before its parent, and the whole pump failed on the foreign key.
"""

from collections.abc import Iterator
from dataclasses import replace

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from tests.conftest import TEST_SECRET, make_plan

pytestmark = pytest.mark.integration

DDL = (
    "CREATE TABLE pump_staff ("
    " id INTEGER PRIMARY KEY, label VARCHAR(20) NOT NULL, manager_id INTEGER NULL,"
    " mentor_id INTEGER NULL,"
    " CONSTRAINT fk_pump_staff_manager FOREIGN KEY (manager_id) REFERENCES pump_staff (id),"
    " CONSTRAINT fk_pump_staff_mentor FOREIGN KEY (mentor_id) REFERENCES pump_staff (id))"
)
RULES = {"id": "keep", "label": "keep", "manager_id": "keep", "mentor_id": "keep"}
# id 1 reports to 3 and 4 is mentored by 1: both point forward or back across the key order.
ROWS = [(3, "boss", None, None), (2, "peer", 3, None), (1, "report", 3, 2), (4, "new", 1, 1)]


@pytest.fixture
def staff(engine: Engine, target_engine: Engine) -> Iterator[None]:
    from dbmask.audit import metadata as audit_metadata

    with target_engine.begin() as connection:
        audit_metadata.drop_all(connection, checkfirst=True)
    for created in (engine, target_engine):
        with created.begin() as connection:
            connection.execute(sa.text("DROP TABLE IF EXISTS pump_staff"))
            connection.execute(sa.text(DDL))
    with engine.begin() as connection:
        # The boss first, so the source accepts every row as it is inserted.
        for row in ROWS:
            connection.execute(
                sa.text("INSERT INTO pump_staff VALUES (:id, :label, :manager, :mentor)"),
                dict(zip(("id", "label", "manager", "mentor"), row, strict=True)),
            )
    try:
        yield
    finally:
        for created in (engine, target_engine):
            with created.begin() as connection:
                connection.execute(sa.text("DROP TABLE IF EXISTS pump_staff"))
        with target_engine.begin() as connection:
            audit_metadata.drop_all(connection, checkfirst=True)


def pump_staff(engine: Engine, target_engine: Engine, batch_size: int) -> int:
    from dbmask.introspect import SchemaModel, introspect
    from dbmask.runner_pump import pump_plan
    from dbmask.strategies import StrategyEngine

    full = introspect(engine)
    schema = SchemaModel(
        database=full.database,
        dialect=full.dialect,
        tables={"pump_staff": full.tables["pump_staff"]},
    )
    plan = make_plan({"pump_staff": RULES})
    plan = replace(plan, settings=replace(plan.settings, batch_size=batch_size))
    with engine.connect() as source, target_engine.connect() as target:
        try:
            result = pump_plan(
                source, target, StrategyEngine(TEST_SECRET), plan, schema, TEST_SECRET
            )
        finally:
            source.invalidate()  # the session is read-only; keep it out of the pool
    return result.rows_written


@pytest.mark.parametrize("batch_size", [1, 1000])
def test_a_row_whose_parent_has_a_higher_key_is_pumped(
    engine: Engine, target_engine: Engine, staff: None, batch_size: int
) -> None:
    assert pump_staff(engine, target_engine, batch_size) == len(ROWS)

    with target_engine.connect() as connection:
        copied = connection.execute(
            sa.text("SELECT id, label, manager_id, mentor_id FROM pump_staff ORDER BY id")
        ).all()
    assert [tuple(row) for row in copied] == sorted(ROWS)
