"""A failed run records the rows it already rewrote, not 0."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from dbmask.audit import audit_table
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
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    text = path.read_text().replace("batch_size = 5000", "batch_size = 1")
    path.write_text(text)
    return path


def audit_rows(engine: Engine) -> list[tuple[str, int]]:
    with engine.connect() as conn:
        query = sa.select(audit_table.c.status, audit_table.c.rows_masked)
        return [(row.status, row.rows_masked) for row in conn.execute(query)]


def test_failed_run_records_committed_rows_and_resume_completes_the_count(
    fixture_schema: Engine, url: str, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dbmask import runner_mask

    real = runner_mask.update_batch
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 3:
            raise RuntimeError("simulated crash between batches")
        return real(*args, **kwargs)

    args = ["--config", str(config), "mask", "--url", url]
    monkeypatch.setattr(runner_mask, "update_batch", flaky)
    assert main(args) != EXIT_OK
    # Three one-row batches were committed before the crash.
    assert audit_rows(fixture_schema) == [("failed", 3)]

    monkeypatch.setattr(runner_mask, "update_batch", real)
    assert main([*args, "--resume"]) == EXIT_OK
    # addresses 3 + order_items 5 + orders 4 + users 3, counted once across both attempts.
    assert audit_rows(fixture_schema) == [("completed", 15)]
