"""`null` on a column that is not text: the strategy init proposes for a date of birth.

On PostgreSQL a batch is written as `UPDATE ... FROM (VALUES ...)`, and a VALUES column that
holds nothing but NULL is typed `text`. Assigning that to a `date`, `timestamp`, `numeric` or
`boolean` column is a type error, so `check` passed and every such run died at the first
batch of the first table with a nulled non-text column.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask.cli import main
from dbmask.errors import EXIT_OK
from tests.conftest import TEST_SECRET

pytestmark = pytest.mark.integration

NULLED = ("date_of_birth", "last_seen_at", "credit_limit", "is_verified")


@pytest.fixture
def people(fixture_schema: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[sa.Table]:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    extra = sa.MetaData()
    table = sa.Table(
        "people",
        extra,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("full_name", sa.String(120), nullable=True),
        sa.Column("date_of_birth", sa.Date, nullable=True),
        sa.Column("last_seen_at", sa.DateTime, nullable=True),
        sa.Column("credit_limit", sa.Numeric(10, 2), nullable=True),
        sa.Column("is_verified", sa.Boolean, nullable=True),
    )
    extra.create_all(fixture_schema)
    with fixture_schema.begin() as connection:
        connection.execute(
            sa.insert(table),
            [
                {
                    "id": index,
                    "full_name": f"Person {index}",
                    "date_of_birth": date(1980, 1, index),
                    "last_seen_at": datetime(2026, 1, index, 9, 30),
                    "credit_limit": Decimal("100.50"),
                    "is_verified": index % 2 == 0,
                }
                for index in range(1, 6)
            ],
        )
    try:
        yield table
    finally:
        extra.drop_all(fixture_schema)


def test_null_strategy_on_non_text_columns_masks_every_row(
    fixture_schema: Engine, people: sa.Table, tmp_path: Path
) -> None:
    url = fixture_schema.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    text = path.read_text(encoding="utf-8")
    for column in NULLED:
        text, replaced = re.subn(rf"(?m)^{column}(\s*)= .*$", rf'{column}\1= "null"', text)
        assert replaced == 1, column
    path.write_text(text, encoding="utf-8")
    assert main(["--config", str(path), "check", "--url", url]) == EXIT_OK

    # A batch size of 2 puts several batches, and a short last one, through the same path.
    text = path.read_text(encoding="utf-8").replace("batch_size = 5000", "batch_size = 2")
    path.write_text(text, encoding="utf-8")
    assert main(["--config", str(path), "mask", "--url", url]) == EXIT_OK

    with fixture_schema.connect() as connection:
        rows = connection.execute(sa.select(people).order_by(people.c.id)).mappings().all()
    assert len(rows) == 5
    for row in rows:
        assert all(row[column] is None for column in NULLED), dict(row)
        assert row["full_name"] is not None
        assert not str(row["full_name"]).startswith("Person ")
