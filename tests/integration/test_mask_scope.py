"""What a mask run touches: tables with nothing to mask are skipped, not scanned."""

import re
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from dbmask.audit import progress_table
from dbmask.cli import main
from dbmask.errors import EXIT_OK
from tests.conftest import TEST_SECRET

pytestmark = pytest.mark.integration


@pytest.fixture
def url(fixture_schema: Engine, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    return fixture_schema.url.render_as_string(hide_password=False)


@pytest.fixture
def config(url: str, tmp_path: Path) -> Path:
    # init flags order_items.note as free text; keeping it leaves order_items with keys and
    # keep columns only (sku matches no PII pattern), the keep-only table under test.
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    text = path.read_text().replace(
        'customer_email = "fake_email"',
        'customer_email = { strategy = "fake_email", unique = true }',
    )
    text, kept = re.subn(r"(?m)^note(\s*)= .*$", r'note\1= "keep"', text)
    assert kept == 1
    path.write_text(text)
    return path


def test_a_keep_only_table_is_skipped_and_never_gets_progress(
    fixture_schema: Engine, url: str, config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--config", str(config), "mask", "--url", url]) == EXIT_OK

    out, err = capsys.readouterr()
    assert "mask.table_skipped table=order_items reason=nothing_to_mask" in err
    # 3 users + 3 addresses + 4 orders; the 5 order_items rows are not counted as masked.
    assert "masked 10 rows across 3 tables" in out
    with fixture_schema.connect() as connection:
        tables = set(connection.execute(sa.select(progress_table.c.table_name)).scalars())
    assert tables == {"addresses", "orders", "users"}


def test_dry_run_names_the_tables_it_would_skip(
    url: str, config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    assert main(["--config", str(config), "mask", "--url", url, "--dry-run"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "  order_items\n" not in out
    assert "would skip (nothing to mask): order_items\n" in out
