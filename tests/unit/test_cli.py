"""CLI skeleton: command surface, secret handling, and the exit-code contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from dbmask.cli import MIN_SECRET_LENGTH, SECRET_ENV, load_secret, main
from dbmask.errors import (
    EXIT_CONFIG,
    EXIT_OK,
    EXIT_SAFETY,
    DbmaskError,
    ErrorCode,
)

SECRET = "unit-test-secret-of-at-least-32-chars"

CONFIG = (
    '[safety]\ndatabase_name_pattern = "_staging$"\n\n'
    '[tables.users.columns]\nid = "keep"\nemail = { strategy = "fake_email", unique = true }\n'
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DBMASK_SECRET", "DBMASK_URL", "DBMASK_SOURCE_URL", "DBMASK_TARGET_URL"):
        monkeypatch.delenv(name, raising=False)


def write_config(tmp_path: Path) -> Path:
    path = tmp_path / "dbmask.toml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def test_help_lists_the_five_commands(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == EXIT_OK
    out = capsys.readouterr().out
    for command in ("init", "check", "mask", "pump", "verify"):
        assert command in out


def test_version_exits_zero() -> None:
    assert main(["--version"]) == EXIT_OK


def test_mask_without_config_is_a_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--config", str(tmp_path / "absent.toml"), "mask"]) == EXIT_CONFIG
    err = capsys.readouterr().err
    assert err.startswith("error[E_CONFIG]: ")
    assert err.count("\n") == 1


def test_missing_secret_is_refused_without_echoing_anything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--config", str(write_config(tmp_path)), "mask"]) == EXIT_CONFIG
    err = capsys.readouterr().err
    assert err == (
        f"error[E_CONFIG]: {SECRET_ENV} is not set; export a project secret of at least "
        f"{MIN_SECRET_LENGTH} characters\n"
    )


def test_short_secret_is_refused_without_echoing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, "too-short")
    assert main(["--config", str(write_config(tmp_path)), "mask"]) == EXIT_CONFIG
    err = capsys.readouterr().err
    assert "too-short" not in err
    assert f"{MIN_SECRET_LENGTH} characters" in err


def test_missing_url_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    assert main(["--config", str(write_config(tmp_path)), "check"]) == EXIT_CONFIG
    assert "DBMASK_URL" in capsys.readouterr().err


def test_unknown_command_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["nope"]) == EXIT_CONFIG
    assert capsys.readouterr().err.startswith("error[E_CONFIG]: ")


def test_verify_refuses_a_database_outside_the_safety_pattern_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    # Port 1 is never listening: getting past the pattern would surface as E_CONNECT.
    monkeypatch.setenv("DBMASK_URL", "postgresql+psycopg://u:p@localhost:1/app_prod")
    assert main(["--config", str(write_config(tmp_path)), "verify"]) == EXIT_SAFETY
    err = capsys.readouterr().err
    assert err.startswith('error[E_SAFETY]: database "app_prod" does not match')
    assert "u:p" not in err


def test_verify_without_a_url_is_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    assert main(["--config", str(write_config(tmp_path)), "verify"]) == EXIT_CONFIG
    assert "DBMASK_URL" in capsys.readouterr().err


def test_pump_refuses_a_target_outside_the_pattern_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    monkeypatch.setenv("DBMASK_SOURCE_URL", "postgresql+psycopg://u:p@localhost:1/app_staging")
    monkeypatch.setenv("DBMASK_TARGET_URL", "postgresql+psycopg://u:p@localhost:1/app_prod")
    assert main(["--config", str(write_config(tmp_path)), "pump"]) == EXIT_SAFETY
    assert capsys.readouterr().err.startswith('error[E_SAFETY]: database "app_prod"')


def test_pump_refuses_the_same_database_as_source_and_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    # Different passwords, same database: still the same place, so still refused.
    monkeypatch.setenv("DBMASK_SOURCE_URL", "postgresql+psycopg://a:x@localhost:1/app_staging")
    monkeypatch.setenv("DBMASK_TARGET_URL", "postgresql+psycopg://b:y@localhost:1/app_staging")
    assert main(["--config", str(write_config(tmp_path)), "pump"]) == EXIT_SAFETY
    assert "same database" in capsys.readouterr().err


def test_mask_help_documents_allow_remasked_as_dangerous(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["mask", "--help"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "--allow-remasked" in out
    assert "DANGEROUS" in out


def test_load_secret_accepts_a_long_enough_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    assert load_secret() == SECRET


def test_load_secret_raises_config_error_when_absent() -> None:
    with pytest.raises(DbmaskError) as caught:
        load_secret()
    assert caught.value.code is ErrorCode.E_CONFIG
    assert caught.value.exit_code == EXIT_CONFIG


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@localhost:1/app_staging?dbname=app_prod",
        "mysql+pymysql://u:p@localhost:1/app_staging?database=app_prod",
        "mysql+pymysql://u:p@localhost:1/app_staging?charset=utf8mb4&db=app_prod",
    ],
)
@pytest.mark.parametrize("command", ["check", "mask", "verify"])
def test_a_database_named_in_the_query_string_is_refused_before_connecting(
    url: str,
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The driver connects to the query's database, not the path's, so the safety pattern
    # matched app_staging while the run would have opened, and masked, app_prod.
    monkeypatch.setenv(SECRET_ENV, SECRET)
    monkeypatch.setenv("DBMASK_URL", url)
    assert main(["--config", str(write_config(tmp_path)), command]) == EXIT_CONFIG
    err = capsys.readouterr().err
    assert err.startswith("error[E_CONFIG]: database URL names a database in its query string")
    assert "u:p" not in err


def test_pump_refuses_a_target_that_names_its_database_in_the_query_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SECRET_ENV, SECRET)
    source = "postgresql+psycopg://u:p@localhost:1/app_prod"
    target = "postgresql+psycopg://u:p@localhost:1/app_staging?dbname=app_prod"
    arguments = ["--config", str(write_config(tmp_path)), "pump"]
    assert main([*arguments, "--source-url", source, "--target-url", target]) == EXIT_CONFIG
    assert "query string" in capsys.readouterr().err
