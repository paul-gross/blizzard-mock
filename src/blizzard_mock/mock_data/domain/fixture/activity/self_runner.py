"""The env's own runner: what ``self`` resolves to, and what each ``self`` chunk leaves in its store and session files.

A mirrored chunk holds one lease, at its newest visit to a runner node, in a dormant shape the runner's loop leaves
alone. Every id is derived from the chunk's and every time from the ledger's, so a retry rebuilds the same mirror.
"""

import json
import random
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol, cast

from blizzard_mock.claude_session import (
    assistant_message,
    record_line,
    text_block,
    tool_result_block,
    tool_use_block,
    user_message,
)
from blizzard_mock.clock import FixedClock
from blizzard_mock.harness_identity import CLAUDE_CODE_HARNESS_ID

from ...facts import FactRow
from ...runner.ask_seed import compose_ask_park
from ...runner.env_binding_seed import compose_binding_release, compose_env_binding
from ...runner.lease_seed import ESCALATED, PARKED, RELEASED, TRANSITIONED, compose_lease, compose_lease_closure
from ...runner.local_pause_seed import compose_local_pause
from ...runner.outbound_fact_seed import RUNNER_LOCALLY_PAUSED, compose_outbound_fact
from ...runner.pause_park_seed import compose_pause_park
from ...runner.takeover_seed import compose_takeover
from ...runner.transcript_segment_seed import compose_final_marker, compose_transcript_segment
from ..application import Difference, Intention
from ..fillers.transcript import ExpandedTranscript, Subagent
from ..graph_structure import GraphNode, GraphStructure
from ..models import (
    Chunk,
    Delivering,
    Done,
    NeedsHuman,
    Paused,
    Ready,
    Running,
    Stopped,
    WaitingOnHuman,
)
from ..persistence import LedgerEntry
from ..time import is_relative, resolve_fixture_instant
from .delivery import place_bounces
from .timeline import HUB, Timeline, Visit, build_timeline, claimed_shape

#: The reserved runner key naming the env's own runner.
SELF = "self"
#: The ledger store of a chunk's mirror, whose ``minted_id`` is the mirrored lease's.
RUNNER_STORE = "runner"

_MODEL = "claude-mock-fixture"
_PAUSED_BY = "mock-data"
_NORMALIZER_VERSION = "mock-1"
_RETRIES_MAX = 3
#: The actions of an intention that writes something a runner could claim or read.
_WRITING = frozenset({"create", "adopt-write", "adopt-default", "edit", "recover", "mirror"})


class SelfRunnerUnavailable(ValueError):
    """The env has no runner ``self`` can name."""


@dataclass(frozen=True)
class SelfIdentity:
    """The env's runner as it is configured: its id, project bindings and transcripts root."""

    runner_id: str
    #: Keyed by the project as the binding names it: its id or its slug.
    workspaces: Mapping[str, str]
    transcripts_root: str


@dataclass(frozen=True)
class SelfRegistration:
    """What the target tenant's registration row says of the runner."""

    registered: bool
    project_ids: frozenset[str]
    gates: frozenset[str]


@dataclass(frozen=True)
class SelfFacts:
    """What the env and the target tenant hold of the runner ``self`` names."""

    identity: SelfIdentity | None = None
    #: Why the env has no identity to give.
    unavailable: str | None = None
    #: ``None`` when the tenant holds no row for the runner.
    registration: SelfRegistration | None = None
    #: The tenant's project ids by slug.
    project_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    #: Why session files cannot be written, when a chunk declares a transcript and they cannot.
    transcripts_refusal: str | None = None


@dataclass(frozen=True)
class SelfRunner:
    """What ``self`` resolves to in the target tenant."""

    runner_id: str
    #: The workspace of each served project, by slug; a served project bound to none has no entry.
    workspaces: Mapping[str, str]
    #: The slugs of the projects it serves, and the nodes it imposes a gate at.
    projects: frozenset[str]
    gates: frozenset[str] = frozenset()
    transcripts_refusal: str | None = None


def resolve_self(facts: SelfFacts) -> SelfRunner:
    """The runner ``self`` names. Raises :class:`SelfRunnerUnavailable` saying why it names none."""
    identity, registration = facts.identity, facts.registration
    if identity is None:
        raise SelfRunnerUnavailable(facts.unavailable or "the env has no runner for self to name")
    if registration is None:
        raise SelfRunnerUnavailable(f"the env's runner {identity.runner_id} is not a runner of this tenant")
    if not registration.registered:
        raise SelfRunnerUnavailable(f"the env's runner {identity.runner_id} has not registered with the hub yet")
    served = {slug: found for slug, found in facts.project_ids.items() if found in registration.project_ids}
    workspaces = {
        slug: workspace
        for slug, found in served.items()
        if (workspace := identity.workspaces.get(slug) or identity.workspaces.get(found))
    }
    return SelfRunner(identity.runner_id, workspaces, frozenset(served), registration.gates, facts.transcripts_refusal)


@dataclass(frozen=True)
class SessionFiles:
    """A session's main file and its subagent sidecar files, keyed by agent id."""

    main: str
    sidecars: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class HeldMirror:
    """What the runner store and the session files hold of one mirrored lease."""

    takeover_at: datetime | None = None
    #: Whether the lease has a transcript segment, and whether that segment is finalized.
    segment: bool = False
    finalized: bool = False
    #: The session's files, ``None`` when its main file is missing.
    session: SessionFiles | None = None


class SelfRunnerReader(Protocol):
    def identity(self) -> SelfIdentity:
        """Raises :class:`SelfRunnerUnavailable` when the env has no readable host file, runner id or runner store."""
        ...

    def transcripts_refusal(self) -> str | None:
        """Why the runner's transcripts root is no place to write session files, if it is not."""
        ...

    def paused(self) -> bool:
        """Whether the runner's newest local pause fact is engaged."""
        ...

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        """What is held of each lease id the store has, given with its chunk's session id; one query per table and
        batch of keys."""
        ...

    def validate_rows(self, rows: Sequence[FactRow]) -> None:
        """Refuse a runner store whose shape would not take ``rows``."""
        ...


class SelfRunnerWriter(Protocol):
    def write(self, rows: Sequence[FactRow]) -> None: ...

    def write_session(self, session_id: str, files: SessionFiles) -> None:
        """Write each of the session's files whole, replacing any, so a reader never sees part of one; the
        sidecars before the main file that links them."""
        ...


@dataclass(frozen=True)
class OpenQuestion:
    question_id: str
    text: str
    options: Sequence[str]
    asked_at: datetime


@dataclass(frozen=True)
class MirrorPlan:
    """The mirror one chunk's intention owes. ``write`` says how much of it the env lacks: all of it, its session
    file, or only its ledger acknowledgement."""

    chunk: Chunk
    graph: str
    project: str
    runner: SelfRunner
    transcript: ExpandedTranscript | None
    write: Literal["rows", "session", "ledger"] = "rows"
    #: The ledger instant the mirror's times derive from; ``None`` for a chunk this apply records.
    created_at: str | None = None
    #: The open questions of a chunk the env holds; ``None`` for one this apply writes, read from its rows.
    questions: Sequence[OpenQuestion] | None = None


@dataclass(frozen=True)
class MirrorSource:
    """One chunk's declaration and the ids its mirror names."""

    chunk: Chunk
    chunk_id: str
    graph: GraphStructure
    project_id: str
    workspace: str
    #: The instant the chunk's relative times are read against.
    anchor: datetime
    questions: Sequence[OpenQuestion] = ()
    transcript: ExpandedTranscript | None = None


@dataclass(frozen=True)
class Mirror:
    lease_id: str
    session_id: str
    rows: Sequence[FactRow]
    #: The session's files, for a chunk that declares a transcript.
    session: SessionFiles | None


def _with(row: FactRow, **columns: object) -> FactRow:
    return FactRow(row.table, {**row.values, **columns})


def imposed_by(chunk: Chunk) -> str | None:
    """The runner imposing the gate a chunk waits at, if one does."""
    if isinstance(chunk, WaitingOnHuman) and chunk.decision is not None:
        return chunk.decision.imposed_by
    return None


def self_only_fields(chunk: Chunk) -> tuple[str, ...]:
    """The fields the chunk sets that only the env's own runner serves."""
    takeover = chunk.takeover if isinstance(chunk, NeedsHuman) else None
    declared = {"transcript": chunk.transcript, "takeover": takeover}
    return tuple(name for name, value in declared.items() if value is not None)


def names_self(chunk: Chunk) -> bool:
    return SELF in (chunk.runner, imposed_by(chunk))


def needs_brake(intentions: Sequence[Intention]) -> bool:
    """Whether an apply names ``self`` and has a hub-store or mirror write to make."""
    chunks = (cast(Chunk, item.context["record"]) for item in intentions if item.kind == "chunk")
    # An event naming ``self`` carries the runner it resolved to.
    events = (item for item in intentions if item.kind == "event" and item.context.get("self") is not None)
    if not any(names_self(chunk) for chunk in chunks) and next(events, None) is None:
        return False
    return any(
        item.action in _WRITING or ((plan := _mirror_of(item)) is not None and plan.write == "rows")
        for item in intentions
    )


def _mirror_of(item: Intention) -> MirrorPlan | None:
    plan = item.context.get("mirror")
    return plan if isinstance(plan, MirrorPlan) else None


def brake_rows(at: datetime) -> list[FactRow]:
    """The engaged brake and its unacknowledged report, one write as the runner's own pause makes them."""
    report = compose_outbound_fact(
        kind=RUNNER_LOCALLY_PAUSED,
        chunk_id=None,
        lease_id=None,
        payload={"by": _PAUSED_BY, "at": at.astimezone(UTC).isoformat()},
        created_at=at,
    )
    return [compose_local_pause(set_at=at, set_by=_PAUSED_BY), report]


def session_id_of(chunk_id: str) -> str:
    """The chunk's session id, which names its session file."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"blizzard-mock/fixture/{chunk_id}"))


def mirrored_visit(timeline: Timeline) -> Visit | None:
    """The newest visit to a runner node, which a mirror's lease is for."""
    return next((visit for visit in reversed(timeline.visits) if visit.owner != HUB), None)


def _workdir(chunk_id: str) -> str:
    return f"/mock/workdir/{chunk_id}"


def _agent_id(chunk_id: str, index: int) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{chunk_id}/{index}/agent").hex[:17]


def _sidecar(subagent: Subagent, *, agent_id: str, session_id: str, cwd: str, spawned: datetime) -> str:
    """A subagent's sidecar file, its records a millisecond apart after the spawning call."""
    marks = {"isSidechain": True, "agentId": agent_id}
    return "".join(
        record_line(
            turn.role,
            user_message(turn.text)
            if turn.role == "user"
            else assistant_message([text_block(turn.text)], model=_MODEL),
            session_id=session_id,
            cwd=cwd,
            at=spawned + timedelta(milliseconds=position + 1),
            extra=marks,
        )
        for position, turn in enumerate(subagent.turns)
    )


def session_content(transcript: ExpandedTranscript, *, chunk_id: str, at: datetime) -> SessionFiles:
    """The session files of a transcript whose last record is dated ``at``, a second between records; a turn's
    subagent is a sidecar linked by its call's ``toolUseResult.agentId``."""
    session_id, cwd = session_id_of(chunk_id), _workdir(chunk_id)
    records: list[tuple[str, dict[str, object], dict[str, object] | None]] = []
    spawns: list[tuple[int, str, Subagent]] = []
    for index, turn in enumerate(transcript.turns):
        if turn.role == "user":
            records.append(("user", user_message(turn.text), None))
            continue
        records.append(("assistant", assistant_message([text_block(turn.text)], model=_MODEL), None))
        if turn.tool_call is None:
            continue
        tool_id = f"toolu_{uuid.uuid5(uuid.NAMESPACE_URL, f'{chunk_id}/{index}').hex}"
        call = tool_use_block(tool_id, turn.tool_call.name, turn.tool_call.arguments)
        records.append(("assistant", assistant_message([call], model=_MODEL), None))
        linked: dict[str, object] | None = None
        if turn.subagent is not None:
            agent_id = _agent_id(chunk_id, index)
            spawns.append((len(records) - 1, agent_id, turn.subagent))
            linked = {"toolUseResult": {"agentId": agent_id}}
        if turn.tool_result is not None:
            records.append(("user", user_message([tool_result_block(tool_id, turn.tool_result.content)]), linked))

    def dated(position: int) -> datetime:
        return at.astimezone(UTC) - timedelta(seconds=len(records) - 1 - position)

    main = "".join(
        record_line(kind, message, session_id=session_id, cwd=cwd, at=dated(position), extra=extra)
        for position, (kind, message, extra) in enumerate(records)
    )
    sidecars = {
        agent_id: _sidecar(subagent, agent_id=agent_id, session_id=session_id, cwd=cwd, spawned=dated(position))
        for position, agent_id, subagent in spawns
    }
    return SessionFiles(main, sidecars)


def session_lost(held: SessionFiles | None, expected: SessionFiles) -> bool:
    """Whether a session's main file or any of its declared sidecars is missing, to be written again."""
    return held is None or not expected.sidecars.keys() <= held.sidecars.keys()


def compose_mirror(source: MirrorSource) -> Mirror | None:
    """The rows and session file of one chunk's mirror, ``None`` for a chunk with no visit at a runner node."""
    chunk, chunk_id = source.chunk, source.chunk_id
    timeline = build_timeline(claimed_shape(chunk, source.graph), source.graph, source.anchor, None)
    # The hub's rows take their epochs after bounce placement; a lease at any other epoch is superseded.
    timeline, _ = place_bounces(chunk, source.graph, timeline)
    visit = mirrored_visit(timeline)
    if visit is None:
        return None
    entered = visit.entered.astimezone(UTC)
    session_id = session_id_of(chunk_id)
    workdir = _workdir(chunk_id)
    environment_id = f"fixture-{chunk_id}"
    lease = compose_lease(
        chunk_id=chunk_id,
        epoch=visit.epoch,
        graph_id=source.graph.graph_id,
        node_id=visit.node.node_id,
        node_name=visit.node.name,
        retries_max=_RETRIES_MAX,
        created_at=entered,
        clock=FixedClock(entered),
        rng=random.Random(f"{chunk_id}/runner-lease"),
        session_id=session_id,
    )
    rows = list(lease.rows)
    binding = compose_env_binding(chunk_id=chunk_id, environment_id=environment_id, workdir=workdir, bound_at=entered)
    rows.append(_with(binding, workspace_id=source.workspace, project_id=source.project_id))

    def close(reason: str, at: datetime, cause: str | None = None) -> FactRow:
        closure = compose_lease_closure(
            lease_id=lease.lease_id,
            chunk_id=chunk_id,
            node_id=visit.node.node_id,
            reason=reason,
            closed_at=at.astimezone(UTC),
        )
        return _with(closure, escalation_cause=cause)

    def release(reason: str, at: datetime) -> None:
        rows.append(close(reason, at))
        rows.append(
            compose_binding_release(
                chunk_id=chunk_id,
                environment_id=environment_id,
                released_at=at.astimezone(UTC),
                lease_epoch_floor=visit.epoch,
            )
        )

    if isinstance(chunk, WaitingOnHuman):
        if chunk.decision is not None:
            rows.append(close(PARKED, entered))
        for question in source.questions:
            rows += compose_ask_park(
                lease_id=lease.lease_id,
                chunk_id=chunk_id,
                question_id=question.question_id,
                question=question.text,
                options=question.options,
                session_id=session_id,
                asked_at=question.asked_at.astimezone(UTC),
                parked_at=question.asked_at.astimezone(UTC),
            ).rows
    elif isinstance(chunk, NeedsHuman):
        escalated = timeline.resolve(chunk.escalation.at)
        rows.append(close(ESCALATED, escalated, chunk.escalation.cause))
        if chunk.takeover is not None:
            opened = timeline.resolve(chunk.takeover.at).astimezone(UTC)
            takeover = compose_takeover(
                chunk_id=chunk_id,
                lease_id=lease.lease_id,
                session_id=session_id,
                workdir=workdir,
                fence_epoch=None,
                opened_at=opened,
                clock=FixedClock(opened),
                rng=random.Random(f"{chunk_id}/takeover"),
            )
            rows.append(_with(takeover, hold_epoch=visit.epoch))
    elif isinstance(chunk, Running | Paused):
        # With no worker to reap, only a pause park keeps the open lease through a tick.
        rows.append(compose_pause_park(lease_id=lease.lease_id, chunk_id=chunk_id, parked_at=entered))
    elif isinstance(chunk, Delivering):
        # The runner keeps the binding while the hub delivers, to re-enter a node the delivery sends the chunk back to.
        rows.append(close(TRANSITIONED, visit.exit.at if visit.exit is not None else entered))
    elif isinstance(chunk, Done):
        release(TRANSITIONED, visit.exit.at if visit.exit is not None else entered)
    elif isinstance(chunk, Stopped):
        release(RELEASED, timeline.resolve(chunk.stopped.at))
    else:
        release(RELEASED, entered)

    content = None
    if source.transcript is not None:
        content = session_content(source.transcript, chunk_id=chunk_id, at=source.anchor)
        finalized = source.anchor.astimezone(UTC) if source.transcript.finalized else None
        segment = compose_transcript_segment(
            chunk_id=chunk_id,
            node_id=visit.node.node_id,
            epoch=visit.epoch,
            generation=1,
            lease_id=lease.lease_id,
            session_id=session_id,
            harness_id=CLAUDE_CODE_HARNESS_ID,
            normalizer_version=_NORMALIZER_VERSION,
            clock=FixedClock(entered),
            rng=random.Random(f"{chunk_id}/segment"),
            finalized_at=finalized,
            stamped_at=entered,
        )
        rows.append(segment)
        if finalized is not None:
            rows.append(compose_final_marker(segment, created_at=finalized, acked_at=finalized))
    return Mirror(lease.lease_id, session_id, rows, content)


def mirror_differences(plan: MirrorPlan, held: HeldMirror, *, chunk_id: str, anchor: datetime) -> list[Difference]:
    """A held mirror against its declaration. A lost session file differs from nothing: it is written again."""
    chunk = plan.chunk
    found: list[Difference] = []

    def differ(field: str, env: object, fixture: object) -> None:
        if env != fixture:
            found.append(Difference("chunk", chunk.key, field, env, fixture))

    transcript = plan.transcript
    if transcript is None:
        if "transcript" in chunk.model_fields_set:
            differ("transcript", "a transcript" if held.segment else None, None)
    else:
        if not held.segment:
            differ("transcript", None, "a transcript")
        else:
            differ("transcript.finalized", held.finalized, transcript.finalized)
            expected = session_content(transcript, chunk_id=chunk_id, at=anchor)
            held_files = held.session
            if held_files is not None and (
                held_files.main != expected.main
                or any(expected.sidecars.get(agent) != content for agent, content in held_files.sidecars.items())
            ):
                found.append(Difference("chunk", chunk.key, "transcript", _records(held_files), _records(expected)))
    if isinstance(chunk, NeedsHuman) and (chunk.takeover is not None or "takeover" in chunk.model_fields_set):
        differ("takeover", held.takeover_at is not None, chunk.takeover is not None)
        opened, declared = held.takeover_at, chunk.takeover
        if (
            declared is not None
            and opened is not None
            and not is_relative(declared.at)
            and opened != resolve_fixture_instant(declared.at, opened)
        ):
            found.append(Difference("chunk", chunk.key, "takeover.at", opened.isoformat(), declared.at))
    return found


def _records(files: SessionFiles) -> str:
    subagents = f", {len(files.sidecars)} subagents" if files.sidecars else ""
    return f"{len(files.main.splitlines())} records{subagents}"


@dataclass(frozen=True)
class MirrorBatch:
    """The apply's mirrors as one runner-store write, its ledger rows, and the session files it needs first."""

    rows: Sequence[FactRow]
    entries: Sequence[LedgerEntry]
    sessions: Mapping[str, SessionFiles]


@dataclass(frozen=True)
class MirrorInputs:
    """What the write phase knows for composing mirrors: the hub batch just written, the tenant's ledger, and the
    graphs and ids read after ``config apply``."""

    tenant: str
    instant: datetime
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry]
    hub_rows: Sequence[FactRow]
    hub_entries: Sequence[LedgerEntry]
    graphs: Mapping[str, GraphStructure]
    hub_ids: Mapping[tuple[str, str], str]


def _asked(rows: Sequence[FactRow], chunk_id: str) -> list[OpenQuestion]:
    answered = {str(row.values["question_id"]) for row in rows if row.table == "question_answers"}
    found: list[OpenQuestion] = []
    for row in rows:
        values = row.values
        if row.table == "questions" and values["chunk_id"] == chunk_id and values["question_id"] not in answered:
            asked = values["asked_at"]
            assert isinstance(asked, datetime)
            found.append(
                OpenQuestion(
                    str(values["question_id"]), str(values["question"]), decode_options(values["options"]), asked
                )
            )
    return found


def decode_options(value: object) -> list[str]:
    """A question row's options, stored as a JSON list."""
    return [str(option) for option in json.loads(str(value or "[]"))]


def compose_mirrors(intentions: Sequence[Intention], inputs: MirrorInputs) -> MirrorBatch:
    """Every mirror the plan owes, as one batch."""
    rows: list[FactRow] = []
    entries: list[LedgerEntry] = []
    sessions: dict[str, SessionFiles] = {}
    recorded = {entry.key: entry for entry in inputs.hub_entries if entry.kind == "chunk"}
    for item in intentions:
        plan = _mirror_of(item)
        if plan is None:
            continue
        hub = recorded.get(item.key)
        chunk_id = str(hub.minted_id if hub is not None else item.context["id"])
        created_at = plan.created_at or (hub.created_at if hub is not None else inputs.instant.isoformat())
        graph = inputs.graphs.get(plan.graph)
        if graph is None:
            raise ValueError(f"the hub holds no graph {plan.graph}")
        project_id = inputs.hub_ids.get(("project", plan.project))
        if project_id is None:
            raise ValueError(f"the hub holds no project {plan.project}")
        source = MirrorSource(
            plan.chunk,
            chunk_id,
            graph,
            project_id,
            plan.runner.workspaces[plan.project],
            datetime.fromisoformat(created_at),
            plan.questions if plan.questions is not None else _asked(inputs.hub_rows, chunk_id),
            plan.transcript,
        )
        mirror = compose_mirror(source)
        if mirror is None:
            continue
        previous = inputs.ledger.get((inputs.tenant, "chunk", item.key, RUNNER_STORE))
        entry = LedgerEntry(
            inputs.tenant, "chunk", item.key, RUNNER_STORE, mirror.lease_id, None, "pending", created_at
        )
        if plan.write == "ledger" and previous is not None:
            entry = replace(previous, state="pending")
        entries.append(entry)
        if plan.write == "rows":
            rows += mirror.rows
        if plan.write != "ledger" and mirror.session is not None:
            sessions[mirror.session_id] = mirror.session
    return MirrorBatch(rows, entries, sessions)


#: An escalated chunk under a takeover, an asking one, a running one and a released one: between them, every table.
_SAMPLE: dict[str, object] = {"key": "sample", "work": ["sample"], "node": "sample", "runner": SELF}
_SAMPLES: tuple[Chunk, ...] = (
    NeedsHuman.model_validate(
        _SAMPLE
        | {
            "status": "needs_human",
            "escalation": {"cause": "spend-cap", "at": "-1h"},
            "takeover": {"by": "sample", "at": "-1h"},
        }
    ),
    WaitingOnHuman.model_validate(_SAMPLE | {"status": "waiting_on_human", "questions": [{"text": "sample"}]}),
    Running.model_validate(_SAMPLE | {"status": "running"}),
    Ready.model_validate(_SAMPLE | {"status": "ready"}),
)


def sample_rows(at: datetime) -> list[FactRow]:
    """A row of every runner table an apply can write, with the columns it writes, for the plan's shape check: the
    brake, and the mirror of each of :data:`_SAMPLES`."""
    chunk = "ch_sample"
    node = GraphNode("nd_sample", "sample", "runner", "agent", ())
    graph = GraphStructure("gr_sample", "sample", "nd_sample", (node,), ())
    source = MirrorSource(
        chunk=_SAMPLES[0],
        chunk_id=chunk,
        graph=graph,
        project_id="pj_sample",
        workspace="sample",
        anchor=at,
        questions=(OpenQuestion("qn_sample", "sample", (), at),),
        transcript=ExpandedTranscript(turns=[], finalized=True),
    )
    rows = brake_rows(at)
    for sample in _SAMPLES:
        mirror = compose_mirror(replace(source, chunk=sample))
        assert mirror is not None
        rows += mirror.rows
    return rows
