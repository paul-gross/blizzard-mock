"""Canonical ordering of fixture documents."""

from collections.abc import Iterable

from .models import AnyFixture

KIND_ORDER = ("shell", "codebase", "backlog", "graphs", "gardening", "runners", "activity")


def order_fixtures(fixtures: Iterable[AnyFixture]) -> list[AnyFixture]:
    """Order by kind, retaining supplied order within each kind."""
    return sorted(fixtures, key=lambda fixture: KIND_ORDER.index(fixture.kind))
