"""Expand usage filler without acquiring a clock or modifying declarations."""

from dataclasses import dataclass
from datetime import datetime

from ..enums import UsageKind
from ..models.filler import UsageFiller
from ..time import parse_duration
from .common import seeded_rng


@dataclass(frozen=True)
class ExpandedUsage:
    at: datetime
    kind: UsageKind
    node: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    cost_usd: float


def generate_usage(
    filler: UsageFiller,
    instant: datetime,
    node: str,
    *,
    seed: int = 1,
    prefix: str = "",
    key: str,
    field: str = "usage",
) -> list[ExpandedUsage]:
    spec = filler.generate
    interval = parse_duration(spec.every)
    duration = parse_duration(spec.for_)
    if interval.total_seconds() <= 0 or duration.total_seconds() < 0:
        raise ValueError("usage interval must be positive and duration nonnegative")
    count = duration // interval
    rng = seeded_rng(seed, prefix, key, field)
    return [
        ExpandedUsage(
            at=instant - interval * (count - index - 1),
            kind="spawn" if index == 0 else "resume",
            node=node,
            model=spec.models[index % len(spec.models)],
            input_tokens=rng.randint(20_000, 200_000),
            output_tokens=rng.randint(1_000, 20_000),
            cache_read_tokens=0,
            cache_create_tokens=0,
            cost_usd=rng.uniform(*spec.cost_per_call),
        )
        for index in range(count)
    ]
