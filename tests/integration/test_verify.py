"""`dbmask verify` end to end against real PostgreSQL and MySQL, through the CLI."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from dbmask.cli import main
from dbmask.errors import EXIT_FINDINGS, EXIT_OK
from dbmask.verify import _read_only_session
from tests.conftest import SENTINELS, TEST_SECRET

pytestmark = pytest.mark.integration


@pytest.fixture
def url(fixture_schema: Engine, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DBMASK_SECRET", TEST_SECRET)
    for name in ("DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)
    return fixture_schema.url.render_as_string(hide_password=False)


@pytest.fixture
def masked(url: str, tmp_path: Path) -> Path:
    """A masked fixture database and the config it was masked with."""
    path = tmp_path / "dbmask.toml"
    assert main(["init", "--url", url, "-o", str(path)]) == EXIT_OK
    text = path.read_text().replace(
        'customer_email = "fake_email"',
        'customer_email = { strategy = "fake_email", unique = true }',
    )
    text += '\n[[verify.joins]]\nleft = "users.email"\nright = "orders.customer_email"\n'
    path.write_text(text)
    assert main(["--config", str(path), "mask", "--url", url]) == EXIT_OK
    return path


def test_a_masked_copy_passes_every_check(
    masked: Path, url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    assert main(["--config", str(masked), "verify", "--url", url]) == EXIT_OK

    out, err = capsys.readouterr()
    # Three foreign keys, one join pair, one unique index over a masked column.
    assert out == "verification passed: 5 checks\n"
    assert "verify.check_passed check=fk fk=fk_orders_user orphans=0" in err
    assert "verify.check_passed check=join pair=users.email~orders.customer_email orphans=0" in err
    assert "verify.check_passed check=unique index=ix_users_email duplicates=0" in err
    assert "check_failed" not in err
    assert not any(sentinel in out + err for sentinel in SENTINELS)


def test_verify_compares_row_counts_with_a_source(
    masked: Path, url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    # The copy is its own source here, so every count must agree.
    assert main(["--config", str(masked), "verify", "--url", url, "--source-url", url]) == EXIT_OK

    out, err = capsys.readouterr()
    assert out == "verification passed: 9 checks\n"
    assert "verify.check_passed check=rowcount table=users source=3 target=3" in err


def test_a_broken_join_pair_fails_with_exit_3(
    fixture_schema: Engine, masked: Path, url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with fixture_schema.begin() as connection:
        connection.execute(sa.text("UPDATE orders SET customer_email = 'drifted' WHERE id = 4"))
    capsys.readouterr()

    assert main(["--config", str(masked), "verify", "--url", url]) == EXIT_FINDINGS

    err = capsys.readouterr().err
    assert "verify.check_failed check=join pair=users.email~orders.customer_email orphans=1" in err
    assert err.endswith(
        "error[E_VERIFY]: 1 of 5 checks failed; this copy must not be used until re-created\n"
    )
    assert "drifted" not in err


def test_an_orphaned_foreign_key_fails(
    fixture_schema: Engine, masked: Path, url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with fixture_schema.begin() as connection:
        # Constraint enforcement is switched off for this session only, to plant an orphan
        # the way a partial restore or a disabled-trigger load leaves one behind.
        if fixture_schema.dialect.name == "postgresql":
            connection.execute(sa.text("SET LOCAL session_replication_role = replica"))
        else:
            connection.execute(sa.text("SET FOREIGN_KEY_CHECKS = 0"))
        connection.execute(
            sa.text("INSERT INTO addresses VALUES (99, 404, 'street', 'city', '00000')")
        )
        if fixture_schema.dialect.name == "mysql":
            connection.execute(sa.text("SET FOREIGN_KEY_CHECKS = 1"))
    capsys.readouterr()

    assert main(["--config", str(masked), "verify", "--url", url]) == EXIT_FINDINGS

    err = capsys.readouterr().err
    assert "verify.check_failed check=fk fk=fk_addresses_user orphans=1" in err
    assert "404" not in err


def test_the_verify_session_cannot_write(fixture_schema: Engine) -> None:
    with (
        _read_only_session(fixture_schema, "the database") as connection,
        pytest.raises(SQLAlchemyError),
    ):
        connection.execute(sa.text("UPDATE users SET age = age + 1"))

    # The read-only session was discarded, not pooled: the engine can still write.
    with fixture_schema.begin() as connection:
        connection.execute(sa.text("UPDATE users SET age = age WHERE id = 1"))
