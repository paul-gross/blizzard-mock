"""A chunk's bounces placed among its visits, each at the lease epoch the hub would have recorded it under.

A bounce the land node made as it left a visit, by the choice the bounce names, shares that visit's epoch, and a
``bounce-cap`` chunk's last bounce shares its escalation's. Every other bounce takes an epoch of its own, which a lease
the hub owns holds, in date order among the visits. The visit a chunk stands at holds the newest epoch, or the hub never
polls it, so it is entered after every bounce that does not share its epoch, later than declared where it must be.
"""

from dataclasses import dataclass, replace
from datetime import datetime

from ...graph_structure import LAND_ACTION, GraphNode, GraphStructure
from ...models import Chunk, Done, NeedsHuman
from ..timeline import TERMINAL, Timeline, TimelineRefusal, Visit, instant, status_facts
from .planning import POLL_TIMEOUT, DeliveryRefusal, bounce_capped, land_nodes

#: The choice a land node leaves by when its poll times out.
FAILURE = "failure"


@dataclass(frozen=True)
class PlacedBounce:
    """One declared bounce at its epoch and land node; ``own`` when no visit or escalation shares its epoch."""

    index: int
    cause: str
    at: datetime
    epoch: int
    node: GraphNode
    own: bool


def _left_by(cause: str, choice: str) -> bool:
    return choice == (FAILURE if cause == POLL_TIMEOUT else cause)


def _node_of(structure: GraphStructure, cause: str) -> GraphNode | None:
    """The land node a bounce no visit holds was made at: the one with its cause as a choice, else the first."""
    lands = land_nodes(structure)
    wanted = FAILURE if cause == POLL_TIMEOUT else cause
    return next((node for node in lands if any(name == wanted for name, _ in node.choices)), None) or next(
        iter(lands), None
    )


def _entered_after(
    chunk: Chunk, timeline: Timeline, visits: tuple[Visit, ...], stamps: list[datetime], own: list[int]
) -> tuple[Visit, ...]:
    """The visits, the one a chunk not done stands at entered no sooner than its last bounce of an epoch of its own.

    Raises :class:`DeliveryRefusal` when that would date the visit after a fact of the chunk's status."""
    if not visits or not stamps or isinstance(chunk, Done):
        return visits
    latest = max(stamps)
    standing = visits[-1]
    if latest <= standing.entered:
        return visits
    for _, at in status_facts(chunk, timeline.anchor):
        if at < latest:
            raise DeliveryRefusal(
                ("bounces", own[stamps.index(latest)], "at"),
                f"a bounce is dated no later than the facts of the chunk's visit at node {standing.node.name}",
            )
    moved = list(visits)
    moved[-1] = replace(standing, entered=latest)
    if len(moved) > 1 and moved[-2].exit is not None:
        moved[-2] = replace(moved[-2], exit=replace(moved[-2].exit, at=latest))
    return tuple(moved)


def place_bounces(
    chunk: Chunk, structure: GraphStructure, timeline: Timeline
) -> tuple[Timeline, tuple[PlacedBounce, ...]]:
    """The timeline with its visits' epochs moved past the bounces placed between them, and each bounce placed.

    Raises :class:`DeliveryRefusal` for a bounce dated after a ``needs_human`` chunk's escalation or a ``done`` chunk's
    end, since its later lease would supersede that fact."""
    if not chunk.bounces:
        return timeline, ()
    stamps: list[datetime] = []
    for index, bounce in enumerate(chunk.bounces):
        path = ("bounces", index, "at")
        try:
            at = instant(bounce.at, timeline.anchor, path)
        except TimelineRefusal as exc:
            raise DeliveryRefusal(exc.path, str(exc)) from None
        if isinstance(chunk, NeedsHuman) and at > timeline.resolve(chunk.escalation.at):
            raise DeliveryRefusal(path, "a bounce is dated no later than the chunk's escalation")
        if isinstance(chunk, Done) and timeline.ended is not None and at > timeline.ended:
            raise DeliveryRefusal(path, "a bounce is dated no later than the chunk reached done")
        stamps.append(at)
    order = sorted(range(len(chunk.bounces)), key=lambda index: (stamps[index], index))
    visits = timeline.visits
    shared: dict[int, int] = {}
    for position, visit in enumerate(visits):
        leaving = visit.exit
        if visit.node.action != LAND_ACTION or leaving is None or leaving.to == TERMINAL:
            continue
        candidates = [
            index
            for index in order
            if index not in shared
            and visit.entered <= stamps[index] <= leaving.at
            and _left_by(chunk.bounces[index].cause, leaving.choice)
        ]
        if candidates:
            shared[candidates[-1]] = position
    if bounce_capped(chunk) and visits:
        shared[order[-1]] = len(visits) - 1
    own = [index for index in order if index not in shared]
    visits = _entered_after(chunk, timeline, visits, [stamps[index] for index in own], own)
    ranked = sorted(
        [(stamps[index], 0, "bounce", index) for index in own]
        + [(visit.entered, 1, "visit", position) for position, visit in enumerate(visits)]
    )
    epochs: dict[tuple[str, int], int] = {(kind, key): epoch for epoch, (_, _, kind, key) in enumerate(ranked, start=1)}
    moved = tuple(replace(visit, epoch=epochs[("visit", position)]) for position, visit in enumerate(visits))
    placed: list[PlacedBounce] = []
    for index in order:
        cause = chunk.bounces[index].cause
        if index in shared:
            visit = moved[shared[index]]
            placed.append(PlacedBounce(index, cause, stamps[index], visit.epoch, visit.node, own=False))
            continue
        node = _node_of(structure, cause)
        if node is None:
            raise DeliveryRefusal(("bounces", index, "cause"), f"the graph has no node with action {LAND_ACTION}")
        placed.append(PlacedBounce(index, cause, stamps[index], epochs[("bounce", index)], node, own=True))
    return replace(timeline, visits=moved), tuple(placed)
