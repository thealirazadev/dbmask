"""`fake_phone` must never produce a number that can reach a real subscriber."""

from __future__ import annotations

import random
import re

import pytest

from dbmask.config import ColumnRule
from dbmask.phones import (
    au_fictional,
    country_of,
    generator_for,
    nanp_fictional,
    uk_fictional,
)
from dbmask.strategies import MAX_OUTPUT_LENGTH, StrategyEngine

SECRET = "unit-test-secret-of-at-least-32-chars"
SAMPLE = 400

NANP_FICTIONAL = re.compile(r"^(\+1[ -])?\(?[2-9][0-8]\d\)?[-. ]555[-.]01\d\d$")
AU_FICTIONAL = re.compile(r"^(\+61 [2378]|\(0[2378]\)|0[2378]) (5550|7010) \d{4}$")
UK_DRAMA = re.compile(
    r"^(\+44 |\(0|0)"
    r"(11[3-8]\)? 496 0|1[2-6]1\)? 496 0|191\)? 498 0|20\)? 7946 0|29\)? 2018 0"
    r"|1632\)? 960|7700\)? 900)\d{3}$"
)


def phone_rule(unique: bool = False) -> ColumnRule:
    return ColumnRule(table="users", column="phone", strategy="fake_phone", unique=unique)


def masked_phones(locale: str, count: int = SAMPLE) -> list[str]:
    engine = StrategyEngine(SECRET, locale=locale)
    out = [engine.mask(phone_rule(), f"+1 202 555 {index:04d}") for index in range(count)]
    assert all(isinstance(value, str) for value in out)
    return [str(value) for value in out]


@pytest.mark.parametrize("locale", ["en_US", "en_CA", "fr_CA"])
def test_nanp_locales_only_produce_555_01xx_numbers(locale: str) -> None:
    for number in masked_phones(locale):
        assert NANP_FICTIONAL.match(number), number


def test_australian_numbers_use_the_acma_reserved_ranges() -> None:
    for number in masked_phones("en_AU"):
        assert AU_FICTIONAL.match(number), number


def test_uk_numbers_stay_in_ofcom_drama_ranges() -> None:
    for number in masked_phones("en_GB"):
        assert UK_DRAMA.match(number), number


@pytest.mark.parametrize("locale", ["de_DE", "fr_FR", "ja_JP", "pt_BR"])
def test_locales_without_a_known_range_fall_back_to_international_nanp(locale: str) -> None:
    for number in masked_phones(locale, count=100):
        assert number.startswith("+1 ") and NANP_FICTIONAL.match(number), number


@pytest.mark.parametrize("locale", ["en_US", "en_AU", "en_GB", "de_DE"])
def test_phones_are_deterministic_and_within_the_declared_length(locale: str) -> None:
    assert masked_phones(locale, 50) == masked_phones(locale, 50)
    ceiling = MAX_OUTPUT_LENGTH["fake_phone"]
    assert ceiling is not None
    assert max(len(number) for number in masked_phones(locale)) <= ceiling


def test_phones_vary_across_inputs() -> None:
    assert len(set(masked_phones("en_US"))) > SAMPLE // 2


def test_unique_phones_stay_distinct() -> None:
    engine = StrategyEngine(SECRET, locale="en_US")
    out = {engine.mask(phone_rule(unique=True), f"+1 202 555 {i:04d}") for i in range(SAMPLE)}
    assert len(out) == SAMPLE


def test_generators_never_leave_their_range_for_any_seed() -> None:
    for seed in range(2000):
        assert NANP_FICTIONAL.match(nanp_fictional(random.Random(seed)))
        assert NANP_FICTIONAL.match(nanp_fictional(random.Random(seed), international=True))
        assert AU_FICTIONAL.match(au_fictional(random.Random(seed)))
        assert UK_DRAMA.match(uk_fictional(random.Random(seed)))


def test_country_of_handles_bare_and_dashed_locales() -> None:
    assert country_of("en_US") == "US"
    assert country_of("en-ca") == "CA"
    assert country_of("de") == ""
    assert generator_for("en-US") is nanp_fictional
