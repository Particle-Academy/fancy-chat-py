"""JSON as it goes on the wire: strict on the way in, compact on the way out."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

_TIMESTAMP = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?(?:Z|([+-])([0-9]{2}):([0-9]{2}))"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: What JavaScript's `trim()` removes. `str.strip()` also removes four control characters.
SPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: object) -> bool:
    """A finite number. `True` is not one."""
    if isinstance(value, float):
        return value - value == 0
    return is_int(value)


def optional_text(value: object) -> bool:
    return value is None or isinstance(value, str)


def encode(value: object) -> str:
    """Compact JSON. Raises `ValueError` on NaN, infinity, half a surrogate pair or a loop."""
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        text.encode()
    except (TypeError, RecursionError) as error:
        raise ValueError("not JSON") from error
    return text


def json_bytes(value: object) -> int:
    return len(encode(value).encode())


def deeper_than(value: object, depth: int) -> bool:
    """Whether lists and objects nest more than `depth` deep. Never recurses."""
    level = [value]
    while level:
        level = [
            child
            for item in level
            if isinstance(item, (dict, list, tuple))
            for child in (item.values() if isinstance(item, dict) else item)
            if isinstance(child, (dict, list, tuple))
        ]
        if level:
            depth -= 1
        if depth < 1:
            return True
    return False


def decode(raw: bytes, depth: int) -> Any:
    """Parses a request body. Raises `ValueError` on anything `encode` could not send back."""
    try:
        value = json.loads(raw.decode())
    except RecursionError as error:
        raise ValueError("nested too deep") from error
    if deeper_than(value, depth):
        raise ValueError("nested too deep")
    encode(value)
    return value


def clone(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: clone(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clone(item) for item in value]
    return value


def iso(ms: int) -> str:
    at = _EPOCH + timedelta(milliseconds=ms)
    return f"{at:%Y-%m-%dT%H:%M:%S}.{ms % 1000:03d}Z"


def is_timestamp(value: object) -> bool:
    """An ISO 8601 timestamp with a zone, as every `at` and deadline carries. The shape only."""
    return isinstance(value, str) and _TIMESTAMP.fullmatch(value) is not None


def parse_ms(value: object) -> int | None:
    """Milliseconds since the epoch, or None when it names no real instant."""
    match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    fraction, sign, off_hours, off_minutes = match.groups()[6:]
    try:
        zone = UTC
        if sign:
            if int(off_minutes) > 59:
                return None
            offset = timedelta(hours=int(off_hours), minutes=int(off_minutes))
            zone = timezone(-offset if sign == "-" else offset)
        at = datetime(year, month, day, hour, minute, second, tzinfo=zone)
    except ValueError:
        return None
    return (at - _EPOCH) // timedelta(milliseconds=1) + int(((fraction or "") + "000")[:3])
