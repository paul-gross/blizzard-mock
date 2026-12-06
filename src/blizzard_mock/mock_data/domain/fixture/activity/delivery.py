"""The delivery slice's fields, refused as not yet applied until that slice replaces this module."""

from collections.abc import Iterator

from ..models import Chunk, Delivering, NeedsHuman

FIELDS = "pull requests, git_commit artifacts, bounces, delivering, and bounce-cap"


def unapplied(chunk: Chunk) -> Iterator[tuple[tuple[str | int, ...], str]]:
    """Each delivery field the chunk declares, with its path in the chunk."""
    if chunk.pull_requests:
        yield ("pull_requests",), "pull_requests"
    for index, artifact in enumerate(chunk.artifacts):
        if artifact.kind == "git_commit":
            yield ("artifacts", index, "kind"), "git_commit artifacts"
    if chunk.bounces:
        yield ("bounces",), "bounces"
    if isinstance(chunk, Delivering):
        yield ("status",), "status delivering"
    if isinstance(chunk, NeedsHuman) and chunk.escalation.cause == "bounce-cap":
        yield ("escalation", "cause"), "escalation cause bounce-cap"
