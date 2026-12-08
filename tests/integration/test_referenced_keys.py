"""A unique column that another table's foreign key points at is a key, so it stays keep.

`check` once passed a config that masked `accounts.email` while `invoices.account_email`
referenced it: the first UPDATE of accounts then failed on the foreign key, after every table
before it alphabetically had been rewritten, and pump would fail the same way on its first
child row. init proposed exactly that config.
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
def referenced(fixture_schema: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    extra = sa.MetaData()
    accounts = sa.Table(
        "accounts",
        extra,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("email", sa.String(120), nullable=False, unique=True),
    )
    invoices = sa.Table(
        "invoices",
        extra,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("account_email", sa.String(120), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_email"], ["accounts.email"], name="fk_invoices_account_email"
        ),
    )
    extra.create_all(fixture_schema)
    with fixture_schema.begin() as connection:
        connection.execute(sa.insert(accounts), [{"id": 1, "email": "billing@example.com"}])
        connection.execute(sa.insert(invoices), [{"id": 1, "account_email": "billing@example.com"}])
    try:
        yield fixture_schema.url.render_as_string(hide_password=False)
    finally:
        extra.drop_all(fixture_schema)


def test_init_keeps_a_referenced_unique_column_and_the_run_succeeds(
    referenced: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", referenced, "-o", str(path)]) == EXIT_OK
    plan = build_plan(tomllib.loads(path.read_text(encoding="utf-8")), path)
    assert plan.tables["accounts"]["email"].strategy == "keep"

    assert main(["--config", str(path), "check", "--url", referenced]) == EXIT_OK
    assert main(["--config", str(path), "mask", "--url", referenced]) == EXIT_OK
    assert "verification passed" in capsys.readouterr().out


def test_check_refuses_masking_a_column_a_foreign_key_refers_to(
    referenced: str, fixture_schema: Engine, tmp_path: Path
) -> None:
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", referenced, "-o", str(path)]) == EXIT_OK
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    data["tables"]["accounts"]["columns"]["email"] = {"strategy": "fake_email", "unique": True}
    plan = build_plan(data, path)

    findings = find_findings(plan, introspect(fixture_schema), MODE_MASK)
    compat = [f for f in findings if f.severity == SEVERITY_COMPAT]
    assert [f.subject for f in compat] == ["accounts.email"]
    assert "fk_invoices_account_email" in compat[0].message
    assert '"keep"' in compat[0].message
