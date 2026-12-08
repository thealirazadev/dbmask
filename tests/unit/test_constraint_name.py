"""The constraint name pulled out of a driver error, and nothing else of its message."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from dbmask.dialects import constraint_name


def wrapped(original: object) -> IntegrityError:
    return IntegrityError("UPDATE ...", {}, original)  # type: ignore[arg-type]


class MysqlError(Exception):
    """PyMySQL raises with (errno, message) as its args."""


def test_postgresql_diagnostics_field_is_used() -> None:
    original = SimpleNamespace(diag=SimpleNamespace(constraint_name="ck_members_full_name"))
    assert constraint_name(wrapped(original)) == "ck_members_full_name"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "Duplicate entry 'pat@example.com' for key 'users.ix_users_email'",
            "users.ix_users_email",
        ),
        # The row's value is quoted first and can itself look like a key clause.
        (
            "Duplicate entry 'x for key 'leak'' for key 'users.ix_users_email'",
            "users.ix_users_email",
        ),
        ("Check constraint 'ck_members_full_name' is violated.", "ck_members_full_name"),
        (
            "Cannot add or update a child row: a foreign key constraint fails (`db`.`orders`, "
            "CONSTRAINT `fk_orders_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`))",
            "fk_orders_user",
        ),
        ("Column 'full_name' cannot be null", None),
    ],
)
def test_mysql_message_yields_only_the_constraint(message: str, expected: str | None) -> None:
    assert constraint_name(wrapped(MysqlError(1062, message))) == expected


def test_an_error_without_a_constraint_yields_none() -> None:
    assert constraint_name(wrapped(RuntimeError("connection lost"))) is None
    assert constraint_name(wrapped(SimpleNamespace(diag=SimpleNamespace()))) is None
