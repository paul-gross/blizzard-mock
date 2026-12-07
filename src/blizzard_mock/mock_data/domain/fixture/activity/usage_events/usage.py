"""A chunk's usage: each row placed at a visit, generated rows expanded, their rows, and their comparison.

A written-out row belongs to the chunk's last visit at its ``node``, dated when that visit began. Generated usage sits
at the last runner node the chunk visited and ends at the apply instant. Either takes its visit's epoch and runner, so a
row at a node the hub executes, which runs no model, is refused.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta

from ....facts import FactRow
from ....hub.usage_seed import compose_usage
from ...application import Difference
from ...enums import UsageKind
from ...fillers.usage import generate_usage
from ...models import Chunk
from ...models.filler import UsageFiller
from ...time import parse_duration, reaches_back
from ..held import HeldUsage
from ..timeline import HUB, Timeline, Visit, visited_nodes

Path = tuple[str | int, ...]


class UsageRefusal(ValueError):
    """Usage the hub could not hold; ``path`` locates the field in its chunk."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path


@dataclass(frozen=True)
class PlannedUsage:
    """One usage row to write. ``node`` is ``None`` for a generated row whose chunk's graph is still unknown, and
    ``offset`` is a generated row's time from the apply's anchor; a written-out row is dated by its visit."""

    kind: UsageKind
    node: str | None
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    cost_usd: float | None
    estimated_cost_usd: float | None
    offset: timedelta | None = None


def static_refusals(chunk: Chunk, nominal: datetime) -> Iterator[tuple[Path, str]]:
    """A filler's invalid ``every`` or ``for``, or a ``for`` reaching back from ``nominal`` past any date, and a
    written-out row at a node the chunk never visits."""
    usage = chunk.usage
    if isinstance(usage, UsageFiller):
        for field, value in (("every", usage.generate.every), ("for", usage.generate.for_)):
            try:
                parse_duration(value)
            except ValueError:
                yield ("usage", "generate", field), f"invalid duration {value!r}"
                return
        if parse_duration(usage.generate.every) <= timedelta(0):
            yield ("usage", "generate", "every"), "usage interval must be positive"
        span = parse_duration(usage.generate.for_)
        if span < timedelta(0):
            yield ("usage", "generate", "for"), "usage duration must be nonnegative"
        elif not reaches_back(span, nominal):
            yield ("usage", "generate", "for"), f"duration {usage.generate.for_!r} is out of range"
        return
    visited = set(visited_nodes(chunk))
    for index, row in enumerate(usage):
        if row.node not in visited:
            yield ("usage", index, "node"), f"usage is at node {row.node}, which the chunk never visits"


def _last_runner_visit(timeline: Timeline) -> Visit | None:
    return next((visit for visit in reversed(timeline.visits) if visit.owner != HUB), None)


def _visit_at(timeline: Timeline, node: str) -> Visit | None:
    return next((visit for visit in reversed(timeline.visits) if visit.node.name == node), None)


def expand(chunk: Chunk, timeline: Timeline | None, anchor: datetime, *, seed: int, prefix: str) -> list[PlannedUsage]:
    """The chunk's usage rows, each checked against ``timeline`` when the chunk's graph is known."""
    usage = chunk.usage
    if isinstance(usage, UsageFiller):
        node: str | None = None
        if timeline is not None:
            visit = _last_runner_visit(timeline)
            if visit is None:
                raise UsageRefusal(
                    ("usage",), "generated usage needs a visit at a runner node, and the chunk holds none"
                )
            node = visit.node.name
        rows = generate_usage(usage, anchor, node or "", seed=seed, prefix=prefix, key=chunk.key)
        return [
            PlannedUsage(
                row.kind,
                node,
                row.model,
                row.input_tokens,
                row.output_tokens,
                row.cache_read_tokens,
                row.cache_create_tokens,
                row.cost_usd,
                None,
                row.at - anchor,
            )
            for row in rows
        ]
    planned: list[PlannedUsage] = []
    for index, row in enumerate(usage):
        if timeline is not None:
            visit = _visit_at(timeline, row.node)
            if visit is None:
                raise UsageRefusal(
                    ("usage", index, "node"),
                    f"usage is at node {row.node}, where a chunk no runner claimed holds no visit to record it",
                )
            if visit.owner == HUB:
                raise UsageRefusal(
                    ("usage", index, "node"), f"node {row.node} is executed by the hub, which runs no model"
                )
        planned.append(
            PlannedUsage(
                row.kind,
                row.node,
                row.model,
                row.input_tokens,
                row.output_tokens,
                row.cache_read_tokens,
                row.cache_create_tokens,
                row.cost_usd,
                row.estimated_cost_usd,
            )
        )
    return planned


def usage_rows(
    chunk_id: str, usage: Sequence[PlannedUsage], timeline: Timeline, runner_id: str | None, anchor: datetime
) -> list[FactRow]:
    """One ``usage_facts`` row per planned row, at its visit on the timeline with bounces placed."""
    rows: list[FactRow] = []
    for item in usage:
        visit = _last_runner_visit(timeline) if item.node is None else _visit_at(timeline, item.node)
        if visit is None or visit.owner == HUB or runner_id is None:
            raise ValueError(f"usage of chunk {chunk_id} at node {item.node} has no runner visit to sit at")
        rows.append(
            compose_usage(
                chunk_id=chunk_id,
                node_id=visit.node.node_id,
                epoch=visit.epoch,
                runner_id=runner_id,
                kind=item.kind,
                model=item.model,
                input_tokens=item.input_tokens,
                output_tokens=item.output_tokens,
                cache_read_tokens=item.cache_read_tokens,
                cache_create_tokens=item.cache_create_tokens,
                cost_usd=item.cost_usd,
                estimated_cost_usd=item.estimated_cost_usd,
                recorded_at=visit.entered if item.offset is None else anchor + item.offset,
            )
        )
    return rows


_FIELDS = tuple(item.name for item in fields(HeldUsage))


def _differing(item: PlannedUsage, held: HeldUsage) -> list[tuple[str, object, object]]:
    """Each field but time on which the planned row differs from the held one, as the field, the planned value and the
    held one; a node still unknown is taken as held."""
    filled = item if item.node is not None else replace(item, node=held.node)
    found: list[tuple[str, object, object]] = []
    for name in _FIELDS:
        mine, theirs = getattr(filled, name), getattr(held, name)
        if mine != theirs:
            found.append((name, mine, theirs))
    return found


def usage_differences(chunk: Chunk, planned: Sequence[PlannedUsage], held: Sequence[HeldUsage]) -> list[Difference]:
    """A declared usage against the held rows in order: a different count is one ``usage`` difference, a written-out
    row differs field by field, and generated usage differs as a whole."""
    if "usage" not in chunk.model_fields_set:
        return []
    key = chunk.key
    if len(planned) != len(held):
        return [Difference("chunk", key, "usage", f"{len(held)} rows", f"{len(planned)} rows")]
    if isinstance(chunk.usage, UsageFiller):
        differing = sum(bool(_differing(item, other)) for item, other in zip(planned, held, strict=True))
        if differing:
            return [Difference("chunk", key, "usage", f"{differing} of {len(held)} rows differ", "generated usage")]
        return []
    found: list[Difference] = []
    for index, (item, other) in enumerate(zip(planned, held, strict=True)):
        for name, mine, theirs in _differing(item, other):
            found.append(Difference("chunk", key, f"usage.{index}.{name}", theirs, mine))
    return found
