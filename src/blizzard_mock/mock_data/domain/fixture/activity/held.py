"""A chunk the env already holds, as its facts leave it: the status, node, and runner the hub would derive.

The derivation mirrors the hub's precedence for the fact families a fixture writes. A chunk with a fact family it never
writes, or any fact at all, counts as touched: a person or the hub has moved it since it was minted.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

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
    "decisions",
    "chunk_pause_facts",
    "route_created",
    "artifacts",
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class HeldChunk:
    """What a held chunk's facts say. ``node_id`` is the newest movement's target, ``None`` before any; ``runner`` the
    live route's runner, else the newest runner-owned epoch's owner, as a fixture key where the ledger knows one."""

    chunk_id: str
    graph_id: str
    project_id: str
    urgency_id: str
    promoted: bool
    stopped: bool
    completed: bool
    paused: bool
    escalated: bool
    asking: bool
    gated: bool
    live_route: bool
    node_id: str | None
    runner: str | None
    touched: bool


def derive_status(held: HeldChunk, *, hub_node: bool) -> str:
    """The status the hub derives, first match winning; ``hub_node`` tells whether the newest movement entered a node
    the hub executes."""
    if held.stopped and not held.completed:
        return "stopped"
    if held.completed or held.node_id == TERMINAL:
        return "done"
    if held.escalated:
        return "needs_human"
    if held.asking or held.gated:
        return "waiting_on_human"
    if held.paused:
        return "paused"
    if not held.promoted and not held.live_route:
        return "not_ready"
    if hub_node:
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


def _movement(rows: Rows) -> str | None:
    moves = [
        (_at(row, "recorded_at"), int(str(row["epoch"])), str(row["to_node_id"])) for row in rows.get("transitions", ())
    ]
    moves += [
        (_at(row, "recorded_at"), int(str(row["epoch"])), str(row["to_node_id"]))
        for row in rows.get("chunk_restarts", ())
    ]
    return max(moves)[2] if moves else None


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


def _paused(rows: Rows) -> bool:
    facts = sorted(rows.get("chunk_pause_facts", ()), key=lambda row: _at(row, "set_at"))
    return bool(facts) and bool(facts[-1]["paused"])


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


def held_chunk(
    chunk: Mapping[str, object],
    rows: Rows,
    *,
    runner_keys: Mapping[str, str],
    answered: frozenset[str] = frozenset(),
    resolved: frozenset[str] = frozenset(),
) -> HeldChunk:
    """The :class:`HeldChunk` of one ``chunks`` row and its fact rows by table; ``answered`` and ``resolved`` hold
    the ids of its questions and decisions that carry an answer or a resolution."""
    route = _live_route(rows)
    runner = _runner(rows, route)
    ended = _ended(rows)
    stopped = bool(rows.get("chunk_stopped"))
    return HeldChunk(
        chunk_id=str(chunk["chunk_id"]),
        graph_id=str(chunk["graph_id"]),
        project_id=str(chunk["project_id"]),
        urgency_id=str(chunk["urgency_id"]),
        promoted=_promoted(rows),
        stopped=stopped,
        completed=bool(rows.get("chunk_completed")),
        paused=_paused(rows),
        escalated=_escalated(rows, ended),
        asking=any(str(row["question_id"]) not in answered for row in rows.get("questions", ())),
        gated=any(str(row["decision_id"]) not in resolved for row in rows.get("decisions", ())),
        live_route=route is not None,
        node_id=_movement(rows),
        runner=None if runner is None else runner_keys.get(runner, runner),
        touched=any(rows.get(table) for table in FACT_TABLES),
    )
