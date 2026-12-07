"""The fields only the env's own runner serves: none is applied, and each is refused naming its field."""

from collections.abc import Iterator

from ..models import Chunk, NeedsHuman


def unapplied(chunk: Chunk) -> Iterator[tuple[tuple[str | int, ...], str]]:
    """Each field only the env's own runner serves that the chunk declares, with its path in the chunk."""
    if chunk.runner == "self":
        yield ("runner",), "runner self"
    if chunk.transcript is not None:
        yield ("transcript",), "transcript"
    if isinstance(chunk, NeedsHuman) and chunk.takeover is not None:
        yield ("takeover",), "takeover"
