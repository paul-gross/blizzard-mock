"""``self`` in the activity kind: its refusals at their line, the mirror each status leaves, how a held mirror is
compared and repaired, and the one write that carries every mirror."""

import json
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from blizzard_mock.harness.facades._transcript import ClaudeTranscriptWriter
from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.activity import ActivityHandler, ActivityRecords, HeldRunner, References
from blizzard_mock.mock_data.domain.fixture.activity.held import HeldChunk, HeldQuestion
from blizzard_mock.mock_data.domain.fixture.activity.self_runner import (
    HeldMirror,
    MirrorBatch,
    MirrorInputs,
    MirrorPlan,
    SelfIdentity,
    SelfRunner,
    SelfRunnerUnavailable,
    compose_mirrors,
    needs_brake,
    session_content,
    session_id_of,
)
from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    Intention,
    plan_application,
    validate_application,
)
from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry, ReadFixtureStore, StoreBatch
from blizzard_mock.mock_data.domain.runner.env_binding_seed import compose_env_binding
from blizzard_mock.mock_data.internal.fixture_activity import StoreActivityReader
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_persistence import write_fixture_batch
from blizzard_mock.mock_data.internal.fixture_self_runner import EnvSelfRunner
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore
from tests.support.round_trips import SQLObserver
from tests.support.runner_store import RUNNER, runner_store, table_rows
from tests.test_fixture_activity import NOW, Reader, document, fixture, line_of, world
from tests.test_fixture_activity_records import GRAPH, inputs

CREATED = NOW.isoformat()
SERVED = SelfRunner(RUNNER, {"default": "workspace-local"})
TRANSCRIPT = "transcript: {generate: {turns: 4, tool_use: 1.0}, then: [{role: assistant, text: The end.}]}"
ESCALATED = "status: needs_human, node: build, runner: self, escalation: {cause: spend-cap, at: -1h}"
ASKING = "status: waiting_on_human, node: build, runner: self, questions: [{text: 'Which?', options: [a, b]}]"
RUNNING = "status: running, node: build, runner: self"


class Runner:
    """The env runner's store as a plan reads it."""

    def __init__(self, held: Mapping[str, HeldMirror] | None = None) -> None:
        self.held = held or {}
        self.asked: list[Mapping[str, str]] = []
        self.validated: list[Sequence[FactRow]] = []

    def identity(self) -> SelfIdentity:
        return SelfIdentity(RUNNER, {"default": "workspace-local"})

    def transcripts_refusal(self) -> str | None:
        return None

    def paused(self) -> bool:
        return False

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        self.asked.append(dict(leases))
        return self.held

    def validate_rows(self, rows: Sequence[FactRow]) -> None:
        self.validated.append(rows)


def self_world(**changes: Any) -> Any:
    runners = {"self": HeldRunner(frozenset({"default"}), frozenset({"build"}))}
    runners["box"] = HeldRunner(frozenset({"default"}), frozenset())
    return world(**{"self_runner": SERVED, "runners": runners, **changes})


def chunks(*bodies: str) -> str:
    return fixture("".join(f"  - {{key: c{n}, work: [i{n}], {body}}}\n" for n, body in enumerate(bodies, start=1)))


def plan(text: str, reader: Reader | None = None, runner: Runner | None = None, **changes: Any) -> ApplicationPlan:
    handler = ActivityHandler(reader or Reader(self_world(**changes)), self_runner=runner or Runner())
    return plan_application([document(text)], {"activity": handler})


def mirrors(planned: ApplicationPlan, ledger: Mapping[Any, LedgerEntry] | None = None) -> MirrorBatch:
    state = inputs()
    count = len(planned.intentions)
    ids = {**state.identities, **{("chunk", f"c{n}"): f"ch_c{n}" for n in range(1, count + 1)}}
    state = replace(state, identities=ids, token_hashes={("chunk", f"c{n}"): "h" for n in range(1, count + 1)})
    hub = ActivityRecords().compose(planned.intentions, ledger or {}, state)
    return compose_mirrors(
        planned.intentions,
        MirrorInputs("t", NOW, ledger or {}, hub.rows, hub.entries, {"review-gated": GRAPH}, state.hub_ids),
    )


def of(batch: MirrorBatch, table: str) -> list[Mapping[str, object]]:
    return [row.values for row in batch.rows if row.table == table]


@pytest.mark.parametrize("field", [TRANSCRIPT, "takeover: {by: dana, at: -1m}"])
def test_a_transcript_or_takeover_off_self_is_refused_at_its_line_before_any_read(field: str) -> None:
    text = fixture(
        "  - key: c\n    work: [i1]\n    status: needs_human\n    node: build\n    runner: box\n"
        f"    escalation: {{cause: spend-cap, at: -1h}}\n    {field}\n"
    )
    name = field.split(":")[0]
    reader = Reader(world())
    with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:{line_of(text, field)}: {name} is accepted only"):
        validate_application([document(text)], {"activity": ActivityHandler(reader)})
    assert reader.calls == 0


@pytest.mark.parametrize(
    ("body", "changes", "match"),
    [
        (RUNNING, {"known": False, "self_runner": None}, "a tenant this apply would create"),
        (RUNNING, {"self_runner": None, "self_refusal": "self names no runner: no host"}, "self names no runner"),
        (RUNNING, {"self_runner": None, "self_refusal": "has not registered with the hub yet"}, "not registered"),
        (f"project: other, {RUNNING}", {}, "runner self does not serve project other"),
        (RUNNING, {"self_runner": SelfRunner(RUNNER, {})}, "binds no workspace for project default"),
        (
            f"{RUNNING}, {TRANSCRIPT}",
            {"self_runner": replace(SERVED, transcripts_refusal="transcripts_root is not inside the scratch root")},
            "transcripts_root is not inside",
        ),
        (f"status: done, runner: self, {TRANSCRIPT}", {}, "no visit at a runner node"),
    ],
)
def test_each_self_refusal_names_its_file_and_line(body: str, changes: dict[str, Any], match: str) -> None:
    with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:\d+: .*{match}"):
        plan(chunks(body), **changes)


def test_the_runner_store_shape_is_checked_in_the_plan_only_when_a_chunk_names_self() -> None:
    named, unnamed = Runner(), Runner()
    plan(chunks(RUNNING), runner=named)
    plan(chunks("status: ready"), runner=unnamed)
    assert named.validated and not unnamed.validated


@pytest.mark.parametrize(
    ("body", "closure", "released", "parks"),
    [
        (ASKING, None, False, {"asks", "park_facts"}),
        ("status: waiting_on_human, node: signoff, runner: self, decision: {}", "parked", False, set[str]()),
        (ESCALATED, "escalated", False, set[str]()),
        (RUNNING, None, False, {"pause_parks"}),
        ("status: paused, node: build, runner: self, paused: {at: -1h, by: dana}", None, False, {"pause_parks"}),
        (
            "status: done, runner: self, history: [{node: build, at: -3h}, {node: signoff, at: -2h}, "
            "{node: deliver, at: -1h}]",
            "transitioned",
            True,
            set[str](),
        ),
        (
            "status: stopped, node: build, runner: self, stopped: {at: -1h, by: dana}",
            "released",
            True,
            set[str](),
        ),
        ("status: ready, node: build, runner: self", "released", True, set[str]()),
        ("status: not_ready, node: build, runner: self", "released", True, set[str]()),
    ],
)
def test_each_status_leaves_its_dormant_shape(body: str, closure: str | None, released: bool, parks: set[str]) -> None:
    batch = mirrors(plan(chunks(body)))
    tables = {row.table for row in batch.rows}
    assert {row["reason"] for row in of(batch, "lease_closures")} == ({closure} if closure else set())
    assert ("binding_releases" in tables) is released
    assert tables & {"asks", "park_facts", "pause_parks", "takeovers"} == parks
    [lease], [binding] = of(batch, "leases"), of(batch, "env_bindings")
    assert lease["session_id"] == session_id_of("ch_c1")
    assert (binding["workspace_id"], binding["project_id"], binding["environment_id"]) == (
        "workspace-local",
        "pj",
        "fixture-ch_c1",
    )
    [entry] = batch.entries
    assert (entry.kind, entry.key, entry.store, entry.minted_id) == ("chunk", "c1", "runner", lease["lease_id"])


def test_a_lease_is_at_the_newest_runner_visit_and_an_open_ask_keeps_the_hubs_question_id() -> None:
    body = (
        "status: waiting_on_human, node: signoff, runner: self, history: [{node: build, at: -3h}], "
        "questions: [{text: 'Done?', answer: {text: Shipped, by: dana, at: -10m}}, {text: 'Which?'}]"
    )
    planned = plan(chunks(body))
    state = replace(inputs(), token_hashes={("chunk", "c1"): "h"}, identities={("chunk", "c1"): "ch_c1"})
    hub = ActivityRecords().compose(planned.intentions, {}, state)
    batch = compose_mirrors(
        planned.intentions,
        MirrorInputs("t", NOW, {}, hub.rows, hub.entries, {"review-gated": GRAPH}, state.hub_ids),
    )
    [lease], [context], [ask] = of(batch, "leases"), of(batch, "lease_context"), of(batch, "asks")
    assert (lease["epoch"], context["node_name"]) == (2, "signoff")
    [asked] = [row.values for row in hub.rows if row.table == "questions" and row.values["question"] == "Which?"]
    assert ask["question_id"] == asked["question_id"]
    [route] = [row.values for row in hub.rows if row.table == "route_created"]
    assert (route["runner_id"], route["workspace_id"]) == (RUNNER, "workspace-local")


def test_an_escalation_closes_with_its_cause_under_the_declared_takeover_and_a_final_transcript() -> None:
    body = f"{ESCALATED}, takeover: {{by: dana, at: -1m}}, {TRANSCRIPT.replace('then:', 'finalized: true, then:')}"
    batch = mirrors(plan(chunks(body)))
    [closure], [takeover] = of(batch, "lease_closures"), of(batch, "takeovers")
    assert (closure["escalation_cause"], takeover["opened_at"]) == ("spend-cap", NOW - timedelta(minutes=1))
    [segment], [marker] = of(batch, "transcript_segments"), of(batch, "transcript_outbound_buffer")
    assert segment["finalized_at"] == NOW and marker["acked_at"] == NOW
    [(session, content)] = batch.sessions.items()
    assert session == segment["session_id"]
    records = [json.loads(line) for line in content.splitlines()]
    assert {record["type"] for record in records} == {"user", "assistant"}
    contents = [cast(object, record["message"]["content"]) for record in records]
    kinds = [block["type"] for part in contents if isinstance(part, list) for block in cast(list[dict[str, str]], part)]
    assert "tool_use" in kinds and "tool_result" in kinds
    assert records[-1]["message"]["content"] == [{"type": "text", "text": "The end."}]


def test_composing_a_mirror_again_gives_the_same_rows_and_bytes() -> None:
    text = chunks(f"{ESCALATED}, takeover: {{by: dana, at: -1m}}, {TRANSCRIPT}")
    assert mirrors(plan(text)) == mirrors(plan(text))


def test_a_chunk_with_no_runner_visit_gets_no_mirror() -> None:
    batch = mirrors(plan(chunks("status: done, runner: self")))
    assert not batch.rows and not batch.entries


def test_the_brake_is_owed_only_by_an_apply_naming_self_with_something_to_write() -> None:
    assert needs_brake(plan(chunks(RUNNING)).intentions)
    assert not needs_brake(plan(chunks("status: ready")).intentions)
    context = {**plan(chunks(RUNNING)).intentions[0].context, "mirror": None}
    held = Intention("chunk", "c1", "unchanged", context=context)
    assert not needs_brake([held])


def held_chunk(**changes: Any) -> HeldChunk:
    defaults: dict[str, Any] = {
        "chunk_id": "ch_c1",
        "graph": "review-gated",
        "project": "default",
        "urgency": "standard",
        "promoted": True,
        "escalated": True,
        "live_route": True,
        "node": "build",
        "runner": "self",
        "path": ("build",),
        "choices": (None,),
        "entered": (NOW,),
        "work": (("gh", "1"),),
        "escalation": ("spend-cap", None, NOW - timedelta(hours=1)),
    }
    return HeldChunk(**{**defaults, **changes})


def ledger(store: str, minted: str, state: Literal["pending", "done"] = "done") -> LedgerEntry:
    return LedgerEntry("t", "chunk", "c1", store, minted, None, state, CREATED)


def rerun(
    body: str,
    held: HeldMirror | None,
    *,
    state: HeldChunk | None = None,
    entry: LedgerEntry | None = None,
) -> ApplicationPlan:
    entry = entry or ledger("runner", "lease_1")
    reader = Reader(self_world(chunks={"c1": ledger("hub", "ch_c1")}, held=frozenset({"ch_c1"}), mirrors={"c1": entry}))
    reader.chunks = {"ch_c1": state or held_chunk()}
    return plan(chunks(body), reader, Runner({} if held is None else {"lease_1": held}))


def written(planned: ApplicationPlan) -> tuple[str, str | None]:
    [intention] = planned.intentions
    owed = intention.context.get("mirror")
    return intention.action, owed.write if isinstance(owed, MirrorPlan) else None


def matching(**changes: Any) -> HeldMirror:
    expected = plan(chunks(f"{ESCALATED}, {TRANSCRIPT}")).intentions[0].context["mirror"]
    assert isinstance(expected, MirrorPlan) and expected.transcript is not None
    content = session_content(expected.transcript, chunk_id="ch_c1", at=NOW)
    return replace(HeldMirror(segment=True, finalized=False, session=content), **changes)


def test_a_held_mirror_that_reads_as_declared_is_left_alone() -> None:
    assert written(rerun(f"{ESCALATED}, {TRANSCRIPT}", matching())) == ("unchanged", None)


def test_a_lost_mirror_a_lost_session_file_and_an_unacknowledged_mirror_are_each_finished() -> None:
    body = f"{ESCALATED}, {TRANSCRIPT}"
    assert written(rerun(body, None)) == ("mirror", "rows")
    assert written(rerun(body, matching(session=None))) == ("mirror", "session")
    assert written(rerun(body, matching(), entry=ledger("runner", "lease_1", "pending"))) == ("unchanged", "ledger")


@pytest.mark.parametrize(
    ("body", "held", "field"),
    [
        (f"{ESCALATED}, {TRANSCRIPT}", matching(finalized=True), "transcript.finalized"),
        (f"{ESCALATED}, {TRANSCRIPT}", matching(session="{}\n"), "transcript"),
        (f"{ESCALATED}, {TRANSCRIPT}", HeldMirror(), "transcript"),
        (f"{ESCALATED}, takeover: {{by: dana, at: -1m}}", HeldMirror(), "takeover"),
        (
            f"{ESCALATED}, takeover: {{by: dana, at: '2026-06-01T11:00:00+00:00'}}",
            HeldMirror(takeover_at=NOW),
            "takeover.at",
        ),
        (f"{ESCALATED}, takeover: null", HeldMirror(takeover_at=NOW), "takeover"),
    ],
)
def test_each_difference_names_its_field_and_nothing_is_written(body: str, held: HeldMirror, field: str) -> None:
    planned = rerun(body, held)
    assert [difference.field for difference in planned.differences] == [field]
    assert written(planned) == ("unreconciled", None)


def test_a_lost_mirror_is_not_rewritten_under_a_chunk_whose_hub_side_differs() -> None:
    planned = rerun(f"{ESCALATED}, {TRANSCRIPT}", None, state=held_chunk(stopped=True))
    assert planned.differences and written(planned) == ("unreconciled", None)


def test_a_held_chunks_open_questions_are_mirrored_under_the_ids_the_hub_holds() -> None:
    state = held_chunk(
        escalated=False,
        escalation=None,
        asking=True,
        questions=(HeldQuestion("Which?", ("a", "b"), NOW - timedelta(minutes=30), None, "qn_held"),),
    )
    batch = mirrors(rerun(ASKING, None, state=state), {("t", "chunk", "c1", "hub"): ledger("hub", "ch_c1")})
    assert [row["question_id"] for row in of(batch, "asks")] == ["qn_held"]


def environment(tmp_path: Path, transcripts: str | None = None, host: bool = True) -> FixtureEnvironment:
    runtime = tmp_path / "runner"
    (runtime / "data").mkdir(parents=True)
    root = str(tmp_path / "scratch" / "env" / "transcripts") if transcripts is None else transcripts
    if host:
        (runtime / "blizzard-host.toml").write_text(
            f'[[runner]]\nid = "{RUNNER}"\ntranscripts_root = "{root}"\n'
            'projects = [{ project = "default", workspace = "w1" }]\n'
        )
    variables = {"WINTER_ENV": "env", "BLIZZARD_MOCK_SCRATCH_ROOT": str(tmp_path / "scratch")}
    return FixtureEnvironment(variables, "http://hub", "http://forge", tmp_path / "hub", runtime)


def test_self_needs_a_host_file_a_runner_id_and_a_runner_store(tmp_path: Path) -> None:
    with pytest.raises(SelfRunnerUnavailable, match="self names no runner"):
        EnvSelfRunner(environment(tmp_path / "none", host=False)).identity()
    with pytest.raises(SelfRunnerUnavailable, match="does not exist"):
        EnvSelfRunner(environment(tmp_path / "storeless")).identity()


@pytest.mark.parametrize("root", ["", "/home/someone/.claude/projects", "relative/transcripts", "{tmp}/scratch/other"])
def test_a_transcripts_root_outside_the_envs_scratch_directory_is_refused(tmp_path: Path, root: str) -> None:
    target = environment(tmp_path, root.format(tmp=tmp_path))
    runner_store(target.runner_runtime / "data" / "host.db")
    assert EnvSelfRunner(target).transcripts_refusal() is not None


def declared_chunks(count: int) -> str:
    kinds = (
        f"{ESCALATED}, takeover: {{by: dana, at: -1m}}, transcript: {{generate: {{turns: 2}}, finalized: true}}",
        f"{ASKING}, transcript: {{generate: {{turns: 2}}}}",
        f"{RUNNING}, transcript: {{generate: {{turns: 2}}}}",
        "status: stopped, node: build, runner: self, stopped: {at: -1h, by: dana}, transcript: {then: []}",
    )
    return fixture("".join(f"  - {{key: c{n}, work: [i{n}], {kinds[n % 4]}}}\n" for n in range(1, count + 1)))


def test_every_mirror_goes_in_one_insert_per_table_per_batch_and_round_trips(tmp_path: Path) -> None:
    count = 40
    issues = {f"i{n}": f"o/r#{n}" for n in range(1, count + 1)}
    planned = plan(declared_chunks(count), issues=issues)
    state = replace(
        inputs(),
        identities={("chunk", f"c{n}"): f"ch_c{n}" for n in range(1, count + 1)},
        token_hashes={("chunk", f"c{n}"): "h" for n in range(1, count + 1)},
        issue_ids=issues,
    )
    hub = ActivityRecords().compose(planned.intentions, {}, state)
    batch = compose_mirrors(
        planned.intentions,
        MirrorInputs("t", NOW, {}, hub.rows, hub.entries, {"review-gated": GRAPH}, state.hub_ids),
    )
    target = environment(tmp_path)
    engine = runner_store(target.runner_runtime / "data" / "host.db")
    runner = EnvSelfRunner(target, writable=True)
    runner.validate_rows(batch.rows)
    for session_id, content in batch.sessions.items():
        runner.write_session(session_id, content)
    reflected = runner._opened()  # pyright: ignore[reportPrivateUsage]
    with SQLObserver(reflected._engine) as observed:  # pyright: ignore[reportPrivateUsage]
        write_fixture_batch(target.hub_runtime, runner, StoreBatch(batch.rows, batch.entries))
    per_table: dict[str, int] = {}
    for row in batch.rows:
        per_table[row.table] = per_table.get(row.table, 0) + 1
    for table, rows in per_table.items():
        columns = len(next(row for row in batch.rows if row.table == table).values) + 2
        inserts = [text for text in observed.statements if text.startswith(f"INSERT INTO {table} ")]
        assert len(inserts) == math.ceil(rows / (900 // columns)), table
    assert len([text for text in observed.statements if text.startswith("UPDATE fact_counters")]) == 1
    seqs = sorted(
        int(str(row["seq"]))
        for table in ("leases", "env_bindings", "binding_releases", "pause_parks")
        for row in table_rows(engine, table)
    )
    assert seqs == list(range(1, len(seqs) + 1))
    held = runner.mirrors({str(entry.minted_id): session_id_of(f"ch_{entry.key}") for entry in batch.entries})
    assert len(held) == count
    escalated = next(entry for entry in batch.entries if entry.key == "c4")
    mirror = held[str(escalated.minted_id)]
    assert (mirror.segment, mirror.finalized, mirror.takeover_at) == (True, True, NOW - timedelta(minutes=1))
    assert mirror.session == batch.sessions[session_id_of("ch_c4")]
    assert not list((tmp_path / "scratch").rglob("*.partial"))
    assert not runner.paused()
    runner.close()


def test_scenario_rows_in_a_runner_store_take_consecutive_seqs_and_a_store_without_counters_none(
    tmp_path: Path,
) -> None:
    at = datetime(2026, 6, 1, tzinfo=UTC)
    bindings: Collection[FactRow] = [
        compose_env_binding(chunk_id=f"ch_{n}", environment_id=f"env-{n}", workdir="w", bound_at=at) for n in range(3)
    ]
    for counters, expected in ((True, [1, 2, 3, 4, 5, 6]), (False, [None] * 6)):
        engine = runner_store(tmp_path / f"{counters}.db", counters=counters)
        store = ReflectedStore(engine)
        store.write(list(bindings))
        store.write(list(bindings))
        assert [row["seq"] for row in table_rows(engine, "env_bindings")] == expected


class RegistrationStore:
    """The hub store as the snapshot reads it to resolve ``self``."""

    def __init__(self, registrations: list[Mapping[str, object]]) -> None:
        self.registrations = registrations

    def query_keyed(self, table: str, column: str, keys: Collection[str], required: set[str]) -> list[Any]:
        return self.registrations if table == "runner_registrations" else []


def registration(**changes: object) -> Mapping[str, object]:
    projects = json.dumps([{"entry": "pj_1", "project_id": "pj_1"}])
    return {"runner_id": RUNNER, "projects": projects, "gates": '["build"]', "registered_at": CREATED, **changes}


@pytest.mark.parametrize(
    ("rows", "refusal"),
    [
        ([], "is not a runner of this tenant"),
        ([registration(registered_at=None)], "has not registered with the hub yet"),
        ([registration()], None),
    ],
)
def test_self_resolves_to_the_tenants_registration_naming_its_projects_by_id(
    rows: list[Mapping[str, object]], refusal: str | None
) -> None:
    reader = StoreActivityReader(
        instant=NOW,
        tenant=lambda: "t",
        ledger=lambda: {},
        store=lambda: cast(ReadFixtureStore, RegistrationStore(rows)),
        config=lambda: {},
        graphs=lambda _: {},
        sources=lambda: {},
        forge=lambda: pytest.fail("no forge read"),
        projects=lambda: {"default": "pj_1", "other": "pj_2"},
        self_runner=Runner,
    )
    snapshot = reader.snapshot(frozenset(), References(runners=frozenset({"self"})))
    if refusal is not None:
        assert snapshot.self_runner is None and refusal in str(snapshot.self_refusal)
        return
    assert snapshot.self_runner == SelfRunner(RUNNER, {"default": "workspace-local"})
    assert snapshot.runners["self"] == HeldRunner(frozenset({"default"}), frozenset({"build"}))


def test_the_session_record_keeps_the_shape_the_mock_harness_writes(tmp_path: Path) -> None:
    writer = ClaudeTranscriptWriter(session_id="s-1", root=tmp_path, cwd=tmp_path)
    writer.record_user("go")
    tool = writer.record_tool_call("search", {"q": "x"})
    writer.record_tool_result(tool, "found")
    assert writer.path == tmp_path / "mock-claude-code" / "s-1.jsonl"
    records = [json.loads(line) for line in writer.path.read_text().splitlines()]
    assert [list(record) for record in records] == [["type", "sessionId", "cwd", "timestamp", "message"]] * 3
    assert records[0]["message"] == {"role": "user", "content": "go"}
    assert list(records[1]["message"]) == ["role", "model", "usage", "content"]
    assert records[1]["message"]["content"] == [{"type": "tool_use", "id": tool, "name": "search", "input": {"q": "x"}}]
    assert records[2]["message"]["content"] == [{"type": "tool_result", "tool_use_id": tool, "content": "found"}]
