"""Enum columns take only their own labels, so no generated or redacted text fits them.

SQLAlchemy reflects an enum as a String, so dbmask used to treat it as text: init proposed
`redact` with "MASKED" for `address_type` (the name matches the address pattern and the
labels are long enough for "MASKED"), `check` passed, and the run failed at that table's
first UPDATE after the tables before it had been rewritten.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask.cli import main
from dbmask.config import build_plan
from dbmask.drift import MODE_MASK, SEVERITY_COMPAT, find_findings
from dbmask.errors import EXIT_OK
from dbmask.introspect import introspect
from tests.conftest import TEST_SECRET

pytestmark = pytest.mark.integration


@pytest.fixture
def shipments(fixture_schema: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[sa.Table]:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    extra = sa.MetaData()
    table = sa.Table(
        "shipments",
        extra,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column(
            "address_type",
            sa.Enum("residential", "business", name="address_kind"),
            nullable=False,
        ),
        sa.Column(
            "delivery_address_kind",
            sa.Enum("residential", "business", name="delivery_kind"),
            nullable=True,
        ),
    )
    extra.create_all(fixture_schema)
    with fixture_schema.begin() as connection:
        connection.execute(
            sa.insert(table),
            [
                {"id": 1, "address_type": "residential", "delivery_address_kind": "business"},
                {"id": 2, "address_type": "business", "delivery_address_kind": None},
            ],
        )
    try:
        yield table
    finally:
        extra.drop_all(fixture_schema)


def test_init_proposes_only_what_an_enum_accepts_and_the_run_succeeds(
    fixture_schema: Engine, shipments: sa.Table, tmp_path: Path
) -> None:
    url = fixture_schema.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    plan = build_plan(tomllib.loads(path.read_text(encoding="utf-8")), path)
    assert plan.tables["shipments"]["address_type"].strategy == "keep"
    assert plan.tables["shipments"]["delivery_address_kind"].strategy == "null"

    assert main(["--config", str(path), "check", "--url", url]) == EXIT_OK
    assert main(["--config", str(path), "mask", "--url", url]) == EXIT_OK
    with fixture_schema.connect() as connection:
        kinds = connection.execute(
            sa.select(shipments.c.delivery_address_kind).order_by(shipments.c.id)
        ).all()
    assert kinds == [(None,), (None,)]


def test_check_refuses_text_strategies_on_an_enum_column(
    fixture_schema: Engine, shipments: sa.Table, tmp_path: Path
) -> None:
    url = fixture_schema.url.render_as_string(hide_password=False)
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    columns = data["tables"]["shipments"]["columns"]
    columns["address_type"] = {"strategy": "redact", "value": "MASKED"}
    columns["delivery_address_kind"] = "fake_address"
    plan = build_plan(data, path)

    findings = find_findings(plan, introspect(fixture_schema), MODE_MASK)
    compat = sorted(f.subject for f in findings if f.severity == SEVERITY_COMPAT)
    assert compat == ["shipments.address_type", "shipments.delivery_address_kind"]
