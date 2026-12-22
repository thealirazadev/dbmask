"""Structured logfmt logging to stderr.

One line per event: the dotted event name, then key=value fields. Fields are
identifiers, counts and durations only. No cell value, masked or real, and no secret
ever reaches this module, because stderr often ends up in CI logs. Database URLs are only
ever logged through scrub_url, which replaces the password with ***.
"""

from __future__ import annotations

import sys
from urllib.parse import unquote, urlsplit, urlunsplit

_NEEDS_QUOTING = set(' "=')
# Escapes for the characters that would break the one-line-per-event rule or act on a
# terminal. A table or column name can hold any of them, and a raw newline would end the
# line early and let the rest of the name pass for an event of its own.
_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}

_PASSWORD_MASK = "***"


def scrub_url(url: str) -> str:
    """Return url with the password replaced by ***; the only way a URL may be printed."""
    try:
        parts = urlsplit(url)
    except ValueError:
        # Unparseable URLs may still embed credentials, so nothing of them is echoed.
        return _PASSWORD_MASK
    if parts.password is None or parts.hostname is None:
        return url
    userinfo = f"{parts.username or ''}:{_PASSWORD_MASK}@"
    host = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
    return urlunsplit((parts.scheme, userinfo + host, parts.path, parts.query, parts.fragment))


def scrub_password(text: str, url: str) -> str:
    """Return text with the password from url replaced by ***.

    Driver messages often echo the connection string, so any message derived from a
    driver goes through here before it can reach stderr.

    Both spellings of the password are replaced. A password containing URL-reserved
    characters is percent-encoded in the URL, but the driver is handed the decoded form
    and echoes that one, so replacing only the encoded spelling would leak it verbatim.
    """
    try:
        password = urlsplit(url).password
    except ValueError:
        return text
    if not password:
        return text
    scrubbed = text.replace(password, _PASSWORD_MASK)
    decoded = unquote(password)
    if decoded and decoded != password:
        scrubbed = scrubbed.replace(decoded, _PASSWORD_MASK)
    return scrubbed


def _render(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, str | int | float):
        raise TypeError(f"log field must be an identifier, count or duration, got {type(value)}")
    text = str(value)
    if text == "" or any(char in _NEEDS_QUOTING or _is_control(char) for char in text):
        escaped = "".join(_escape(char) for char in text)
        return f'"{escaped}"'
    return text


def one_line(text: str) -> str:
    """`text` with control characters written as escapes, so it prints as one line."""
    return "".join(
        _ESCAPES.get(char, f"\\x{ord(char):02x}") if _is_control(char) else char for char in text
    )


def _is_control(char: str) -> bool:
    return char < " " or "\x7f" <= char <= "\x9f"


def _escape(char: str) -> str:
    if char in ('"', "\\"):
        return "\\" + char
    if _is_control(char):
        return _ESCAPES.get(char, f"\\x{ord(char):02x}")
    return char


def log_event(event: str, **fields: object) -> None:
    """Write one logfmt line to stderr, e.g. `mask.table_done table=users rows=182304`."""
    parts = [event]
    parts.extend(f"{key}={_render(value)}" for key, value in fields.items())
    print(" ".join(parts), file=sys.stderr, flush=True)
