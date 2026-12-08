"""Starter-config proposals and the emitted TOML, which must round-trip through tomllib."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from dbmask.config import build_plan
from dbmask.drift import find_findings
from dbmask.emit import DEFAULT_SAFETY_PATTERN, propose, render_config, write_config
from dbmask.errors import DbmaskError, ErrorCode
from dbmask.introspect import ForeignKeyInfo, TableInfo, UniqueIndexInfo
from tests.conftest import make_column, make_schema, make_table


def users_table() -> TableInfo:
    return make_table(
        "users",
        [
            make_column(
                "users", "id", family="integer", type_name="INTEGER", length=None, nullable=False
            ),
            make_column("users", "email", nullable=False),
            make_column("users", "full_name", nullable=False),
            make_column("users", "phone", type_name="VARCHAR(32)", length=32),
            make_column("users", "date_of_birth", family="date", type_name="DATE", length=None),
            make_column("users", "postal_code", type_name="VARCHAR(20)", length=20),
            make_column("users", "internal_note", type_name="TEXT", length=None),
            make_column("users", "preferences", family="json", type_name="JSONB", length=None),
            make_column("users", "status", type_name="VARCHAR(16)", length=16, nullable=False),
        ],
        primary_key=("id",),
        unique_indexes=(UniqueIndexInfo("ix_users_email", ("email",)),),
    )


def orders_table() -> TableInfo:
    return make_table(
        "orders",
        [
            make_column(
                "orders", "id", family="integer", type_name="INTEGER", length=None, nullable=False
            ),
            make_column(
                "orders",
                "user_id",
                family="integer",
                type_name="INTEGER",
                length=None,
                nullable=False,
            ),
            make_column("orders", "customer_email", nullable=False),
        ],
        primary_key=("id",),
        foreign_keys=(ForeignKeyInfo("fk_orders_user", "orders", ("user_id",), "users", ("id",)),),
    )


def rendered_plan(text: str) -> object:
    return build_plan(tomllib.loads(text), Path("dbmask.toml"))


def test_generated_config_parses_and_passes_check() -> None:
    schema = make_schema(users_table(), orders_table())
    plan = rendered_plan(render_config(schema))
    assert find_findings(plan, schema) == []  # type: ignore[arg-type]


def test_every_column_is_covered_so_silence_is_impossible() -> None:
    schema = make_schema(users_table(), orders_table())
    plan = rendered_plan(render_config(schema))
    for table in schema.tables.values():
        assert set(plan.tables[table.name]) == set(table.columns)  # type: ignore[attr-defined]


def test_pii_columns_carry_the_pattern_comment() -> None:
    text = render_config(make_schema(users_table()))
    assert '# pii: name matches pattern "email"' in text
    assert '# pii: name matches pattern "phone"' in text


def test_unique_index_makes_the_proposal_unique() -> None:
    proposal = propose(users_table().columns["email"], users_table())
    assert proposal.rule.strategy == "fake_email"
    assert proposal.rule.unique is True


def test_key_columns_stay_keep_even_when_pii_named() -> None:
    orders = orders_table()
    # A foreign key that happens to carry a PII-flagged name still has to stay keep:
    # masking a key would break the joins the whole tool exists to preserve.
    orders.columns["user_id"] = make_column(
        "orders", "user_id", family="text", nullable=False, pii="email"
    )
    proposal = propose(orders.columns["user_id"], orders)
    assert proposal.rule.strategy == "keep"
    assert any("key column" in comment for comment in proposal.comments)


def test_a_column_another_tables_foreign_key_refers_to_is_kept() -> None:
    invoices = make_table(
        "invoices",
        [
            make_column("invoices", "id", family="integer", length=None, nullable=False),
            make_column("invoices", "account_email", nullable=False),
        ],
        primary_key=("id",),
        foreign_keys=(
            ForeignKeyInfo(
                "fk_invoices_email", "invoices", ("account_email",), "users", ("email",)
            ),
        ),
    )
    schema = make_schema(users_table(), invoices)
    text = render_config(schema)
    plan = rendered_plan(text)
    assert plan.tables["users"]["email"].strategy == "keep"  # type: ignore[attr-defined]
    assert find_findings(plan, schema) == []  # type: ignore[arg-type]
    assert "key column: v1 requires keep" in text


def test_nullable_non_text_pii_column_is_nulled() -> None:
    users = users_table()
    assert propose(users.columns["date_of_birth"], users).rule.strategy == "null"


def test_not_null_non_text_pii_column_is_kept_with_a_todo() -> None:
    users = users_table()
    users.columns["date_of_birth"] = make_column(
        "users", "date_of_birth", family="date", type_name="DATE", length=None, nullable=False
    )
    proposal = propose(users.columns["date_of_birth"], users)
    assert proposal.rule.strategy == "keep"
    assert any("TODO review" in comment for comment in proposal.comments)


def test_a_column_too_short_for_the_proposal_falls_back_to_redact() -> None:
    users = users_table()
    proposal = propose(users.columns["postal_code"], users)
    assert proposal.rule.strategy == "redact"
    assert proposal.rule.value == "MASKED"
    assert any("does not fit VARCHAR(20)" in comment for comment in proposal.comments)


def test_non_pii_columns_are_kept_without_comments() -> None:
    users = users_table()
    proposal = propose(users.columns["status"], users)
    assert proposal.rule.strategy == "keep"
    assert proposal.comments == ()


def test_free_text_column_is_redacted_rather_than_kept() -> None:
    # A support note is where staff paste a caller's name and phone number; init used to
    # propose a silent keep, and the full mask left the seeded note in staging.
    users = users_table()
    proposal = propose(users.columns["internal_note"], users)
    assert proposal.rule.strategy == "redact"
    assert proposal.rule.value == "MASKED"
    assert any("free-text column" in comment for comment in proposal.comments)


def test_nullable_json_column_is_nulled() -> None:
    users = users_table()
    proposal = propose(users.columns["preferences"], users)
    assert proposal.rule.strategy == "null"
    assert any("JSON column" in comment for comment in proposal.comments)


def test_not_null_json_column_is_kept_with_a_todo() -> None:
    users = users_table()
    users.columns["preferences"] = make_column(
        "users", "preferences", family="json", type_name="JSONB", length=None, nullable=False
    )
    proposal = propose(users.columns["preferences"], users)
    assert proposal.rule.strategy == "keep"
    assert any("TODO review: JSONB is NOT NULL" in comment for comment in proposal.comments)


def test_generated_config_masks_free_text_and_json() -> None:
    text = render_config(make_schema(users_table()))
    assert 'internal_note = { strategy = "redact", value = "MASKED" }' in text
    assert 'preferences   = "null"' in text


def test_safety_pattern_never_matches_the_introspected_production_database() -> None:
    default = render_config(make_schema(users_table(), database="app_staging"))
    assert f'database_name_pattern = "{DEFAULT_SAFETY_PATTERN}"' in default
    assert "mask will refuse it" not in default

    from_prod = render_config(make_schema(users_table(), database="app_prod"))
    plan = rendered_plan(from_prod)
    assert plan.database_name_pattern == DEFAULT_SAFETY_PATTERN  # type: ignore[attr-defined]
    assert '# "app_prod" does not match, so mask will refuse it.' in from_prod


def test_column_names_that_are_not_bare_keys_are_quoted() -> None:
    table = make_table("t", [make_column("t", "odd name", nullable=False)], primary_key=())
    plan = rendered_plan(render_config(make_schema(table)))
    assert "odd name" in plan.tables["t"]  # type: ignore[attr-defined]


def test_write_config_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    path = tmp_path / "dbmask.toml"
    write_config(path, "x", force=False)
    with pytest.raises(DbmaskError) as caught:
        write_config(path, "y", force=False)
    assert caught.value.code is ErrorCode.E_CONFIG
    assert path.read_text(encoding="utf-8") == "x"
    write_config(path, "y", force=True)
    assert path.read_text(encoding="utf-8") == "y"


def test_a_failed_overwrite_leaves_the_reviewed_config_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disk that fills up halfway through --force must not shred the reviewed config."""
    path = tmp_path / "dbmask.toml"
    reviewed = '[tables.users.columns]\nemail = "fake_email"\n'
    path.write_text(reviewed, encoding="utf-8")
    real_write_text = Path.write_text

    def half_a_write(self: Path, data: str, **kwargs: object) -> int:
        real_write_text(self, data[: len(data) // 2], encoding="utf-8")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", half_a_write)
    with pytest.raises(DbmaskError) as caught:
        write_config(path, "# regenerated\n" * 40, force=True)

    monkeypatch.undo()
    assert caught.value.code is ErrorCode.E_CONFIG
    assert path.read_text(encoding="utf-8") == reviewed
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dbmask.toml"]


def test_a_generated_pii_column_is_kept_with_a_note() -> None:
    users = users_table()
    users.columns["full_name"] = make_column("users", "full_name", generated=True)
    proposal = propose(users.columns["full_name"], users)
    assert proposal.rule.strategy == "keep"
    assert any("generated column" in comment for comment in proposal.comments)
