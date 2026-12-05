from datetime import UTC, datetime, timedelta

import pytest

from blizzard_mock.mock_data.domain.fixture.time import parse_duration, resolve_time


@pytest.mark.parametrize(("value", "delta"), [("-2d4h", -52 * 3600), ("-2d+40m", -170400), ("+40m", 2400)])
def test_relative_time(value: str, delta: int) -> None:
    instant = datetime(2025, 1, 1, tzinfo=UTC)
    assert resolve_time(value, instant) == instant + timedelta(seconds=delta)
    assert resolve_time("now", instant) == instant


@pytest.mark.parametrize("value", ["", "1h blah", "1x", "1h+", "1.5h"])
def test_invalid_duration(value: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(value)


def test_absolute_time() -> None:
    instant = datetime(2025, 1, 1, tzinfo=UTC)
    assert resolve_time("2024-01-01T00:00:00Z", instant) == datetime(2024, 1, 1, tzinfo=UTC)
