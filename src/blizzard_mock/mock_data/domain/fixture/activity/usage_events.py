"""Usage and the event log, refused as not yet applied until that slice replaces this module."""

from collections.abc import Iterator

from ..models import ActivityFixture, Chunk

FIELDS = "usage, events, and generate"


def unapplied(chunk: Chunk) -> Iterator[tuple[tuple[str | int, ...], str]]:
    """The chunk's usage, with its path in the chunk."""
    if chunk.usage:
        yield ("usage",), "usage"


def unapplied_fixture(fixture: ActivityFixture) -> Iterator[tuple[tuple[str | int, ...], str]]:
    """Each fixture-level field of the slice that the document declares, with its path."""
    if fixture.events:
        yield ("events",), "events"
    if fixture.generate is not None:
        yield ("generate",), "generate"
