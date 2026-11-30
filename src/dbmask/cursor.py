"""The resume cursor: a primary key tuple as text in `dbmask_progress.last_pk`, and back.

`last_pk` is a JSON array. Values JSON can hold natively (str, int, float, bool) are stored
as themselves, which is also the only form earlier versions wrote, so their progress rows
still decode. Every other primary key type the drivers return is stored as a tagged object,
`{"$dbmask": "<kind>", "value": "<text>"}`, and decoded back to the same Python type, so
the resumed `WHERE (pk) > (last_pk)` compares like with like.

Without the tags a UUID, timestamp, date or NUMERIC primary key made `json.dumps` raise on
the very first batch, so no table keyed that way could be masked at all.

The cursor is internal bookkeeping in the masked database and never reaches output: an
unsupported type is reported by its type name only, never by its value.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Final
from uuid import UUID

from .errors import DbmaskError, ErrorCode

TAG: Final = "$dbmask"
VALUE: Final = "value"

_NATIVE: Final = (str, int, float, bool)

_DECODERS: Final[dict[str, Callable[[str], object]]] = {
    "uuid": UUID,
    "decimal": Decimal,
    "datetime": datetime.fromisoformat,
    "date": date.fromisoformat,
    "time": time.fromisoformat,
    "bytes": bytes.fromhex,
}


def _tagged(kind: str, text: str) -> dict[str, str]:
    return {TAG: kind, VALUE: text}


def _encode_value(value: object) -> object:
    if isinstance(value, _NATIVE):
        return value
    # datetime is a subclass of date, so it is tested first.
    if isinstance(value, datetime):
        return _tagged("datetime", value.isoformat())
    if isinstance(value, date):
        return _tagged("date", value.isoformat())
    if isinstance(value, time):
        return _tagged("time", value.isoformat())
    if isinstance(value, UUID):
        return _tagged("uuid", str(value))
    if isinstance(value, Decimal):
        return _tagged("decimal", str(value))
    if isinstance(value, bytes | bytearray | memoryview):
        return _tagged("bytes", bytes(value).hex())
    raise DbmaskError(
        ErrorCode.E_MASK,
        f"a primary key of Python type {type(value).__name__} cannot be recorded as a resume "
        "cursor; report the column type",
    )


def _decode_value(item: object) -> object:
    if not isinstance(item, dict):
        return item
    kind = item.get(TAG)
    text = item.get(VALUE)
    decoder = _DECODERS.get(kind) if isinstance(kind, str) else None
    if decoder is None or not isinstance(text, str):
        raise DbmaskError(
            ErrorCode.E_MASK,
            "dbmask_progress holds a resume cursor this version cannot read; "
            "restore a fresh copy and run again",
        )
    try:
        return decoder(text)
    except (ValueError, ArithmeticError):  # decimal.InvalidOperation is an ArithmeticError
        raise DbmaskError(
            ErrorCode.E_MASK,
            f"dbmask_progress holds a malformed {kind} resume cursor; "
            "restore a fresh copy and run again",
        ) from None


def encode_cursor(values: Sequence[object]) -> str:
    """The text stored in `dbmask_progress.last_pk` for one primary key tuple."""
    return json.dumps([_encode_value(value) for value in values], separators=(",", ":"))


def decode_cursor(text: str) -> list[object]:
    """The primary key tuple `encode_cursor` stored, with its Python types restored."""
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        items = None
    if not isinstance(items, list):
        raise DbmaskError(
            ErrorCode.E_MASK,
            "dbmask_progress holds a resume cursor that is not a JSON array; "
            "restore a fresh copy and run again",
        )
    return [_decode_value(item) for item in items]
