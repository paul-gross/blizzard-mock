"""Generate fixture-owned event messages and severity-weighted events."""

from dataclasses import dataclass
from datetime import datetime

from ...hub.event_seed import HUB_EVENT_KINDS
from ..enums import EVENT_LOG_SEVERITY, EventKind, EventSeverity
from ..models.filler import EventFiller
from ..prefix import generated_event_key
from ..time import parse_duration
from .common import seeded_rng

# Phrases are fixture data, not a mirror of the sibling's event vocabulary.
EVENT_PHRASES: dict[EventKind, str] = {kind: kind.replace("-", " ").capitalize() + "." for kind in EVENT_LOG_SEVERITY}
#: The kinds a filler draws from: a tenant's own, since a generated event names nothing and a hub-level kind naming
#: nothing belongs to the hub's log, whose newest rows the hub reads back as its own export state.
TENANT_KINDS: tuple[EventKind, ...] = tuple(kind for kind in EVENT_LOG_SEVERITY if kind not in HUB_EVENT_KINDS)


@dataclass(frozen=True)
class ExpandedEvent:
    key: str
    kind: EventKind
    severity: EventSeverity
    at: datetime
    message: str
    chunk: None = None
    runner: None = None


def generate_events(
    filler: EventFiller, instant: datetime, *, seed: int = 1, prefix: str = "", key: str, field: str = "generate"
) -> list[ExpandedEvent]:
    duration = parse_duration(filler.over)
    if duration.total_seconds() < 0:
        raise ValueError("event duration must be nonnegative")
    rng = seeded_rng(seed, prefix, key, field)
    severities = sorted(filler.severities)
    weights = [filler.severities[s] for s in severities]
    events: list[ExpandedEvent] = []
    for index in range(filler.count):
        severity = rng.choices(severities, weights=weights, k=1)[0]
        kinds: list[EventKind] = [kind for kind in TENANT_KINDS if EVENT_LOG_SEVERITY[kind] == severity]
        kind = rng.choice(kinds)
        events.append(
            ExpandedEvent(
                key=generated_event_key(key, index + 1, prefix),
                kind=kind,
                severity=severity,
                at=instant - duration * rng.random(),
                message=EVENT_PHRASES[kind],
            )
        )
    return events
