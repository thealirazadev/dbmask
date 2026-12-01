"""The project secret's strength checks, beyond its minimum length."""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest

from dbmask.cli import MIN_SECRET_LENGTH, SECRET_ENV, load_secret, main, secret_weakness
from dbmask.errors import EXIT_CONFIG, DbmaskError, ErrorCode

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def example_secret() -> str:
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{SECRET_ENV}="):
            return line.split("=", 1)[1]
    raise AssertionError(f"{SECRET_ENV} missing from .env.example")


def test_the_shipped_example_secret_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # 37 characters, so it used to pass. Anyone who has read the README knows it, and with it
    # can re-derive every masked value of a copy masked under it.
    placeholder = example_secret()
    assert len(placeholder) >= MIN_SECRET_LENGTH
    monkeypatch.setenv(SECRET_ENV, placeholder)
    with pytest.raises(DbmaskError) as caught:
        load_secret()
    assert caught.value.code is ErrorCode.E_CONFIG
    assert "placeholder" in caught.value.message
    assert placeholder not in caught.value.message


@pytest.mark.parametrize(
    "secret",
    [
        "a" * 32,
        "ab" * 20,
        "0123456" * 5,
        "PLACEHOLDER-secret-value-1234567890",
        "please-ChangeMe-before-using-this-in-prod",
    ],
)
def test_weak_secrets_of_valid_length_are_refused(secret: str) -> None:
    assert len(secret) >= MIN_SECRET_LENGTH
    assert secret_weakness(secret) is not None


def test_a_repeated_sequence_with_many_distinct_characters_is_refused() -> None:
    secret = "Xk9#mQ2!vL7@" * 3
    assert len(set(secret)) >= 8
    reason = secret_weakness(secret)
    assert reason is not None
    assert "repeated" in reason


@pytest.mark.parametrize(
    "secret",
    [
        "unit-test-secret-of-at-least-32-chars",
        "integration-secret-of-at-least-32-characters",
        "correct-horse-battery-staple-orbit-lantern",
    ],
)
def test_ordinary_secrets_pass(secret: str) -> None:
    assert secret_weakness(secret) is None


def test_generated_tokens_pass() -> None:
    for _ in range(2000):
        assert secret_weakness(secrets.token_urlsafe(32)) is None
        assert secret_weakness(secrets.token_hex(16)) is None


def test_cli_reports_a_weak_secret_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    weak = "z" * 40
    monkeypatch.setenv(SECRET_ENV, weak)
    monkeypatch.setenv("DBMASK_URL", "postgresql+psycopg://u:p@localhost:5432/app_staging")
    config = tmp_path / "dbmask.toml"
    config.write_text('[tables.users.columns]\nid = "keep"\n', encoding="utf-8")
    assert main(["--config", str(config), "check"]) == EXIT_CONFIG
    err = capsys.readouterr().err
    assert err.startswith("error[E_CONFIG]: DBMASK_SECRET uses fewer than 8 distinct characters")
    assert "secrets.token_urlsafe(32)" in err
    assert weak not in err
