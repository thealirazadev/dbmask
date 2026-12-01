"""Email case variants in a unique column, against the real databases.

PostgreSQL compares text exactly, so a unique index happily holds `Second.Person@...` and
`second.person@...` side by side. `fake_email` folds case before hashing, which used to give
both rows the same base address and the same unique suffix, and the run died partway on a
unique violation after earlier tables were already rewritten.
"""

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from dbmask.cli import main
from dbmask.errors import EXIT_OK
from tests.conftest import TEST_SECRET, USER_ROWS, users_table

pytestmark = pytest.mark.integration

CASE_VARIANT = "Second.Person@Example.com"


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
    text = path.read_text().replace(
        'customer_email = "fake_email"',
        'customer_email = { strategy = "fake_email", unique = true }',
    )
    text += '\n[[verify.joins]]\nleft = "users.email"\nright = "orders.customer_email"\n'
    path.write_text(text)
    return path


def emails(engine: Engine) -> dict[int, str]:
    with engine.connect() as conn:
        result = conn.execute(sa.select(users_table.c.id, users_table.c.email))
        return {row.id: row.email for row in result}


def test_case_variants_in_a_unique_column_mask_to_distinct_values(
    fixture_schema: Engine, url: str, config: Path
) -> None:
    if fixture_schema.dialect.name != "postgresql":
        pytest.skip("a case-insensitive MySQL collation cannot hold both variants")
    with fixture_schema.begin() as conn:
        conn.execute(
            sa.insert(users_table),
            [
                {
                    "id": 4,
                    "email": CASE_VARIANT,
                    "full_name": "Second Person Again",
                    "phone": None,
                    "street": "14 Fourth Street",
                    "password_hash": "argon2-real-hash-4",
                    "api_token": "token-real-4",
                    "internal_note": None,
                    "short_code": "SC4",
                    "age": 30,
                    "file_name": "four.pdf",
                    "created_at": USER_ROWS[0]["created_at"],
                }
            ],
        )

    assert main(["--config", str(config), "mask", "--url", url]) == EXIT_OK

    masked = emails(fixture_schema)
    assert len(set(masked.values())) == len(masked)
    assert CASE_VARIANT not in masked.values()
    # Both variants still share the fake base address; only the unique suffix differs.
    base = {email.rsplit("-", 1)[0] for email in (masked[2], masked[4])}
    assert len(base) == 1
