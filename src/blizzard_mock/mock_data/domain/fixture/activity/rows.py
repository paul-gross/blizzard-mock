"""One chunk's rows: the facts the hub derives its status from, as its own paths would have left them.

Only the chunk's id is minted. Every other id is derived from it and dated at its own fact, so a retry rebuilds the
same rows and an id's embedded time is its fact's.
"""

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from blizzard_mock.clock import FixedClock
from blizzard_mock.ids import mint

from ...facts import FactRow
from ...hub.artifact_seed import ASSET, compose_artifact
from ...hub.decision_seed import DecisionChoice, compose_decision
from ...hub.escalation_seed import compose_escalation
from ...hub.lease_seed import HUB_RUNNER_ID, compose_lease_rows
from ...hub.question_seed import compose_question
from ...ids import ARTIFACT_PREFIX, DEPENDENCY_PREFIX, TRANSITION_PREFIX
from ..graph_structure import GraphStructure
from ..models import Chunk, Claimed, Done, NeedsHuman, Paused, Running, Stopped, WaitingOnHuman
from .delivery import PullFacts, commit_artifact, covering, delivery_rows, place_bounces
from .snapshot import HUB_SOURCE
from .timeline import (
    HUB,
    STEP,
    TERMINAL,
    Timeline,
    Visit,
    build_timeline,
    claimed_shape,
    delivery_instants,
    history_instants,
    instant,
    is_dated,
    status_facts,
)
from .usage_events.usage import PlannedUsage, usage_rows

#: Who a seeded chunk's pending dependency and declaration are recorded as made by.
OPERATOR = "operator"
_ROUTE_PREFIX = "route"

#: Statuses whose claimed chunk holds a live route: a pause brakes the worker and keeps the claim.
CLAIMED = ("running", "delivering", "paused", "waiting_on_human", "needs_human")


@dataclass(frozen=True)
class Placement:
    """Where the apply's records sit: the ids a chunk's rows name."""

    chunk_id: str
    graph: GraphStructure
    project_id: str
    urgency_id: str
    #: The runner's id, when the chunk names one, and the id of the runner whose configuration imposes its gate.
    runner_id: str | None
    imposer_id: str | None
    #: ``(work source id, ref)`` of each work item, in the order the chunk names them.
    refs: Sequence[tuple[str, str]]
    prerequisites: Sequence[str]
    token_hash: str | None
    #: The instants the chunk's mint is held against: its project's creation and its first source's link.
    project_created: datetime | None
    source_linked: datetime | None
    #: Whether the chunk is one the hub minted for a hub item, so its ``chunks`` and work-ref rows already exist.
    adopted: bool = False
    #: Each declared pull request as the forge holds it.
    pulls: Sequence[PullFacts] = ()
    #: The chunk's usage rows.
    usage: Sequence[PlannedUsage] = ()


def derived_id(prefix: str, chunk_id: str, label: str, at: datetime) -> str:
    """An id for the fact ``label`` of ``chunk_id``, dated ``at``: the same on every run."""
    return mint(prefix, FixedClock(at), random.Random(f"{chunk_id}/{label}"))


def _rng(chunk_id: str, label: str) -> random.Random:
    return random.Random(f"{chunk_id}/{label}")


def mint_anchor(chunk: Chunk, anchor: datetime, placement: Placement) -> tuple[datetime, datetime | None]:
    """The anchor the chunk's times resolve against and the instant it is minted at when that differs.

    ``chunk-sources-linked`` judges a chunk minted after its project, so one whose first source is linked later than
    its first fact is minted at the link when undated, and just before its project was created when dated; a chunk
    that declares its mint keeps it apart from the others by moving it back by the project's age."""
    link, created = placement.source_linked, placement.project_created
    if link is None:
        return anchor, None
    facts = [
        *history_instants(chunk, anchor),
        *(at for _, at in status_facts(chunk, anchor)),
        *delivery_instants(chunk, anchor),
        *([] if chunk.minted is None else [instant(chunk.minted, anchor, ("minted",))]),
    ]
    first = min(facts, default=anchor)
    if link > first and (created is None or created <= first):
        if not is_dated(chunk):
            return link, None
        if chunk.minted is not None and created is not None:
            # Moved back by the project's age, a declared mint keeps its spacing from the others it is moved with.
            declared = instant(chunk.minted, anchor, ("minted",))
            return anchor, declared - (anchor - created) - timedelta(seconds=1)
        return anchor, (created or first) - timedelta(seconds=1)
    return anchor, None


def environments_of(chunk: Chunk) -> list[str]:
    """The environments a chunk declares its live route holds."""
    return chunk.environments if isinstance(chunk, Claimed) else []


def records_runner(chunk: Chunk, timeline: Timeline) -> bool:
    """Whether the chunk's rows name its runner where it is read back: a live route, or an epoch the runner owns."""
    if isinstance(chunk, Done) and not timeline.visits:
        return True
    if chunk.status in CLAIMED and timeline.current is not None:
        return True
    return any(visit.owner != HUB for visit in timeline.visits)


def _owner(visit: Visit, runner_id: str | None) -> str:
    if visit.owner == HUB:
        return HUB_RUNNER_ID
    if runner_id is None:
        raise ValueError("a visit at a runner node has no runner")
    return runner_id


def _transition(
    placement: Placement,
    *,
    source: str | None,
    target: str,
    choice: str | None,
    epoch: int,
    author: str,
    at: datetime,
) -> FactRow:
    label = f"transition/{epoch}/{source}/{target}"
    return FactRow(
        "transitions",
        {
            "transition_id": derived_id(TRANSITION_PREFIX, placement.chunk_id, label, at),
            "chunk_id": placement.chunk_id,
            "graph_id": placement.graph.graph_id,
            "from_node_id": source,
            "to_node_id": target,
            "choice_name": choice,
            "reason": None,
            "decision_id": None,
            "epoch": epoch,
            "runner_id": author,
            "recorded_at": at,
        },
    )


def _visit_rows(placement: Placement, timeline: Timeline) -> list[FactRow]:
    rows: list[FactRow] = []
    for visit in timeline.visits:
        author = _owner(visit, placement.runner_id)
        rows += compose_lease_rows(
            chunk_id=placement.chunk_id, epoch=visit.epoch, runner_id=author, minted_at=visit.entered
        )
        if visit.arrives_without_origin:
            rows.append(
                _transition(
                    placement,
                    source=None,
                    target=visit.node.node_id,
                    choice=None,
                    epoch=visit.epoch,
                    author=author,
                    at=visit.entered,
                )
            )
        if visit.exit is not None:
            rows.append(
                _transition(
                    placement,
                    source=visit.node.node_id,
                    target=visit.exit.to,
                    choice=visit.exit.choice,
                    epoch=visit.epoch,
                    author=author,
                    at=visit.exit.at,
                )
            )
    return rows


def _route_rows(placement: Placement, chunk: Chunk, timeline: Timeline, workspace: str) -> list[FactRow]:
    """The routes the hub leaves: live under a claimed chunk and one that ended at a runner node, released under a
    stopped chunk and one that ended at a hub node."""
    runner_id, current = placement.runner_id, timeline.current
    if runner_id is None:
        return []
    live = chunk.status in CLAIMED or (isinstance(chunk, Done) and current is not None and current.owner != HUB)
    if live and current is not None:
        return _route(placement, runner_id, workspace, current.entered, None, None, environments_of(chunk))
    if isinstance(chunk, Done) and current is not None and timeline.ended is not None:
        return _route(placement, runner_id, workspace, current.entered, timeline.ended, "hub-step")
    if isinstance(chunk, Stopped) and current is not None:
        return _route(placement, runner_id, workspace, current.entered, timeline.resolve(chunk.stopped.at), "stop")
    return []


def _route(
    placement: Placement,
    runner_id: str,
    workspace: str,
    created: datetime,
    released: datetime | None,
    cause: str | None,
    environments: Sequence[str] = (),
) -> list[FactRow]:
    chunk_id = placement.chunk_id
    route_id = derived_id(_ROUTE_PREFIX, chunk_id, f"route/{created.isoformat()}", created)
    rows = [
        FactRow(
            "route_created",
            {
                "route_id": route_id,
                "chunk_id": chunk_id,
                "runner_id": runner_id,
                "workspace_id": workspace,
                "created_at": created,
                "seq": 1,
            },
        ),
        *(FactRow("route_environments", {"route_id": route_id, "environment_id": name}) for name in environments),
        FactRow(
            "route_token_minted",
            {"chunk_id": chunk_id, "token_hash": placement.token_hash, "seq": 2, "minted_at": created},
        ),
    ]
    if released is not None:
        rows.append(
            FactRow(
                "route_released",
                {"chunk_id": chunk_id, "released_at": released, "seq": 3, "cause": cause, "reason": None},
            )
        )
    return rows


def compose_chunk_rows(
    chunk: Chunk,
    placement: Placement,
    anchor: datetime,
    *,
    usernames: Mapping[str, str],
    contents: Mapping[int, str],
    workspace: str,
) -> list[FactRow]:
    """Every row of one chunk the apply creates. Its visits are read against the mint anchor, ``anchor`` moved to fit
    the chunk's mint; its generated usage against ``anchor`` itself, so usage never moves the mint."""
    mint, minted = (anchor, None) if placement.adopted else mint_anchor(chunk, anchor, placement)
    timeline = build_timeline(claimed_shape(chunk, placement.graph), placement.graph, mint, minted)
    timeline, bounces = place_bounces(chunk, placement.graph, timeline)
    chunk_id, at = placement.chunk_id, timeline.minted
    rows: list[FactRow] = []
    if not placement.adopted:
        rows.append(
            FactRow(
                "chunks",
                {
                    "chunk_id": chunk_id,
                    "graph_id": placement.graph.graph_id,
                    "minted_at": at,
                    "project_id": placement.project_id,
                    "urgency_id": placement.urgency_id,
                    **({"environments_wanted": len(wanted)} if (wanted := environments_of(chunk)) else {}),
                },
            )
        )
        rows += [
            FactRow("chunk_work_refs", {"chunk_id": chunk_id, "source": source, "ref": ref})
            for source, ref in placement.refs
        ]
    rows += [
        FactRow(
            "chunk_dependencies",
            {
                "dependency_id": derived_id(DEPENDENCY_PREFIX, chunk_id, f"dependency/{prerequisite}", at),
                "dependent_chunk_id": chunk_id,
                "prerequisite_chunk_id": prerequisite,
                "declared_at": at,
                "declared_by": OPERATOR,
                "released_at": None,
                "released_by": None,
            },
        )
        for prerequisite in placement.prerequisites
    ]
    if chunk.status != "not_ready":
        rows.append(FactRow("chunk_promoted", {"chunk_id": chunk_id, "promoted_at": at}))
    if isinstance(chunk, Done) and not timeline.visits:
        author = HUB_RUNNER_ID if placement.runner_id is None else placement.runner_id
        epoch = max((bounce.epoch for bounce in bounces), default=0) + 1
        rows += compose_lease_rows(chunk_id=chunk_id, epoch=epoch, runner_id=author, minted_at=at)
        rows.append(
            _transition(placement, source=None, target=TERMINAL, choice=None, epoch=epoch, author=author, at=at)
        )
    rows += _visit_rows(placement, timeline)
    rows += _route_rows(placement, chunk, timeline, workspace)
    rows += _artifact_rows(chunk, placement, timeline, contents)
    rows += _status_rows(chunk, placement, timeline, usernames)
    rows += delivery_rows(
        chunk, chunk_id, timeline, bounces, placement.pulls, placement.refs, seq=len(chunk.artifacts) + 1
    )
    rows += usage_rows(chunk_id, placement.usage, timeline, placement.runner_id, anchor)
    return rows


def _artifact_rows(
    chunk: Chunk, placement: Placement, timeline: Timeline, contents: Mapping[int, str]
) -> list[FactRow]:
    rows: list[FactRow] = []
    commits = covering(chunk, placement.pulls)
    for sequence, (index, artifact) in enumerate(enumerate(chunk.artifacts), start=1):
        visit = next(v for v in reversed(timeline.visits) if v.node.name == artifact.node)
        if index in commits:
            label = f"{artifact.name}/{index}"
            rows.append(commit_artifact(placement.chunk_id, visit, artifact.name, commits[index], sequence, label))
            continue
        rows.append(
            compose_artifact(
                chunk_id=placement.chunk_id,
                node_id=visit.node.node_id,
                node_name=visit.node.name,
                epoch=visit.epoch,
                name=artifact.name,
                kind=ASSET,
                seq=sequence,
                clock=FixedClock(visit.entered),
                rng=_rng(placement.chunk_id, f"{ARTIFACT_PREFIX}/{artifact.name}/{index}"),
                content=contents[index],
            )
        )
    return rows


def _status_rows(chunk: Chunk, placement: Placement, timeline: Timeline, usernames: Mapping[str, str]) -> list[FactRow]:
    chunk_id, current = placement.chunk_id, timeline.current
    rows: list[FactRow] = []
    if isinstance(chunk, Paused):
        rows.append(
            FactRow(
                "chunk_pause_facts",
                {
                    "chunk_id": chunk_id,
                    "paused": True,
                    "set_at": timeline.resolve(chunk.paused.at),
                    "set_by": usernames[chunk.paused.by],
                },
            )
        )
    elif isinstance(chunk, Stopped):
        rows.append(
            FactRow(
                "chunk_stopped",
                {
                    "chunk_id": chunk_id,
                    "stopped_at": timeline.resolve(chunk.stopped.at),
                    "stopped_by": usernames[chunk.stopped.by],
                },
            )
        )
    elif isinstance(chunk, NeedsHuman) and current is not None:
        row = compose_escalation(
            chunk_id=chunk_id,
            epoch=current.epoch,
            recorded_at=timeline.resolve(chunk.escalation.at),
            reason=chunk.escalation.cause,
            detail=chunk.escalation.detail,
        )
        rows.append(row)
    elif isinstance(chunk, WaitingOnHuman) and current is not None:
        rows += _question_rows(chunk, placement, current, usernames, timeline)
        rows += _decision_rows(chunk, placement, current, timeline)
    elif isinstance(chunk, Running) and current is not None:
        rows += _question_rows(chunk, placement, current, usernames, timeline)
    elif isinstance(chunk, Done) and timeline.ended is not None:
        rows.append(FactRow("delivery_landed", {"chunk_id": chunk_id, "landed_at": timeline.ended}))
        rows += [_close(chunk_id, source, ref, timeline.ended) for source, ref in placement.refs]
    return rows


def _close(chunk_id: str, source: str, ref: str, at: datetime) -> FactRow:
    """A forge issue's closure outcome, written directly; a hub item gets a pending intent, which the hub's close drain
    takes up to close the item and record the closure itself."""
    if source == HUB_SOURCE:
        return FactRow(
            "close_intents",
            {"chunk_id": chunk_id, "source": source, "ref": ref, "enqueued_at": at, "retired_at": None},
        )
    return FactRow(
        "work_item_closures",
        {"chunk_id": chunk_id, "source": source, "ref": ref, "outcome": "closed", "reason": None, "recorded_at": at},
    )


def _question_rows(
    chunk: WaitingOnHuman | Running,
    placement: Placement,
    current: Visit,
    usernames: Mapping[str, str],
    timeline: Timeline,
) -> list[FactRow]:
    """Each question at the current visit; a delivered answer is delivered a second after it is given."""
    rows: list[FactRow] = []
    runner_id = placement.runner_id
    assert runner_id is not None
    for position, question in enumerate(chunk.questions):
        asked = timeline.resolve(question.at)
        answer = question.answer
        seed = compose_question(
            chunk_id=placement.chunk_id,
            clock=FixedClock(asked),
            rng=_rng(placement.chunk_id, f"question/{position}"),
            question=question.text,
            options=question.options,
            node_id=current.node.node_id,
            runner_id=runner_id,
            epoch=current.epoch,
            answer=None if answer is None else answer.text,
            answered_by=None if answer is None else usernames[answer.by],
            answered_at=None if answer is None else timeline.resolve(answer.at),
            delivered=answer is not None and answer.delivered,
            delivered_at=None if answer is None else timeline.resolve(answer.at) + STEP,
            project_id=placement.project_id,
        )
        rows += seed.rows
    return rows


def _decision_rows(chunk: WaitingOnHuman, placement: Placement, current: Visit, timeline: Timeline) -> list[FactRow]:
    if chunk.decision is None:
        return []
    imposed = chunk.decision.imposed_by
    arrived = timeline.visits[-2].epoch if len(timeline.visits) > 1 else current.epoch
    epoch = current.epoch if imposed is not None else arrived
    return compose_decision(
        chunk_id=placement.chunk_id,
        node_id=current.node.node_id,
        node_name=current.node.name,
        clock=FixedClock(current.entered),
        rng=_rng(placement.chunk_id, "decision"),
        choices=[DecisionChoice(name) for name, _ in current.node.choices],
        epoch=epoch,
        imposed_by_runner_id=placement.imposer_id if imposed is not None else None,
        project_id=placement.project_id,
    ).rows
