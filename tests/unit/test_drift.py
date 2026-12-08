"""Drift both ways, compatibility findings, ordering, and the safety-pattern refusal."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence

import pytest

from dbmask.dialects import MaterializedView
from dbmask.drift import (
    MODE_ALL,
    MODE_MASK,
    MODE_PUMP,
    SEVERITY_COMPAT,
    SEVERITY_DRIFT,
    SEVERITY_PII,
    Finding,
    check_database_name,
    find_findings,
    format_findings,
    pii_count,
    unrefreshable_view_findings,
)
from dbmask.errors import EXIT_SAFETY, DbmaskError, ErrorCode
from dbmask.introspect import ForeignKeyInfo, TableInfo, UniqueIndexInfo
from tests.conftest import make_column, make_plan, make_schema, make_table

UNIQUE_EMAIL = UniqueIndexInfo("ix_users_email", ("email",))


def users_table(primary_key: tuple[str, ...] = ("id",)) -> TableInfo:
    return make_table(
        "users",
        [
            make_column(
                "users", "id", family="integer", type_name="INTEGER", length=None, nullable=False
            ),
            make_column("users", "email", nullable=False),
            make_column("users", "full_name", nullable=False),
        ],
        primary_key=primary_key,
        unique_indexes=(UNIQUE_EMAIL,),
    )


CLEAN_CONFIG = {
    "users": {
        "id": "keep",
        "email": {"strategy": "fake_email", "unique": True},
        "full_name": "fake_name",
    }
}


def subjects(findings: Sequence[Finding], severity: str) -> list[str]:
    return [finding.subject for finding in findings if finding.severity == severity]


def only(findings: Sequence[Finding]) -> Finding:
    assert len(findings) == 1, [f.format() for f in findings]
    return findings[0]


def test_matching_config_and_schema_produce_no_findings() -> None:
    assert find_findings(make_plan(CLEAN_CONFIG), make_schema(users_table())) == []


def test_unconfigured_pii_column_is_a_pii_finding_naming_the_pattern() -> None:
    without_email = {k: v for k, v in CLEAN_CONFIG["users"].items() if k != "email"}
    config = {"users": without_email}
    finding = only(find_findings(make_plan(config), make_schema(users_table())))
    assert finding.severity == SEVERITY_PII
    assert finding.subject == "users.email"
    assert 'name matches pattern "email"' in finding.message


def test_unconfigured_non_pii_column_is_plain_drift() -> None:
    table = users_table()
    table.columns["gift_wrap"] = make_column("users", "gift_wrap")
    finding = only(find_findings(make_plan(CLEAN_CONFIG), make_schema(table)))
    assert finding.severity == SEVERITY_DRIFT
    assert finding.subject == "users.gift_wrap"
    assert "add a strategy or explicit keep" in finding.message


def test_unconfigured_free_text_column_is_a_pii_finding() -> None:
    # A notes column added by a migration holds whatever support staff typed; it must not
    # read as ordinary drift that a reviewer waves through with keep.
    table = users_table()
    table.columns["gift_note"] = make_column("users", "gift_note", type_name="TEXT", length=None)
    finding = only(find_findings(make_plan(CLEAN_CONFIG), make_schema(table)))
    assert finding.severity == SEVERITY_PII
    assert finding.subject == "users.gift_note"
    assert "free-text column" in finding.message


def test_unconfigured_json_column_is_a_pii_finding_whatever_its_name() -> None:
    table = users_table()
    table.columns["preferences"] = make_column(
        "users", "preferences", family="json", type_name="JSONB", length=None
    )
    finding = only(find_findings(make_plan(CLEAN_CONFIG), make_schema(table)))
    assert finding.severity == SEVERITY_PII
    assert finding.subject == "users.preferences"
    assert "JSON column" in finding.message


def test_configured_column_missing_from_schema_is_stale_config() -> None:
    config = {"users": {**CLEAN_CONFIG["users"], "legacy_id": "keep"}}
    finding = only(find_findings(make_plan(config), make_schema(users_table())))
    assert finding.severity == SEVERITY_DRIFT
    assert finding.subject == "users.legacy_id"
    assert "configured but not in schema" in finding.message


def test_configured_table_missing_from_schema_is_stale_config() -> None:
    config = {**CLEAN_CONFIG, "legacy": {"id": "keep"}}
    finding = only(find_findings(make_plan(config), make_schema(users_table())))
    assert finding.subject == "legacy"


def test_unconfigured_table_reports_the_table_and_still_names_its_pii_columns() -> None:
    schema = make_schema(users_table())
    findings = find_findings(make_plan({"other": {"id": "keep"}}), schema)
    assert subjects(findings, SEVERITY_PII) == ["users.email", "users.full_name"]
    assert "users" in subjects(findings, SEVERITY_DRIFT)


def test_null_on_a_not_null_column_is_a_compatibility_finding() -> None:
    config = {"users": {**CLEAN_CONFIG["users"], "full_name": "null"}}
    finding = only(find_findings(make_plan(config), make_schema(users_table())))
    assert finding.severity == SEVERITY_COMPAT
    assert "NOT NULL" in finding.message


def test_null_on_a_nullable_column_is_accepted() -> None:
    table = users_table()
    table.columns["full_name"] = make_column("users", "full_name", nullable=True)
    config = {"users": {**CLEAN_CONFIG["users"], "full_name": "null"}}
    assert find_findings(make_plan(config), make_schema(table)) == []


def test_text_strategy_on_a_non_text_column_is_a_compatibility_finding() -> None:
    table = users_table()
    table.columns["age"] = make_column(
        "users", "age", family="integer", type_name="INTEGER", length=None, nullable=False
    )
    config = {"users": {**CLEAN_CONFIG["users"], "age": {"strategy": "redact", "value": "X"}}}
    finding = only(find_findings(make_plan(config), make_schema(table)))
    assert finding.subject == "users.age"
    assert "generates text but the column type is INTEGER" in finding.message


def test_generated_value_longer_than_the_column_is_a_compatibility_finding() -> None:
    table = users_table()
    table.columns["short_code"] = make_column(
        "users", "short_code", type_name="VARCHAR(20)", length=20, nullable=False
    )
    config = {"users": {**CLEAN_CONFIG["users"], "short_code": "fake_address"}}
    finding = only(find_findings(make_plan(config), make_schema(table)))
    assert finding.subject == "users.short_code"
    assert "may generate up to 128 characters but the column holds 20" in finding.message


def test_masked_unique_column_without_unique_true_is_named_with_its_index() -> None:
    config = {"users": {**CLEAN_CONFIG["users"], "email": "fake_email"}}
    finding = only(find_findings(make_plan(config), make_schema(users_table())))
    assert finding.subject == "users.email"
    assert "unique index ix_users_email" in finding.message


def test_masked_column_under_an_expression_unique_index_still_needs_unique_true() -> None:
    table = make_table(
        "users",
        list(users_table().columns.values()),
        primary_key=("id",),
        unique_indexes=(UniqueIndexInfo("ix_users_lower_email", (), ("lower(email::text)",)),),
    )
    config = {"users": {**CLEAN_CONFIG["users"], "email": "fake_email"}}
    finding = only(find_findings(make_plan(config), make_schema(table)))
    assert finding.subject == "users.email"
    assert "unique index ix_users_lower_email" in finding.message


def test_masking_a_primary_key_column_is_refused() -> None:
    config = {"users": {**CLEAN_CONFIG["users"], "id": "fake_name"}}
    finding = only(find_findings(make_plan(config), make_schema(users_table())))
    assert finding.subject == "users.id"
    assert 'primary key column must use "keep"' in finding.message


def test_masking_a_foreign_key_column_is_refused() -> None:
    table = make_table(
        "orders",
        [
            make_column("orders", "id", family="integer", length=None, nullable=False),
            make_column("orders", "user_id", family="integer", length=None, nullable=False),
        ],
        primary_key=("id",),
        foreign_keys=(ForeignKeyInfo("fk_orders_user", "orders", ("user_id",), "users", ("id",)),),
    )
    config = {"orders": {"id": "keep", "user_id": "hash"}}
    finding = only(find_findings(make_plan(config), make_schema(table)))
    assert finding.subject == "orders.user_id"
    assert 'foreign key column must use "keep"' in finding.message


def test_masking_a_unique_column_a_foreign_key_refers_to_is_refused() -> None:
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
    config = {**CLEAN_CONFIG, "invoices": {"id": "keep", "account_email": "keep"}}
    finding = only(find_findings(make_plan(config), make_schema(users_table(), invoices)))
    assert finding.severity == SEVERITY_COMPAT
    assert finding.subject == "users.email"
    assert "referenced by foreign key fk_invoices_email" in finding.message
    assert 'must use "keep"' in finding.message

    kept = {**config, "users": {**CLEAN_CONFIG["users"], "email": "keep"}}
    assert find_findings(make_plan(kept), make_schema(users_table(), invoices)) == []


def test_masked_table_without_a_primary_key_is_a_mask_mode_finding() -> None:
    schema = make_schema(users_table(primary_key=()))
    finding = only(find_findings(make_plan(CLEAN_CONFIG), schema, MODE_MASK))
    assert finding.subject == "users"
    assert "no primary key" in finding.message
    assert find_findings(make_plan(CLEAN_CONFIG), schema, MODE_PUMP) == []


def test_foreign_key_cycle_is_a_pump_mode_finding() -> None:
    parent = make_table(
        "parent",
        [make_column("parent", "id", family="integer", length=None, nullable=False)],
        primary_key=("id",),
        foreign_keys=(ForeignKeyInfo("fk_parent_child", "parent", ("id",), "child", ("id",)),),
    )
    child = make_table(
        "child",
        [make_column("child", "id", family="integer", length=None, nullable=False)],
        primary_key=("id",),
        foreign_keys=(ForeignKeyInfo("fk_child_parent", "child", ("id",), "parent", ("id",)),),
    )
    config = {"parent": {"id": "keep"}, "child": {"id": "keep"}}
    schema = make_schema(parent, child)
    finding = only(find_findings(make_plan(config), schema, MODE_PUMP))
    assert "foreign key cycle" in finding.message
    assert find_findings(make_plan(config), schema, MODE_MASK) == []


def test_template_may_only_read_primary_key_or_keep_columns() -> None:
    table = users_table()
    table.columns["username"] = make_column("users", "username", nullable=False)
    masked = {
        "users": {
            **CLEAN_CONFIG["users"],
            "username": {"strategy": "template", "template": "u_{full_name}"},
        }
    }
    finding = only(find_findings(make_plan(masked), make_schema(table)))
    assert finding.subject == "users.username"
    assert "not a primary key or keep column" in finding.message

    allowed = {
        "users": {
            **CLEAN_CONFIG["users"],
            "username": {"strategy": "template", "template": "u_{id}", "unique": True},
        }
    }
    assert find_findings(make_plan(allowed), make_schema(table)) == []


def username_table(
    *,
    primary_key: tuple[str, ...] = ("id",),
    extra: tuple[str, ...] = (),
    extra_unique: tuple[UniqueIndexInfo, ...] = (),
    nullable_extra: bool = False,
) -> TableInfo:
    """users plus a NOT NULL username under its own unique index, for template rules."""
    table = make_table(
        "users",
        [
            *users_table().columns.values(),
            make_column("users", "username", nullable=False),
            *(
                make_column(
                    "users",
                    name,
                    family="integer",
                    type_name="INTEGER",
                    length=None,
                    nullable=nullable_extra,
                )
                for name in extra
            ),
        ],
        primary_key=primary_key,
        unique_indexes=(
            UNIQUE_EMAIL,
            UniqueIndexInfo("ix_users_username", ("username",)),
            *extra_unique,
        ),
    )
    return table


def username_config(template: str, **extra: str) -> dict[str, dict[str, object]]:
    return {
        "users": {
            **CLEAN_CONFIG["users"],
            **extra,
            "username": {"strategy": "template", "template": template, "unique": True},
        }
    }


def test_unique_template_that_can_repeat_is_reported_before_the_run() -> None:
    # Templates get no unique suffix. "{region}" passed check and then collided at the
    # username index on the second row with the same region, partway through the run.
    table = username_table(extra=("region",))
    plan = make_plan(username_config("u_{region}", region="keep"))
    finding = only(find_findings(plan, make_schema(table)))
    assert finding.severity == SEVERITY_COMPAT
    assert finding.subject == "users.username"
    assert "not unique by construction" in finding.message
    assert "(id)" in finding.message


def test_unique_template_over_the_primary_key_passes() -> None:
    table = username_table(extra=("region",))
    plan = make_plan(username_config("u_{region}_{id}", region="keep"))
    assert find_findings(plan, make_schema(table)) == []


def test_unique_template_must_cover_a_composite_primary_key_with_separators() -> None:
    table = username_table(primary_key=("id", "tenant_id"), extra=("tenant_id",))
    partial = make_plan(username_config("u_{id}", tenant_id="keep"))
    assert "not unique by construction" in only(find_findings(partial, make_schema(table))).message

    # (1, 12) and (11, 2) both render "u_112" without a separator.
    adjacent = make_plan(username_config("u_{id}{tenant_id}", tenant_id="keep"))
    assert "not unique by construction" in only(find_findings(adjacent, make_schema(table))).message

    separated = make_plan(username_config("u_{id}-{tenant_id}", tenant_id="keep"))
    assert find_findings(separated, make_schema(table)) == []


def test_unique_template_over_a_unique_not_null_keep_column_passes() -> None:
    by_badge = UniqueIndexInfo("ix_users_badge", ("badge_no",))
    table = username_table(extra=("badge_no",), extra_unique=(by_badge,))
    plan = make_plan(username_config("u_{badge_no}", badge_no="keep"))
    assert find_findings(plan, make_schema(table)) == []


def test_unique_template_over_a_nullable_unique_column_is_reported() -> None:
    # A unique index admits many NULLs, and every NULL renders as "".
    by_badge = UniqueIndexInfo("ix_users_badge", ("badge_no",))
    table = username_table(extra=("badge_no",), extra_unique=(by_badge,), nullable_extra=True)
    plan = make_plan(username_config("u_{badge_no}", badge_no="keep"))
    assert "not unique by construction" in only(find_findings(plan, make_schema(table))).message


def test_template_without_a_unique_index_may_repeat() -> None:
    table = username_table(extra=("region",))
    table = make_table(
        "users",
        list(table.columns.values()),
        primary_key=("id",),
        unique_indexes=(UNIQUE_EMAIL,),
    )
    config = username_config("u_{region}", region="keep")
    config["users"]["username"] = {"strategy": "template", "template": "u_{region}"}
    assert find_findings(make_plan(config), make_schema(table)) == []


def orders_table() -> TableInfo:
    return make_table(
        "orders",
        [
            make_column(
                "orders", "id", family="integer", type_name="INTEGER", length=None, nullable=False
            ),
            make_column("orders", "customer_email", nullable=False),
        ],
        primary_key=("id",),
    )


JOIN_PAIR = [{"left": "users.email", "right": "orders.customer_email"}]


def join_config(customer_email: object) -> dict[str, dict[str, object]]:
    return {
        "users": CLEAN_CONFIG["users"],
        "orders": {"id": "keep", "customer_email": customer_email},
    }


def test_verify_join_sides_that_mask_identically_are_accepted() -> None:
    config = join_config({"strategy": "fake_email", "unique": True})
    plan = make_plan(config, joins=JOIN_PAIR)
    assert find_findings(plan, make_schema(users_table(), orders_table())) == []


def test_verify_join_is_refused_when_only_one_side_is_unique() -> None:
    # The unique suffix is appended to one side only, so the two columns no longer hold
    # the same fake address and the join the pair exists to protect is already gone.
    config = join_config("fake_email")
    plan = make_plan(config, joins=JOIN_PAIR)
    finding = only(find_findings(plan, make_schema(users_table(), orders_table())))
    assert finding.severity == SEVERITY_COMPAT
    assert finding.subject == "users.email~orders.customer_email"
    assert 'strategy "fake_email" with different options' in finding.message


def test_verify_join_is_refused_when_the_sides_use_different_strategies() -> None:
    config = join_config("keep")
    plan = make_plan(config, joins=JOIN_PAIR)
    finding = only(find_findings(plan, make_schema(users_table(), orders_table())))
    assert finding.severity == SEVERITY_COMPAT
    assert 'strategies "fake_email" and "keep"' in finding.message


def test_verify_join_referencing_a_column_outside_the_schema_is_drift() -> None:
    plan = make_plan(
        join_config({"strategy": "fake_email", "unique": True}),
        joins=[{"left": "users.email", "right": "orders.buyer_email"}],
    )
    finding = only(find_findings(plan, make_schema(users_table(), orders_table())))
    assert finding.severity == SEVERITY_DRIFT
    assert "orders.buyer_email" in finding.message
    assert "not in the schema" in finding.message


def test_findings_are_ordered_pii_then_drift_then_compat() -> None:
    table = users_table()
    table.columns["ssn"] = make_column("users", "ssn", nullable=False)
    table.columns["gift_wrap"] = make_column("users", "gift_wrap")
    config = {"users": {**CLEAN_CONFIG["users"], "email": "fake_email"}}
    findings = find_findings(make_plan(config), make_schema(table), MODE_ALL)
    assert [finding.severity for finding in findings] == [
        SEVERITY_PII,
        SEVERITY_DRIFT,
        SEVERITY_COMPAT,
    ]
    assert pii_count(findings) == 1


def test_format_findings_is_greppable_and_aligned() -> None:
    lines = format_findings(
        [Finding(SEVERITY_PII, "users.ssn", "explain"), Finding(SEVERITY_DRIFT, "a.b", "explain")]
    )
    assert lines[0].startswith("finding[pii-drift]")
    assert lines[1].startswith("finding[drift]")
    assert all(line.endswith("explain") for line in lines)
    assert len({line.index("explain") for line in lines}) == 1


def test_check_database_name_accepts_a_matching_name() -> None:
    check_database_name(make_plan(CLEAN_CONFIG), "app_staging")


def test_check_database_name_refuses_a_mismatch_with_exit_four() -> None:
    with pytest.raises(DbmaskError) as caught:
        check_database_name(make_plan(CLEAN_CONFIG), "app_prod")
    assert caught.value.code is ErrorCode.E_SAFETY
    assert caught.value.exit_code == EXIT_SAFETY
    assert 'database "app_prod" does not match' in caught.value.message


def test_check_database_name_requires_the_pattern_to_be_configured() -> None:
    with pytest.raises(DbmaskError) as caught:
        check_database_name(make_plan(CLEAN_CONFIG, pattern=None), "app_staging")
    assert caught.value.code is ErrorCode.E_CONFIG


def test_a_masked_generated_column_is_a_compat_finding() -> None:
    table = users_table()
    table.columns["full_name"] = make_column("users", "full_name", nullable=False, generated=True)
    finding = only(find_findings(make_plan(CLEAN_CONFIG), make_schema(table)))
    assert finding.severity == SEVERITY_COMPAT
    assert finding.subject == "users.full_name"
    assert "generated" in finding.message and '"keep"' in finding.message


def test_a_kept_generated_column_is_fine() -> None:
    table = users_table()
    table.columns["full_name"] = make_column("users", "full_name", nullable=False, generated=True)
    config = {"users": {**CLEAN_CONFIG["users"], "full_name": "keep"}}
    assert find_findings(make_plan(config), make_schema(table)) == []


def test_populated_materialized_view_this_user_cannot_refresh_blocks_mask() -> None:
    views = (
        MaterializedView("contacts_mv", populated=True, refreshable=False),
        MaterializedView("empty_mv", populated=False, refreshable=False),
        MaterializedView("owned_mv", populated=True, refreshable=True),
    )
    schema = dataclasses.replace(make_schema(users_table()), materialized_views=views)
    plan = make_plan(CLEAN_CONFIG)
    for mode in (MODE_MASK, MODE_ALL):
        finding = only(find_findings(plan, schema, mode))
        assert (finding.severity, finding.subject) == (SEVERITY_COMPAT, "contacts_mv")
        assert "cannot refresh" in finding.message
    # pump does not copy materialized views; the target's own are checked by the CLI.
    assert find_findings(plan, schema, MODE_PUMP) == []
    assert [f.subject for f in unrefreshable_view_findings(schema)] == ["contacts_mv"]
