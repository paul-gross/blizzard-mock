"""Interpret fixture times against an explicitly supplied instant."""

import re
from datetime import UTC, datetime, timedelta

_TERM = re.compile(r"([+-]?)(\d+)([smhd])")
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str) -> timedelta:
    """Parse a compound duration; an omitted sign inherits the preceding sign."""
    position = 0
    sign = 1
    seconds = 0
    for match in _TERM.finditer(value):
        if match.start() != position:
            raise ValueError(f"invalid duration: {value!r}")
        if match[1]:
            sign = -1 if match[1] == "-" else 1
        seconds += sign * int(match[2]) * _SECONDS[match[3]]
        position = match.end()
    if not value or position != len(value):
        raise ValueError(f"invalid duration: {value!r}")
    try:
        return timedelta(seconds=seconds)
    except OverflowError:
        raise ValueError(f"invalid duration: {value!r}") from None


def reaches_back(span: timedelta, instant: datetime) -> bool:
    """Whether the instant ``span`` before ``instant`` is a date a datetime can hold."""
    try:
        _ = instant - span
    except OverflowError:
        return False
    return True


def is_relative(value: str) -> bool:
    """Whether a fixture time is read against the instant of the apply, so a held record fixed it when created."""
    return value == "now" or value.startswith(("+", "-"))


def resolve_time(value: str, instant: datetime) -> datetime:
    """Resolve now, signed relative expressions, or an ISO 8601 instant."""
    if value == "now":
        return instant
    if value.startswith(("+", "-")):
        try:
            return instant + parse_duration(value)
        except OverflowError:
            raise ValueError(f"time out of range: {value!r}") from None
    return datetime.fromisoformat(value)


def resolve_fixture_instant(value: str, instant: datetime) -> datetime:
    """Resolve a fixture time as a timezone-aware UTC instant."""
    parsed = resolve_time(value, instant)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"fixture time must include a timezone: {value!r}")
    return parsed.astimezone(UTC)
