"""The activity kind's event log: declared and generated events as one list of keyed records, their refusals, their
rows, and their comparison with what the env holds.

An event's row carries its minted id as its whole ``detail``, the one way an apply finds the row again, since both
event tables number their rows themselves.
"""

import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

from ....facts import FactRow
from ....hub.event_seed import compose_event
from ...application import Difference, Document
from ...enums import EVENT_LOG_SEVERITY, EventKind
from ...fillers.events import EVENT_PHRASES, generate_events
from ...models import ActivityFixture, Event
from ...prefix import generated_event_key
from ...time import is_relative, parse_duration, reaches_back, resolve_fixture_instant

KIND = "event"
#: The one key of an event row's ``detail``.
DETAIL_KEY = "fixture_event"

Path = tuple[str | int, ...]


def event_detail(event_id: str) -> str:
    """The ``detail`` an event row carries, serialized one fixed way so the row is found by it."""
    return json.dumps({DETAIL_KEY: event_id}, separators=(",", ":"))


@dataclass(frozen=True)
class PlannedEvent:
    """One event to hold: declared, with its declaration, or generated, with its time from the apply's anchor as
    ``offset``. ``path`` locates it in its document."""

    key: str
    kind: EventKind
    message: str
    document: Document
    path: Path
    declared: Event | None = None
    offset: timedelta | None = None

    @property
    def chunk(self) -> str | None:
        return None if self.declared is None else self.declared.chunk

    @property
    def runner(self) -> str | None:
        return None if self.declared is None else self.declared.runner

    def where(self, *path: str | int) -> str:
        return self.document.location((*self.path, *path))

    def at(self, anchor: datetime) -> datetime:
        if self.declared is not None:
            return resolve_fixture_instant(self.declared.at, anchor)
        assert self.offset is not None
        return anchor + self.offset


@dataclass(frozen=True)
class HeldEvent:
    """An event row the env holds; ``chunk`` and ``runner`` by the key an apply recorded them under, else their id."""

    kind: str
    message: str
    at: datetime
    chunk: str | None = None
    runner: str | None = None


def _fixtures(documents: Sequence[Document]) -> Iterator[tuple[Document, ActivityFixture]]:
    for document in documents:
        yield document, cast(ActivityFixture, document.fixture)


def positional_key(fixture: ActivityFixture, index: int) -> str:
    """The key of the fixture's ``index``-th event: its own, else its place in the list."""
    return fixture.events[index].key or f"{fixture.name}#{index + 1}"


def declared_keys(documents: Sequence[Document], prefix: str) -> Iterator[tuple[Document, Path, str]]:
    """Each event's key, declared or generated, with its document and path; known before any time is read."""
    for document, fixture in _fixtures(documents):
        for index in range(len(fixture.events)):
            yield document, ("events", index), positional_key(fixture, index)
        if fixture.generate is not None:
            for index in range(fixture.generate.count):
                yield document, ("generate",), generated_event_key(fixture.name, index + 1, prefix)


def static_refusals(documents: Sequence[Document], prefix: str, nominal: datetime) -> Iterator[tuple[str, str]]:
    """Each refusal no read is needed for, as its location and message: a shared key, and an invalid time or
    duration."""
    seen: set[str] = set()
    for document, path, key in declared_keys(documents, prefix):
        if key in seen:
            yield document.location(path), f"duplicate event key {key}"
        seen.add(key)
    for document, fixture in _fixtures(documents):
        for index, event in enumerate(fixture.events):
            path = ("events", index)
            try:
                resolve_fixture_instant(event.at, nominal)
            except ValueError:
                yield document.location((*path, "at")), f"invalid time {event.at!r}"
        if fixture.generate is not None:
            try:
                over = parse_duration(fixture.generate.over)
            except ValueError:
                yield document.location(("generate", "over")), f"invalid duration {fixture.generate.over!r}"
                continue
            if over < timedelta(0):
                yield document.location(("generate", "over")), "event duration must be nonnegative"
            elif not reaches_back(over, nominal):
                yield document.location(("generate", "over")), f"duration {fixture.generate.over!r} is out of range"


def expand(documents: Sequence[Document], instant: datetime, *, seed: int, prefix: str) -> list[PlannedEvent]:
    """Every event, declared then generated per document; an empty message is its kind's phrase."""
    planned: list[PlannedEvent] = []
    for document, fixture in _fixtures(documents):
        for index, event in enumerate(fixture.events):
            planned.append(
                PlannedEvent(
                    positional_key(fixture, index),
                    event.kind,
                    event.message or EVENT_PHRASES[event.kind],
                    document,
                    ("events", index),
                    declared=event,
                )
            )
        if fixture.generate is not None:
            for item in generate_events(fixture.generate, instant, seed=seed, prefix=prefix, key=fixture.name):
                planned.append(
                    PlannedEvent(item.key, item.kind, item.message, document, ("generate",), offset=item.at - instant)
                )
    return planned


def event_row(event: PlannedEvent, event_id: str, at: datetime, chunk_id: str | None, runner_id: str | None) -> FactRow:
    """The event's row: in the hub's own log for a hub-level kind naming nothing, else in the tenant's."""
    return compose_event(
        kind=event.kind,
        severity=EVENT_LOG_SEVERITY[event.kind],
        message=event.message,
        runner_id=runner_id,
        chunk_id=chunk_id,
        detail=event_detail(event_id),
        recorded_at=at,
    )


def event_differences(event: PlannedEvent, held: HeldEvent) -> list[Difference]:
    """A held event against its declaration: ``kind``, and ``chunk``, ``runner`` and ``message`` where declared, ``at``
    where absolute; a generated one on ``kind`` and ``message``."""
    found: list[Difference] = []

    def check(field: str, env: object, fixture: object) -> None:
        if env != fixture:
            found.append(Difference(KIND, event.key, field, env, fixture))

    check("kind", held.kind, event.kind)
    declared = event.declared
    if declared is None:
        check("message", held.message, event.message)
        return found
    if declared.chunk is not None:
        check("chunk", held.chunk, declared.chunk)
    if declared.runner is not None:
        check("runner", held.runner, declared.runner)
    if "message" in declared.model_fields_set:
        check("message", held.message, event.message)
    if not is_relative(declared.at) and held.at != resolve_fixture_instant(declared.at, held.at):
        check("at", held.at.isoformat(), declared.at)
    return found
