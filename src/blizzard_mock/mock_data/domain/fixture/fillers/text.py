"""Deterministic prose expansion."""

from ..models.filler import Text
from .common import seeded_rng

_SENTENCES = (
    "The team reviewed the current work and identified the next steps.",
    "The implementation follows the existing project conventions.",
    "The changes are ready for another round of feedback.",
    "The remaining details will be tracked with the related work.",
    "This update keeps the intended behavior clear and testable.",
    "The notes capture the decisions made during the investigation.",
    "The proposed approach keeps the scope focused.",
    "The results provide useful context for the next iteration.",
)


def generate_text(value: Text, *, seed: int = 1, prefix: str, key: str, field: str) -> str:
    """Expand generated prose, leaving explicitly authored text untouched."""
    if isinstance(value, str):
        return value
    rng = seeded_rng(seed, prefix, key, field)
    return "\n\n".join(" ".join(rng.choices(_SENTENCES, k=rng.randint(2, 5))) for _ in range(value.generate.paragraphs))
