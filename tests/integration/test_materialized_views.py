"""PostgreSQL materialized views hold a copy of rows, so they are refreshed after a run.

A materialized view stores its query's result when it is created or refreshed. `mask`
rewrote the tables under it and left the stored copy, real emails included, in place, and
post-run verification still passed. A run now refreshes every populated materialized view
(dependencies first) before it records itself complete, and `check`, the run preflights and
`verify` refuse one that this user cannot refresh, because its rows would stay real.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from dbmask.cli import main
from dbmask.errors import EXIT_FINDINGS, EXIT_OK, EXIT_RUNTIME
from dbmask.introspect import introspect
from tests.conftest import SENTINEL_EMAIL, TEST_SECRET, USER_ROWS

pytestmark = pytest.mark.integration

LIMITED_ROLE = "dbmask_mv_limited"
LIMITED_PASSWORD = "limited-role-password"

# Named so alphabetical order would refresh the dependent view first, from stale rows.
DDL = (
    "CREATE MATERIALIZED VIEW z_emails AS SELECT id, email FROM users",
    "CREATE VIEW mid_emails AS SELECT id, email FROM z_emails",
    "CREATE MATERIALIZED VIEW a_contacts AS SELECT id, email FROM mid_emails",
    "CREATE MATERIALIZED VIEW m_unloaded AS SELECT id, email FROM users WITH NO DATA",
)
DROP = (
    "DROP MATERIALIZED VIEW IF EXISTS a_contacts, m_unloaded",
    "DROP VIEW IF EXISTS mid_emails",
    "DROP MATERIALIZED VIEW IF EXISTS z_emails",
)


def create(engine: Engine) -> None:
    with engine.begin() as connection:
        for statement in (*DROP, *DDL):
            connection.execute(sa.text(statement))


def drop(engine: Engine) -> None:
    with engine.begin() as connection:
        for statement in DROP:
            connection.execute(sa.text(statement))


def render(engine: Engine) -> str:
    return engine.url.render_as_string(hide_password=False)


@pytest.fixture
def with_views(
    fixture_schema: Engine, dialect: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    if dialect != "postgresql":
        pytest.skip("materialized views are PostgreSQL behaviour")
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    create(fixture_schema)
    try:
        yield fixture_schema
    finally:
        drop(fixture_schema)


def emails(engine: Engine, relation: str) -> list[object]:
    with engine.connect() as connection:
        return list(
            connection.execute(sa.text(f"SELECT email FROM {relation} ORDER BY id")).scalars()
        )


def populated(engine: Engine, relation: str) -> bool:
    with engine.connect() as connection:
        return bool(
            connection.execute(
                sa.text("SELECT relispopulated FROM pg_class WHERE relname = :name"),
                {"name": relation},
            ).scalar_one()
        )


def init(url: str, tmp_path: Path) -> Path:
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    return path


def test_introspect_lists_materialized_views_in_refresh_order(with_views: Engine) -> None:
    views = introspect(with_views).materialized_views
    assert [view.name for view in views] == ["m_unloaded", "z_emails", "a_contacts"]
    assert {view.name: view.populated for view in views} == {
        "a_contacts": True,
        "m_unloaded": False,
        "z_emails": True,
    }
    assert all(view.refreshable for view in views)


def test_mask_refreshes_populated_views_dependencies_first(
    with_views: Engine, tmp_path: Path
) -> None:
    url = render(with_views)
    config = init(url, tmp_path)
    assert SENTINEL_EMAIL in emails(with_views, "a_contacts")

    assert main(["--config", str(config), "mask", "--url", url]) == EXIT_OK

    masked = emails(with_views, "users")
    assert masked != [row["email"] for row in USER_ROWS]
    assert emails(with_views, "z_emails") == masked
    assert emails(with_views, "a_contacts") == masked
    # A view that held no rows holds none still: refreshing it was not asked for.
    assert not populated(with_views, "m_unloaded")


def test_pump_refreshes_populated_views_in_the_target(
    with_views: Engine, pump_target: Engine, tmp_path: Path
) -> None:
    create(pump_target)  # populated, with no rows: the target tables are empty
    try:
        config = init(render(with_views), tmp_path)
        args = ["--source-url", render(with_views), "--target-url", render(pump_target)]
        assert main(["--config", str(config), "pump", *args]) == EXIT_OK
        pumped = emails(pump_target, "users")
        assert len(pumped) == len(USER_ROWS)
        assert emails(pump_target, "a_contacts") == pumped
        assert not populated(pump_target, "m_unloaded")
    finally:
        drop(pump_target)


@pytest.fixture
def limited_url(with_views: Engine) -> Iterator[str]:
    """A login that may read everything but owns none of the views, so cannot refresh them."""
    drop_role(with_views)
    with with_views.begin() as connection:
        connection.execute(
            sa.text(f"CREATE ROLE {LIMITED_ROLE} LOGIN PASSWORD '{LIMITED_PASSWORD}'")
        )
        connection.execute(
            sa.text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {LIMITED_ROLE}")
        )
    url = with_views.url.set(username=LIMITED_ROLE, password=LIMITED_PASSWORD)
    try:
        yield url.render_as_string(hide_password=False)
    finally:
        drop_role(with_views)


def drop_role(engine: Engine) -> None:
    with engine.begin() as connection:
        exists = connection.execute(
            sa.text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": LIMITED_ROLE}
        ).first()
        if exists:
            connection.execute(sa.text(f"DROP OWNED BY {LIMITED_ROLE}"))
            connection.execute(sa.text(f"DROP ROLE {LIMITED_ROLE}"))


def test_check_refuses_a_populated_view_this_user_cannot_refresh(
    with_views: Engine, limited_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = init(render(with_views), tmp_path)
    capsys.readouterr()
    assert main(["--config", str(config), "check", "--url", limited_url]) == EXIT_FINDINGS
    out = capsys.readouterr().out
    assert "a_contacts" in out and "z_emails" in out
    assert "m_unloaded" not in out  # holds no rows, so nothing real is left in it


def test_verify_fails_a_populated_view_this_user_cannot_refresh(
    with_views: Engine, limited_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = init(render(with_views), tmp_path)
    assert main(["--config", str(config), "verify", "--url", limited_url]) == EXIT_FINDINGS
    assert "check=matview view=z_emails refreshable=no" in capsys.readouterr().err
    # The owner can refresh them, so the same copy verifies for the owner.
    assert main(["--config", str(config), "verify", "--url", render(with_views)]) == EXIT_OK


def test_a_failed_refresh_fails_the_run_and_resume_retries_it(
    with_views: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A view whose refresh divides by a guard value: zero makes its refresh fail.
    with with_views.begin() as connection:
        connection.execute(sa.text("CREATE TABLE mv_guard (id integer PRIMARY KEY, n integer)"))
        connection.execute(sa.text("INSERT INTO mv_guard VALUES (1, 1)"))
        connection.execute(
            sa.text(
                "CREATE MATERIALIZED VIEW guarded AS SELECT u.id, u.email, "
                "1 / (SELECT n FROM mv_guard) AS one FROM users u"
            )
        )
    try:
        url = render(with_views)
        config = init(url, tmp_path)
        with with_views.begin() as connection:
            connection.execute(sa.text("UPDATE mv_guard SET n = 0"))
        assert main(["--config", str(config), "mask", "--url", url]) == EXIT_RUNTIME
        assert "refreshing materialized view guarded failed" in capsys.readouterr().err
        assert SENTINEL_EMAIL in emails(with_views, "guarded")

        with with_views.begin() as connection:
            connection.execute(sa.text("UPDATE mv_guard SET n = 1"))
        assert main(["--config", str(config), "mask", "--url", url, "--resume"]) == EXIT_OK
        assert emails(with_views, "guarded") == emails(with_views, "users")
        assert SENTINEL_EMAIL not in emails(with_views, "guarded")
    finally:
        with with_views.begin() as connection:
            connection.execute(sa.text("DROP MATERIALIZED VIEW IF EXISTS guarded"))
            connection.execute(sa.text("DROP TABLE IF EXISTS mv_guard"))
