"""A value the database refuses mid-run is reported as E_MASK naming the table and constraint.

docs/api-contracts.md promises `error[E_MASK]: ... violated writing batch N of <table>; batch
rolled back` for a unique, CHECK or NOT NULL violation. The runner let the driver's
IntegrityError escape instead, so the operator got `E_INTERNAL: unexpected IntegrityError ...
report it`, with nothing naming the table or the constraint that refused the value.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask.audit import audit_table
from dbmask.cli import main
from dbmask.errors import EXIT_OK, EXIT_RUNTIME
from tests.conftest import SENTINELS, TEST_SECRET

pytestmark = pytest.mark.integration

REAL_NAME = "Pat Realname"


@pytest.fixture
def guarded(fixture_schema: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    extra = sa.MetaData()
    # A CHECK the masked value cannot meet: the database is the final validator of values
    # dbmask cannot predict.
    table = sa.Table(
        "members",
        extra,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.CheckConstraint("full_name LIKE 'Pat %'", name="ck_members_full_name"),
    )
    extra.create_all(fixture_schema)
    with fixture_schema.begin() as connection:
        connection.execute(
            sa.insert(table), [{"id": index, "full_name": REAL_NAME} for index in (1, 2, 3)]
        )
    try:
        yield fixture_schema.url.render_as_string(hide_password=False)
    finally:
        extra.drop_all(fixture_schema)


def test_a_refused_write_is_e_mask_naming_table_and_constraint(
    fixture_schema: Engine, guarded: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", guarded, "-o", str(path)]) == EXIT_OK
    path.write_text(
        path.read_text(encoding="utf-8").replace("batch_size = 5000", "batch_size = 2"),
        encoding="utf-8",
    )
    capsys.readouterr()

    assert main(["--config", str(path), "mask", "--url", guarded]) == EXIT_RUNTIME

    out, err = capsys.readouterr()
    line = err.strip().splitlines()[-1]
    assert line.startswith("error[E_MASK]: "), line
    assert re.search(r"batch 1 of members", line), line
    assert "ck_members_full_name" in line
    assert "rolled back" in line
    for value in (REAL_NAME, *SENTINELS):
        assert value not in out + err

    with fixture_schema.connect() as connection:
        statuses = connection.execute(sa.select(audit_table.c.status)).scalars().all()
        names = set(connection.execute(sa.text("SELECT full_name FROM members")).scalars())
    assert statuses == ["failed"]
    assert names == {REAL_NAME}  # the refused batch was rolled back, not half written
