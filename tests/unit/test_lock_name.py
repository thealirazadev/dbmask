"""The MySQL single-runner lock name: unique per database and within GET_LOCK's 64 chars."""

from dbmask.dialects import lock_name


def test_a_short_database_name_is_used_as_it_is() -> None:
    assert lock_name("app_staging") == "dbmask:app_staging"


def test_long_names_with_a_shared_prefix_get_different_locks() -> None:
    # Cut at 64 characters, both names gave the same lock, so masking one database refused
    # to start while the other was being masked.
    shared = "customer_analytics_warehouse_replica_for_quality_assurance"
    eu, us = lock_name(shared + "_eu_staging"), lock_name(shared + "_us_staging")
    assert eu != us
    assert len(eu) <= 64 and len(us) <= 64
    assert lock_name(shared + "_eu_staging") == eu
