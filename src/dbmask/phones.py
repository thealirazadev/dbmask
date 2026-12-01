"""Fictional phone numbers for `fake_phone`.

A masked staging copy gets used for real: support tools dial numbers, SMS workers send
texts, QA clicks "call customer". Faker's default providers draw random digits in a real
numbering plan, so a masked number can be somebody's actual phone, and with a large table
it will be. Every number generated here instead sits in a range a regulator reserves for
fiction and testing, so it cannot reach a subscriber:

- North American Numbering Plan (`en_US`, `en_CA`, `fr_CA`): `NXX-555-0100` to
  `NXX-555-0199`, reserved for fictional use in every area code.
- Australia (`en_AU`): `(0A) 5550 xxxx` and `(0A) 7010 xxxx` for each geographic area code,
  published by the ACMA for creative works.
- United Kingdom (`en_GB`): Ofcom's drama ranges (`0113 496 0xxx` and the other big-city
  `496 0xxx` blocks, `0191 498 0xxx`, `020 7946 0xxx`, `029 2018 0xxx`, `01632 960xxx`,
  `07700 900xxx`). Faker's en_GB provider means to do this but has typos (`020 7496`,
  `0191 496`, seven-digit `028 9018` numbers) that land outside the reserved blocks.
- Any other locale: there is no range dbmask can vouch for, so the number is a NANP fictional
  number in international form (`+1 NXX-555-01xx`). Realism is traded for the guarantee.

All randomness comes from the caller's `random.Random`, which the strategy engine seeds per
value, so output stays a pure function of (secret, normalized value, locale).
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Final

NANP_COUNTRIES: Final = frozenset({"US", "CA"})
AU_COUNTRIES: Final = frozenset({"AU"})
UK_COUNTRIES: Final = frozenset({"GB", "UK"})

# (national area code, reserved block); three free digits follow the block. Northern
# Ireland is left out because published sources disagree on its drama block.
UK_DRAMA_BLOCKS: Final = (
    ("0113", "496 0"),
    ("0114", "496 0"),
    ("0115", "496 0"),
    ("0116", "496 0"),
    ("0117", "496 0"),
    ("0118", "496 0"),
    ("0121", "496 0"),
    ("0131", "496 0"),
    ("0141", "496 0"),
    ("0151", "496 0"),
    ("0161", "496 0"),
    ("0191", "498 0"),
    ("020", "7946 0"),
    ("029", "2018 0"),
    ("01632", "960"),
    ("07700", "900"),
)

_AU_AREA_CODES: Final = ("2", "3", "7", "8")
_AU_RESERVED_PREFIXES: Final = ("5550", "7010")


def country_of(locale: str) -> str:
    """`en_US` -> `US`; a bare language tag has no country and yields an empty string."""
    _, _, country = locale.replace("-", "_").partition("_")
    return country.upper()


def _area_code(rng: random.Random) -> str:
    # NXX with a middle digit of 0-8: N11 service codes and the x9x expansion block are
    # never produced. Any area code's 555-01xx block is fictional, so the choice is cosmetic.
    first = rng.randint(2, 9)
    middle = rng.randint(0, 8)
    last = rng.randint(0, 9)
    if middle == 1 and last == 1:
        last = 0
    return f"{first}{middle}{last}"


def nanp_fictional(rng: random.Random, *, international: bool = False) -> str:
    area = _area_code(rng)
    line = f"01{rng.randint(0, 99):02d}"
    if international:
        return f"+1 {area}-555-{line}"
    formats = (
        f"({area}) 555-{line}",
        f"{area}-555-{line}",
        f"{area}.555.{line}",
        f"+1-{area}-555-{line}",
    )
    return formats[rng.randrange(len(formats))]


def au_fictional(rng: random.Random) -> str:
    area = _AU_AREA_CODES[rng.randrange(len(_AU_AREA_CODES))]
    prefix = _AU_RESERVED_PREFIXES[rng.randrange(len(_AU_RESERVED_PREFIXES))]
    line = f"{rng.randint(0, 9999):04d}"
    formats = (
        f"0{area} {prefix} {line}",
        f"(0{area}) {prefix} {line}",
        f"+61 {area} {prefix} {line}",
    )
    return formats[rng.randrange(len(formats))]


def uk_fictional(rng: random.Random) -> str:
    area, block = UK_DRAMA_BLOCKS[rng.randrange(len(UK_DRAMA_BLOCKS))]
    line = f"{block}{rng.randint(0, 999):03d}"
    formats = (
        f"{area} {line}",
        f"({area}) {line}",
        f"+44 {area[1:]} {line}",
    )
    return formats[rng.randrange(len(formats))]


def generator_for(locale: str) -> Callable[[random.Random], str]:
    """The fictional-number generator for a `project.locale`."""
    country = country_of(locale)
    if country in NANP_COUNTRIES:
        return nanp_fictional
    if country in AU_COUNTRIES:
        return au_fictional
    if country in UK_COUNTRIES:
        return uk_fictional
    return lambda rng: nanp_fictional(rng, international=True)
