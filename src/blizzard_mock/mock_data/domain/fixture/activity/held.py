"""A chunk the env already holds, as its facts leave it: what the hub would derive and what a fixture declares.

The derivation mirrors the hub's precedence for the fact families a fixture writes. A chunk with any fact at all counts
as touched: a person or the hub has moved it since it was minted.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import cast

from ...hub.artifact_seed import GIT_COMMIT, git_commit_branch
from ...hub.lease_seed import HUB_RUNNER_ID
from .timeline import TERMINAL

Rows = Mapping[str, Sequence[Mapping[str, object]]]

#: The fact tables whose rows, found beside a minted chunk, mean it is no longer as the hub minted it.
FACT_TABLES = (
    "chunk_promoted",
    "chunk_demoted",
    "chunk_stopped",
    "chunk_completed",
    "transitions",
    "chunk_migrations",
    "chunk_restarts",
    "escalations",
    "lease_facts",
    "epoch_owners",
    "requeues",
    "questions",
    "answer_deliveries",
    "decisions",
    "chunk_pause_facts",
    "route_created",
    "artifacts",
    "chunk_bounces",
    "usage_facts",
)


@dataclass(frozen=True)
class Names:
    """What the ids in a held chunk's rows name: node ids their node and executor, graph ids their name and entry
    node, and the other ids the slug or fixture key they are declared by. An id with no entry stands for itself."""

    nodes: Mapping[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    graphs: Mapping[str, tuple[str, str]] = field(default_factory=dict[str, tuple[str, str]])
    projects: Mapping[str, str] = field(default_factory=dict[str, str])
    urgencies: Mapping[str, str] = field(default_factory=dict[str, str])
    sources: Mapping[str, str] = field(default_factory=dict[str, str])
    runners: Mapping[str, str] = field(default_factory=dict[str, str])
    chunks: Mapping[str, str] = field(default_factory=dict[str, str])

    def node(self, node_id: str) -> str:
        return self.nodes.get(node_id, (node_id, ""))[0]


@dataclass(frozen=True)
class HeldAnswer:
    text: str
    by: str
    at: datetime
    delivered: bool = False


@dataclass(frozen=True)
class HeldQuestion:
    text: str
    options: tuple[str, ...]
    at: datetime
    answer: HeldAnswer | None
    question_id: str


@dataclass(frozen=True)
class HeldArtifact:
    """One held artifact; a ``git_commit``'s ``content`` is its branch. ``hub`` marks one at a hub node."""

    name: str
    node: str
    content: str
    kind: str = "asset"
    hub: bool = False


@dataclass(frozen=True)
class HeldUsage:
    """One held usage row, its node by name."""

    kind: str
    node: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    cost_usd: float | None
    estimated_cost_usd: float | None


@dataclass(frozen=True)
class HeldChunk:
    """What a held chunk's rows say, by the names a fixture declares them under.

    ``node`` is where the newest movement left the chunk, the graph's entry node before any, and ``done_from`` the node
    it reached the terminal from. ``runner`` is the live route's, else the newest runner-owned epoch's owner. ``path``
    holds the nodes visited in order, ``choices`` the choice taken out of each and ``entered`` when each began.
    """

    chunk_id: str
    graph: str
    project: str
    urgency: str
    promoted: bool = False
    stopped: bool = False
    completed: bool = False
    paused: bool = False
    escalated: bool = False
    asking: bool = False
    gated: bool = False
    live_route: bool = False
    terminal: bool = False
    hub_node: bool = False
    node: str | None = None
    done_from: str | None = None
    runner: str | None = None
    touched: bool = False
    path: tuple[str, ...] = ()
    choices: tuple[str | None, ...] = ()
    entered: tuple[datetime | None, ...] = ()
    work: tuple[tuple[str, str], ...] = ()
    after: frozenset[str] = frozenset()
    artifacts: tuple[HeldArtifact, ...] = ()
    pause: tuple[str, datetime] | None = None
    stop: tuple[str, datetime] | None = None
    escalation: tuple[str | None, str | None, datetime] | None = None
    questions: tuple[HeldQuestion, ...] = ()
    #: Whether the chunk holds a gate decision, and the runner whose configuration imposed it.
    decided: bool = False
    imposer: str | None = None
    #: Each bounce's cause and when it was recorded, oldest first.
    bounces: tuple[tuple[str, datetime], ...] = ()
    #: Its usage rows in the order they were written.
    usage: tuple[HeldUsage, ...] = ()
    #: The environments the live route holds, in the order they were recorded.
    environments: tuple[str, ...] = ()


def derive_status(held: HeldChunk) -> str:
    """The status the hub derives, first match winning."""
    if held.stopped and not held.completed:
        return "stopped"
    if held.completed or held.terminal:
        return "done"
    if held.escalated:
        return "needs_human"
    if held.asking or held.gated:
        return "waiting_on_human"
    if held.paused:
        return "paused"
    if not held.promoted and not held.live_route:
        return "not_ready"
    if held.hub_node:
        return "delivering"
    return "running" if held.live_route else "ready"


def _at(row: Mapping[str, object], column: str) -> datetime:
    value = row[column]
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value))


def _latest(rows: Sequence[Mapping[str, object]], column: str) -> datetime | None:
    return max((_at(row, column) for row in rows), default=None)


def _promoted(rows: Rows) -> bool:
    promoted = _latest(rows.get("chunk_promoted", ()), "promoted_at")
    demoted = _latest(rows.get("chunk_demoted", ()), "demoted_at")
    return promoted is not None and (demoted is None or promoted > demoted)


def _live_route(rows: Rows) -> Mapping[str, object] | None:
    created = max(rows.get("route_created", ()), key=lambda row: int(str(row["seq"])), default=None)
    if created is None:
        return None
    released = max((int(str(row["seq"])) for row in rows.get("route_released", ())), default=0)
    return created if int(str(created["seq"])) > released else None


def _order(row: Mapping[str, object]) -> tuple[datetime, int]:
    return _at(row, "recorded_at"), int(str(row["epoch"]))


def _movement(rows: Rows) -> tuple[str, str | None] | None:
    """The newest movement's family and target node id, ``None`` for a migration onto its target's entry node. An exact
    tie goes to the family recorded later: transition, then migration, then restart."""
    families = (("transition", "transitions", "to_node_id"), ("migration", "chunk_migrations", "landed_node_id"))
    ranked: list[tuple[datetime, int, int, str, str | None]] = []
    for rank, (kind, table, column) in enumerate((*families, ("restart", "chunk_restarts", "to_node_id"))):
        for row in rows.get(table, ()):
            at, epoch = _order(row)
            target = row[column]
            ranked.append((at, epoch, rank, kind, None if target is None else str(target)))
    if not ranked:
        return None
    newest = max(ranked, key=lambda item: item[:3])
    return newest[3], newest[4]


def _escalated(rows: Rows, ended: datetime | None) -> bool:
    newest = _latest(rows.get("escalations", ()), "recorded_at")
    if newest is None:
        return False
    after = [
        _latest(rows.get("lease_facts", ()), "minted_at"),
        _latest(rows.get("requeues", ()), "requeued_at"),
        _latest(rows.get("chunk_restarts", ()), "recorded_at"),
        ended,
    ]
    return not any(at is not None and at > newest for at in after)


def _ended(rows: Rows) -> datetime | None:
    stopped = _latest(rows.get("chunk_stopped", ()), "stopped_at")
    completed = _latest(rows.get("chunk_completed", ()), "completed_at")
    terminal = [_at(row, "recorded_at") for row in rows.get("transitions", ()) if row["to_node_id"] == TERMINAL]
    return max([at for at in (stopped, completed, *terminal) if at is not None], default=None)


def _runner(rows: Rows, route: Mapping[str, object] | None) -> str | None:
    """The live route's runner, else the owner of the newest epoch a runner owned; the hub's own name none."""
    if route is not None:
        return str(route["runner_id"])
    owners = [
        (int(str(row["epoch"])), str(row["runner_id"]))
        for row in rows.get("lease_facts", ())
        if str(row["runner_id"]) != HUB_RUNNER_ID
    ]
    return max(owners)[1] if owners else None


@dataclass(frozen=True)
class _Path:
    """The nodes visited in order, the choice out of each, the epoch of each where a transition carries it, and the
    node the terminal was reached from."""

    nodes: tuple[str, ...] = ()
    choices: tuple[str | None, ...] = ()
    epochs: tuple[int | None, ...] = ()
    done_from: str | None = None


def _path(rows: Rows, names: Names, entry: str | None) -> _Path:
    """A visit's epoch is the one the transition out of it carries, or the one that brought it with no origin."""
    moves = sorted(rows.get("transitions", ()), key=_order)
    if not moves:
        standing = (names.node(entry),) if entry is not None and rows.get("lease_facts") else ()
        return _Path(standing, (None,) * len(standing), (None,) * len(standing))
    path: list[str] = []
    choices: list[str | None] = []
    epochs: list[int | None] = []
    done_from: str | None = None
    for position, move in enumerate(moves):
        source, target = move["from_node_id"], str(move["to_node_id"])
        epoch = int(str(move["epoch"]))
        if source is not None:
            if position == 0:
                path.append(names.node(str(source)))
                choices.append(None)
                epochs.append(None)
            choices[-1] = None if move.get("choice_name") is None else str(move["choice_name"])
            epochs[-1] = epoch
        if target == TERMINAL:
            done_from = None if source is None else names.node(str(source))
        else:
            path.append(names.node(target))
            choices.append(None)
            epochs.append(epoch if source is None else None)
    return _Path(tuple(path), tuple(choices), tuple(epochs), done_from)


def _newest(rows: Rows, table: str, column: str) -> Mapping[str, object] | None:
    return max(rows.get(table, ()), key=lambda row: _at(row, column), default=None)


def _questions(rows: Rows) -> tuple[HeldQuestion, ...]:
    answers = {str(row["question_id"]): row for row in rows.get("question_answers", ())}
    delivered = {str(row["question_id"]) for row in rows.get("answer_deliveries", ())}
    found: list[HeldQuestion] = []
    for row in rows.get("questions", ()):
        answer = answers.get(str(row["question_id"]))
        found.append(
            HeldQuestion(
                str(row["question"]),
                tuple(str(option) for option in cast(list[object], json.loads(str(row["options"] or "[]")))),
                _at(row, "asked_at"),
                None
                if answer is None
                else HeldAnswer(
                    str(answer["answer"]),
                    str(answer["answered_by"]),
                    _at(answer, "answered_at"),
                    str(row["question_id"]) in delivered,
                ),
                str(row["question_id"]),
            )
        )
    return tuple(found)


def held_chunk(chunk: Mapping[str, object], rows: Rows, names: Names) -> HeldChunk:
    """The :class:`HeldChunk` of one ``chunks`` row and its rows by table; ``question_answers`` and
    ``decision_resolutions`` hold those of the chunk's own questions and decisions."""
    graph_id = str(chunk["graph_id"])
    graph, entry = names.graphs.get(graph_id, (graph_id, None))
    route = _live_route(rows)
    runner = _runner(rows, route)
    movement = _movement(rows)
    target = None if movement is None else movement[1]
    node_id = target or entry
    terminal = movement is not None and movement == ("transition", TERMINAL)
    walked = _path(rows, names, entry)
    minted = {int(str(row["epoch"])): _at(row, "minted_at") for row in rows.get("lease_facts", ())}
    standing = max(minted, default=None)
    pause = _newest(rows, "chunk_pause_facts", "set_at")
    stop = _newest(rows, "chunk_stopped", "stopped_at")
    escalation = _newest(rows, "escalations", "recorded_at")
    decision = _newest(rows, "decisions", "submitted_at")
    answered = {str(row["question_id"]) for row in rows.get("question_answers", ())}
    resolved = {str(row["decision_id"]) for row in rows.get("decision_resolutions", ())}
    imposer = None if decision is None or decision["imposed_by_runner_id"] is None else decision["imposed_by_runner_id"]
    return HeldChunk(
        chunk_id=str(chunk["chunk_id"]),
        graph=graph,
        project=names.projects.get(str(chunk["project_id"]), str(chunk["project_id"])),
        urgency=names.urgencies.get(str(chunk["urgency_id"]), str(chunk["urgency_id"])),
        promoted=_promoted(rows),
        stopped=stop is not None,
        completed=bool(rows.get("chunk_completed")),
        paused=pause is not None and bool(pause["paused"]),
        escalated=_escalated(rows, _ended(rows)),
        asking=any(str(row["question_id"]) not in answered for row in rows.get("questions", ())),
        gated=any(str(row["decision_id"]) not in resolved for row in rows.get("decisions", ())),
        live_route=route is not None,
        terminal=terminal,
        hub_node=movement is not None and node_id is not None and names.nodes.get(node_id, ("", ""))[1] == "hub",
        node=TERMINAL if terminal else None if node_id is None else names.node(node_id),
        done_from=walked.done_from,
        runner=None if runner is None else names.runners.get(runner, runner),
        touched=any(rows.get(table) for table in FACT_TABLES),
        path=walked.nodes,
        choices=walked.choices,
        entered=tuple(_entered(minted, standing if epoch is None else epoch) for epoch in walked.epochs),
        work=tuple(
            sorted(
                (names.sources.get(str(row["source"]), str(row["source"])), str(row["ref"]))
                for row in rows.get("chunk_work_refs", ())
            )
        ),
        after=frozenset(
            names.chunks.get(str(row["prerequisite_chunk_id"]), str(row["prerequisite_chunk_id"]))
            for row in rows.get("chunk_dependencies", ())
            if row["released_at"] is None
        ),
        artifacts=tuple(
            _artifact(row, names) for row in sorted(rows.get("artifacts", ()), key=lambda row: int(str(row["seq"])))
        ),
        pause=None if pause is None else (str(pause["set_by"]), _at(pause, "set_at")),
        stop=None if stop is None else (str(stop["stopped_by"]), _at(stop, "stopped_at")),
        escalation=None
        if escalation is None
        else (
            None if escalation["cause"] is None else str(escalation["cause"]),
            None if escalation["detail"] is None else str(escalation["detail"]),
            _at(escalation, "recorded_at"),
        ),
        questions=_questions(rows),
        decided=decision is not None,
        imposer=None if imposer is None else names.runners.get(str(imposer), str(imposer)),
        bounces=tuple(
            sorted(
                ((str(row["cause"]), _at(row, "recorded_at")) for row in rows.get("chunk_bounces", ())),
                key=lambda b: b[1],
            )
        ),
        usage=tuple(
            _usage(row, names) for row in sorted(rows.get("usage_facts", ()), key=lambda row: int(str(row["id"])))
        ),
        environments=_environments(rows, route),
    )


def _environments(rows: Rows, route: Mapping[str, object] | None) -> tuple[str, ...]:
    if route is None:
        return ()
    held = [row for row in rows.get("route_environments", ()) if row["route_id"] == route["route_id"]]
    return tuple(str(row["environment_id"]) for row in sorted(held, key=lambda row: int(str(row["id"]))))


def _cost(value: object) -> float | None:
    return None if value is None else float(str(value))


def _usage(row: Mapping[str, object], names: Names) -> HeldUsage:
    return HeldUsage(
        str(row["kind"]),
        names.node(str(row["node_id"])),
        str(row["model"]),
        int(str(row["input_tokens"])),
        int(str(row["output_tokens"])),
        int(str(row["cache_read_tokens"])),
        int(str(row["cache_create_tokens"])),
        _cost(row["cost_usd"]),
        _cost(row["estimated_cost_usd"]),
    )


def _entered(minted: Mapping[int, datetime], epoch: int | None) -> datetime | None:
    """When the lease of ``epoch`` was minted, ``None`` for no epoch."""
    return None if epoch is None else minted.get(epoch)


def _artifact(row: Mapping[str, object], names: Names) -> HeldArtifact:
    kind = str(row.get("kind") or "asset")
    data = str(row["data"])
    node_id = row.get("node_id")
    return HeldArtifact(
        str(row["name"]),
        str(row["node_name"]),
        git_commit_branch(data) if kind == GIT_COMMIT else data,
        kind,
        node_id is not None and names.nodes.get(str(node_id), ("", ""))[1] == "hub",
    )
