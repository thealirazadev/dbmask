"""Pure parts of the pump runner: load order and target-schema drift."""

from __future__ import annotations

import pytest

from dbmask.errors import DbmaskError, ErrorCode
from dbmask.introspect import ForeignKeyInfo
from dbmask.runner_pump import load_order, target_drift
from tests.conftest import make_column, make_schema, make_table


def fk(table: str, referred: str) -> ForeignKeyInfo:
    return ForeignKeyInfo(f"fk_{table}_{referred}", table, ("ref",), referred, ("id",))


def table(name: str, *parents: str, columns: tuple[str, ...] = ("id",)):
    return make_table(
        name,
        [make_column(name, column) for column in columns],
        primary_key=("id",),
        foreign_keys=tuple(fk(name, parent) for parent in parents),
    )


def test_parents_load_before_children_and_ties_are_alphabetical() -> None:
    schema = make_schema(
        table("order_items", "orders"),
        table("orders", "users"),
        table("addresses", "users"),
        table("users"),
        table("audit_log"),
    )

    assert load_order(schema) == ["audit_log", "users", "addresses", "orders", "order_items"]


def test_self_reference_and_keys_outside_the_schema_do_not_block_a_table() -> None:
    schema = make_schema(table("employees", "employees", "departments_elsewhere"))

    assert load_order(schema) == ["employees"]


def test_a_cycle_is_refused_by_name() -> None:
    schema = make_schema(table("a", "b"), table("b", "a"), table("c"))

    with pytest.raises(DbmaskError) as caught:
        load_order(schema)

    assert caught.value.code == ErrorCode.E_DRIFT
    assert "between a, b;" in caught.value.message


def test_target_drift_names_missing_and_extra_tables_and_columns() -> None:
    source = make_schema(table("users", columns=("id", "email")), table("orders", columns=("id",)))
    target = make_schema(table("users", columns=("id", "nickname")), table("logs", columns=("id",)))

    assert target_drift(source, target) == [
        "table orders is missing in the target",
        "table logs exists only in the target",
        "column users.email is missing in the target",
        "column users.nickname exists only in the target",
    ]


def test_identical_schemas_have_no_target_drift() -> None:
    schema = make_schema(table("users", columns=("id", "email")))

    assert target_drift(schema, schema) == []
