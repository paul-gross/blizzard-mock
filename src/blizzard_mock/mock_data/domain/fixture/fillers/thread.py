"""Deterministic issue-comment expansion."""

from dataclasses import dataclass
from datetime import datetime

from ..models.filler import ThreadFiller
from .common import seeded_rng

_COMMENTS = (
    "Thanks for documenting this; the next steps look clear.",
    "I reviewed the details and will follow up on the remaining work.",
    "This approach looks useful for the current milestone.",
    "The latest update addresses the concerns raised earlier.",
    "I've added some context for the team to consider.",
    "Let's keep tracking the outcome here.",
)


@dataclass(frozen=True)
class ExpandedComment:
    author: str
    at: datetime
    body: str


def generate_thread(
    spec: ThreadFiller,
    *,
    issue_at: datetime,
    instant: datetime,
    seed: int = 1,
    prefix: str,
    key: str,
    field: str,
) -> list[ExpandedComment]:
    """Space comments between issue creation and the supplied instant."""
    rng = seeded_rng(seed, prefix, key, field)
    return [
        ExpandedComment(
            author=spec.authors[i % len(spec.authors)],
            at=issue_at + (instant - issue_at) * ((i + 1) / (spec.comments + 1)),
            body=rng.choice(_COMMENTS),
        )
        for i in range(spec.comments)
    ]
