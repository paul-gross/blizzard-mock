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
    return timedelta(seconds=seconds)


def resolve_time(value: str, instant: datetime) -> datetime:
    """Resolve now, signed relative expressions, or an ISO 8601 instant."""
    if value == "now":
        return instant
    if value.startswith(("+", "-")):
        return instant + parse_duration(value)
    return datetime.fromisoformat(value)


def resolve_invitation_time(value: str, instant: datetime) -> datetime:
    """Resolve invitation timestamps as timezone-aware UTC instants."""
    parsed = resolve_time(value, instant)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"fixture time must include a timezone: {value!r}")
    return parsed.astimezone(UTC)
