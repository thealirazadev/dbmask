"""The resume cursor round-trips every primary key type the drivers hand back."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from dbmask.cursor import decode_cursor, encode_cursor
from dbmask.errors import DbmaskError, ErrorCode

ROUND_TRIPS = [
    [1],
    [2**62, "line-7"],
    ["text key"],
    [1.5],
    [True],
    [UUID("8c1f6f0a-4d2e-4b5c-9a7e-0f3c2b1a9d88")],
    [Decimal("12345678901234567890.0001")],
    [Decimal("1E+2")],
    [datetime(2026, 1, 2, 3, 4, 5, 678901)],
    [datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)],
    [datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=5, minutes=30)))],
    [date(2026, 2, 28), 3],
    [time(23, 59, 59, 1)],
    [b"\x00\xffkey"],
]


@pytest.mark.parametrize("values", ROUND_TRIPS, ids=lambda v: type(v[0]).__name__)
def test_every_supported_key_type_round_trips_with_its_type(values: list[object]) -> None:
    decoded = decode_cursor(encode_cursor(values))

    assert decoded == values
    assert [type(value) for value in decoded] == [type(value) for value in values]


def test_bytearray_and_memoryview_keys_decode_as_bytes() -> None:
    assert decode_cursor(encode_cursor([bytearray(b"ab"), memoryview(b"cd")])) == [b"ab", b"cd"]


def test_cursors_written_by_earlier_versions_still_decode() -> None:
    # Before the typed encoding, last_pk was a bare `json.dumps` of int and str keys.
    assert decode_cursor(json.dumps([7, "a"])) == [7, "a"]


def test_native_values_are_stored_untagged() -> None:
    assert json.loads(encode_cursor([7, "a"])) == [7, "a"]


def test_an_unsupported_key_type_is_named_by_type_never_by_value() -> None:
    class Opaque:
        def __repr__(self) -> str:
            return "sentinel-real-value-x7"

    with pytest.raises(DbmaskError) as excinfo:
        encode_cursor([Opaque()])

    assert excinfo.value.code is ErrorCode.E_MASK
    assert "Opaque" in excinfo.value.message
    assert "sentinel" not in excinfo.value.message


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"a": 1}',
        '[{"$dbmask": "spaceship", "value": "x"}]',
        '[{"$dbmask": "uuid"}]',
        '[{"$dbmask": "uuid", "value": "not-a-uuid"}]',
        '[{"$dbmask": "datetime", "value": "yesterday"}]',
    ],
)
def test_an_unreadable_cursor_fails_with_e_mask(text: str) -> None:
    with pytest.raises(DbmaskError) as excinfo:
        decode_cursor(text)

    assert excinfo.value.code is ErrorCode.E_MASK
    assert "restore a fresh copy" in excinfo.value.message


def test_a_malformed_decimal_cursor_fails_with_e_mask() -> None:
    with pytest.raises(DbmaskError) as excinfo:
        decode_cursor('[{"$dbmask": "decimal", "value": "twelve"}]')

    assert excinfo.value.code is ErrorCode.E_MASK
