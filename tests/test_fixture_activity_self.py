"""``self`` in the activity kind: its refusals at their line, the mirror each status leaves, how a held mirror is
compared and repaired, and the one write that carries every mirror."""

import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from sqlalchemy import Engine, event

from blizzard_mock.harness.facades._transcript import ClaudeTranscriptWriter
from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.activity import ActivityHandler, ActivityRecords, HeldRunner, References
from blizzard_mock.mock_data.domain.fixture.activity.held import HeldChunk, HeldQuestion
from blizzard_mock.mock_data.domain.fixture.activity.self_runner import (
    HeldMirror,
    MirrorBatch,
    MirrorInputs,
    MirrorPlan,
    SelfFacts,
    SelfIdentity,
    SelfRegistration,
    SelfRunner,
    SelfRunnerUnavailable,
    SelfRunnerWriter,
    SessionFiles,
    brake_rows,
    compose_mirrors,
    needs_brake,
    resolve_self,
    sample_rows,
    session_content,
    session_id_of,
)
from blizzard_mock.mock_data.domain.fixture.activity.usage_events import HeldEvent
from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    Intention,
    plan_application,
    validate_application,
)
from blizzard_mock.mock_data.domain.fixture.graph_structure import GraphStructure
from blizzard_mock.mock_data.domain.fixture.persistence import ForgePull, LedgerEntry, ReadFixtureStore
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord, TenantSelection
from blizzard_mock.mock_data.domain.runner.env_binding_seed import compose_env_binding
from blizzard_mock.mock_data.domain.schema_contract import SchemaDriftError
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_activity import StoreActivityReader
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_self_runner import (
    EnvSelfRunner,
    ReadSelfRunnerAccess,
    open_write_self_runner,
)
from blizzard_mock.mock_data.internal.reflected_store import ReflectedStore
from tests.support.runner_store import RUNNER, keep_settings, runner_store, table_rows
from tests.test_fixture_activity import NOW, Reader, document, fixture, line_of, world
from tests.test_fixture_activity_delivery import DELIVERY
from tests.test_fixture_activity_records import GRAPH, inputs

CREATED = NOW.isoformat()
SERVED = SelfRunner(RUNNER, {"default": "workspace-local"}, frozenset({"default"}), frozenset({"build"}))
IDENTITY = SelfIdentity(RUNNER, {"default": "workspace-local"}, "/scratch/transcripts")
REGISTRATION = SelfRegistration(True, frozenset({"pj"}), frozenset({"build"}))
FACTS = SelfFacts(IDENTITY, registration=REGISTRATION, project_ids={"default": "pj", "other": "pj_other"})
TRANSCRIPT = "transcript: {generate: {turns: 4, tool_use: 1.0}, then: [{role: assistant, text: The end.}]}"
ESCALATED = "status: needs_human, node: build, runner: self, escalation: {cause: spend-cap, at: -1h}"
ASKING = "status: waiting_on_human, node: build, runner: self, questions: [{text: 'Which?', options: [a, b]}]"
RUNNING = "status: running, node: build, runner: self"
DELIVERING = (
    "status: delivering, node: deliver, runner: self, history: [{node: build, at: -3h}, {node: signoff, at: -2h}], "
    "pull_requests: [{repo: r, branch: feat, state: open}]"
)
BOUNCED = (
    "node: build, runner: self, history: [{node: build, at: -5h}, {node: signoff, at: -4h}, "
    "{node: deliver, at: -3h, choice: conflict}], "
    "bounces: [{cause: conflict, at: -2h50m}]"
)
TWICE_BOUNCED = BOUNCED.replace("at: -2h50m}]", "at: -2h50m}, {cause: conflict, at: -2h40m}]")


def self_world(**changes: Any) -> Any:
    runners = {"box": HeldRunner(frozenset({"default"}), frozenset())}
    return world(**{"self_facts": FACTS, "runners": runners, **changes})


def chunks(*bodies: str) -> str:
    return fixture("".join(f"  - {{key: c{n}, work: [i{n}], {body}}}\n" for n, body in enumerate(bodies, start=1)))


def plan(text: str, reader: Reader | None = None, **changes: Any) -> ApplicationPlan:
    handler = ActivityHandler(reader or Reader(self_world(**changes)))
    return plan_application([document(text)], {"activity": handler})


def mirrors(planned: ApplicationPlan, ledger: Mapping[Any, LedgerEntry] | None = None) -> MirrorBatch:
    state = inputs()
    count = len(planned.intentions)
    ids = {**state.identities, **{("chunk", f"c{n}"): f"ch_c{n}" for n in range(1, count + 1)}}
    hashes = {("chunk", f"c{n}"): "h" for n in range(1, count + 1)}
    pulls = {f"c{n}/o/r": ForgePull(n, "head") for n in range(1, count + 1)}
    state = replace(state, identities=ids, token_hashes=hashes, pulls=pulls)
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


def block(*fields: str) -> str:
    """One chunk with a field to a line, so a refusal's line names the field it is about."""
    return fixture("  - key: c1\n    work: [i1]\n" + "".join(f"    {field}\n" for field in fields))


_RUNNING = ("status: running", "node: build", "runner: self")
_ESCALATION = "escalation: {cause: spend-cap, at: -1h}"
_HISTORY = "history: [{node: build, at: -3h}, {node: signoff, at: -2h}]"


@pytest.mark.parametrize(
    ("fields", "changes", "line", "match"),
    [
        (_RUNNING, {"known": False, "self_facts": None}, "runner: self", "a tenant this apply would create"),
        (
            _RUNNING,
            {"self_facts": SelfFacts(unavailable="self names no runner: [[runner]] has no id")},
            "runner: self",
            "has no id",
        ),
        (_RUNNING, {"self_facts": replace(FACTS, registration=None)}, "runner: self", "not a runner of this tenant"),
        (
            _RUNNING,
            {"self_facts": replace(FACTS, registration=replace(REGISTRATION, registered=False))},
            "runner: self",
            "has not registered",
        ),
        (("project: other", *_RUNNING), {}, "runner: self", "runner self does not serve project other"),
        (
            _RUNNING,
            {"self_facts": replace(FACTS, identity=replace(IDENTITY, workspaces={}))},
            "runner: self",
            "binds no workspace for project default",
        ),
        (
            (*_RUNNING, TRANSCRIPT),
            {"self_facts": replace(FACTS, transcripts_refusal="transcripts_root is not inside the scratch root")},
            "transcript:",
            "transcripts_root is not inside",
        ),
        (("status: done", "runner: self", TRANSCRIPT), {}, "transcript:", "no visit at a runner node"),
        (
            ("status: waiting_on_human", "node: build", "runner: box", "decision:", "  imposed_by: self"),
            {"self_facts": replace(FACTS, registration=None)},
            "imposed_by: self",
            "not a runner of this tenant",
        ),
        (
            ("status: needs_human", "node: deliver", "runner: self", _HISTORY, _ESCALATION),
            {},
            "node: deliver",
            "at hub node deliver has left its runner lease",
        ),
        (
            ("status: waiting_on_human", "node: deliver", "runner: self", _HISTORY, "questions: [{text: Which}]"),
            {},
            "node: deliver",
            "at hub node deliver has left its runner lease",
        ),
        (
            ("status: paused", "node: deliver", "runner: self", _HISTORY, "paused: {at: -1h, by: dana}"),
            {},
            "node: deliver",
            "at hub node deliver has left its runner lease",
        ),
    ],
)
def test_each_self_refusal_names_its_file_and_line(
    fields: tuple[str, ...], changes: dict[str, Any], line: str, match: str
) -> None:
    text = block(*fields)
    number = next(n for n, found in enumerate(text.splitlines(), 1) if found.strip().startswith(line))
    with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:{number}: .*{re.escape(match)}"):
        plan(text, **changes)


def test_a_gate_self_imposes_is_written_under_the_runners_id() -> None:
    planned = plan(chunks("status: waiting_on_human, node: build, runner: self, decision: {imposed_by: self}"))
    state = replace(inputs(), token_hashes={("chunk", "c1"): "h"}, identities={("chunk", "c1"): "ch_c1"})
    hub = ActivityRecords().compose(planned.intentions, {}, state)
    [decision] = [row.values for row in hub.rows if row.table == "decisions"]
    assert decision["imposed_by_runner_id"] == RUNNER


def test_the_runner_store_shape_is_checked_in_the_plan_only_when_a_chunk_names_self() -> None:
    named, unnamed = Reader(self_world()), Reader(self_world())
    plan(chunks(RUNNING), named)
    plan(chunks("status: ready"), unnamed)
    assert named.validated and not unnamed.validated


def test_a_runner_store_missing_a_column_a_mirror_writes_is_refused(tmp_path: Path) -> None:
    target = environment(tmp_path)
    engine = runner_store(target.runner_runtime / "data" / "host.db")
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE takeovers DROP COLUMN session_id")
    with pytest.raises(SchemaDriftError, match=r"takeovers.*session_id"):
        EnvSelfRunner(target).validate_rows(sample_rows(NOW))


def test_the_brake_is_reported_to_the_hub_in_the_same_write() -> None:
    pause, report = brake_rows(NOW)
    assert (pause.table, report.table) == ("local_pause_facts", "outbound_buffer")
    assert (report.values["kind"], report.values["acked_at"]) == ("runner.locally_paused", None)
    assert json.loads(str(report.values["payload"])) == {"by": pause.values["set_by"], "at": CREATED}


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
        (DELIVERING, "transitioned", False, set[str]()),
        ("status: ready, node: build, runner: self", "released", True, set[str]()),
        ("status: not_ready, node: build, runner: self", "released", True, set[str]()),
    ],
)
def test_each_status_leaves_its_dormant_shape(body: str, closure: str | None, released: bool, parks: set[str]) -> None:
    batch = mirrors(plan(chunks(body), **DELIVERY))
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


@pytest.mark.parametrize(
    "body",
    [
        f"status: running, {BOUNCED}",
        f"status: waiting_on_human, {BOUNCED}, questions: [{{text: 'Which?'}}]",
        f"status: needs_human, {BOUNCED}, escalation: {{cause: spend-cap, at: -1h}}",
        f"status: running, {TWICE_BOUNCED}",
    ],
)
def test_a_bounced_chunks_lease_is_at_the_epoch_the_hub_holds_it_at(body: str) -> None:
    planned = plan(chunks(body))
    state = replace(inputs(), token_hashes={("chunk", "c1"): "h"}, identities={("chunk", "c1"): "ch_c1"})
    hub = ActivityRecords().compose(planned.intentions, {}, state)
    [lease] = of(mirrors(planned), "leases")
    assert lease["epoch"] == max(cast(int, row.values["epoch"]) for row in hub.rows if row.table == "lease_facts")


def test_an_escalation_closes_with_its_cause_under_the_declared_takeover_and_a_final_transcript() -> None:
    body = f"{ESCALATED}, takeover: {{by: dana, at: -1m}}, {TRANSCRIPT.replace('then:', 'finalized: true, then:')}"
    batch = mirrors(plan(chunks(body)))
    [closure], [takeover] = of(batch, "lease_closures"), of(batch, "takeovers")
    assert (closure["escalation_cause"], takeover["opened_at"]) == ("spend-cap", NOW - timedelta(minutes=1))
    [segment], [marker] = of(batch, "transcript_segments"), of(batch, "transcript_outbound_buffer")
    assert segment["finalized_at"] == NOW and marker["acked_at"] == NOW
    [(session, content)] = batch.sessions.items()
    assert session == segment["session_id"]
    records = [json.loads(line) for line in content.main.splitlines()]
    assert {record["type"] for record in records} == {"user", "assistant"}
    contents = [cast(object, record["message"]["content"]) for record in records]
    kinds = [block["type"] for part in contents if isinstance(part, list) for block in cast(list[dict[str, str]], part)]
    assert "tool_use" in kinds and "tool_result" in kinds
    assert records[-1]["message"]["content"] == [{"type": "text", "text": "The end."}]


SUBAGENT = "transcript: {generate: {turns: 4, tool_use: 0, subagents: 1}}"


def test_a_spawned_subagent_is_a_sidecar_the_spawning_calls_result_links_by_agent_id() -> None:
    [files] = mirrors(plan(chunks(f"{ESCALATED}, {SUBAGENT}"))).sessions.values()
    [(agent_id, sidecar)] = files.sidecars.items()
    main = [json.loads(line) for line in files.main.splitlines()]
    [call] = [r for r in main if r["type"] == "assistant" and r["message"]["content"][0]["type"] == "tool_use"]
    [result] = [r for r in main if "toolUseResult" in r]
    assert call["message"]["content"][0]["name"] == "Agent"
    assert result["toolUseResult"] == {"agentId": agent_id}
    assert result["message"]["content"][0]["tool_use_id"] == call["message"]["content"][0]["id"]
    records = [json.loads(line) for line in sidecar.splitlines()]
    assert [(r["type"], r["isSidechain"], r["agentId"]) for r in records] == [
        ("user", True, agent_id),
        ("assistant", True, agent_id),
    ]
    assert records[0]["message"]["content"] == call["message"]["content"][0]["input"]["prompt"]
    assert call["timestamp"] < records[0]["timestamp"] < records[1]["timestamp"] < result["timestamp"]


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


EVENT = "{kind: worker-lost, at: -1h, runner: self}"


def self_events(*lines: str) -> str:
    return fixture("", "events:\n" + "".join(f"  - {line}\n" for line in lines))


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"known": False, "self_facts": None}, "a tenant this apply would create"),
        ({"self_facts": SelfFacts(unavailable="self names no runner: [[runner]] has no id")}, "has no id"),
        ({"self_facts": replace(FACTS, registration=None)}, "not a runner of this tenant"),
        ({"self_facts": replace(FACTS, registration=replace(REGISTRATION, registered=False))}, "has not registered"),
    ],
)
def test_an_events_self_is_refused_at_its_line_as_a_chunks_is(changes: dict[str, Any], match: str) -> None:
    text = fixture("", "events:\n  - kind: worker-lost\n    at: -1h\n    runner: self\n")
    with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:{line_of(text, 'runner: self')}: .*{match}"):
        plan(text, **changes)


def test_an_events_self_is_written_under_the_runners_id_and_owes_the_brake() -> None:
    reader = Reader(self_world())
    planned = plan(self_events(EVENT, "{kind: worker-lost, at: -1h, runner: box}"), reader)
    identities = {
        ("runner", "box"): "rn_box",
        **{("event", item.key): f"evt_{item.key}" for item in planned.intentions},
    }
    hub = ActivityRecords().compose(planned.intentions, {}, inputs(identities=identities))
    assert [row.values["runner_id"] for row in hub.rows if row.table == "event_log"] == [RUNNER, "rn_box"]
    assert needs_brake(planned.intentions) and reader.validated
    assert not needs_brake(plan(self_events("{kind: worker-lost, at: -1h, runner: box}")).intentions)


def test_a_held_event_naming_the_runners_id_reads_back_as_self_and_is_left_alone() -> None:
    entry = LedgerEntry("t", "event", "a#1", "hub", "evt_1", None, "done", CREATED)
    reader = Reader(self_world(events={"a#1": entry}))
    reader.held_events = {"evt_1": HeldEvent("worker-lost", "Worker lost.", NOW, runner="self")}
    planned = plan(self_events(EVENT), reader)
    assert [item.action for item in planned.intentions] == ["unchanged"]
    assert reader.events_self_id == RUNNER and not needs_brake(planned.intentions)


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
    reader.held_mirrors = {} if held is None else {"lease_1": held}
    return plan(chunks(body), reader)


def written(planned: ApplicationPlan) -> tuple[str, str | None]:
    [intention] = planned.intentions
    owed = intention.context.get("mirror")
    return intention.action, owed.write if isinstance(owed, MirrorPlan) else None


def matching(transcript: str = TRANSCRIPT, **changes: Any) -> HeldMirror:
    expected = plan(chunks(f"{ESCALATED}, {transcript}")).intentions[0].context["mirror"]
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


def test_a_lost_subagent_sidecar_is_written_again_and_a_differing_one_is_unreconciled() -> None:
    body, held = f"{ESCALATED}, {SUBAGENT}", matching(SUBAGENT)
    assert held.session is not None
    [agent_id] = held.session.sidecars
    assert written(rerun(body, held)) == ("unchanged", None)
    assert written(rerun(body, replace(held, session=SessionFiles(held.session.main)))) == ("mirror", "session")
    differing = replace(held, session=SessionFiles(held.session.main, {agent_id: "{}\n"}))
    planned = rerun(body, differing)
    assert [difference.field for difference in planned.differences] == ["transcript"]
    assert written(planned) == ("unreconciled", None)


@pytest.mark.parametrize(
    ("body", "held", "field"),
    [
        (f"{ESCALATED}, {TRANSCRIPT}", matching(finalized=True), "transcript.finalized"),
        (f"{ESCALATED}, {TRANSCRIPT}", matching(session=SessionFiles("{}\n")), "transcript"),
        (f"{ESCALATED}, {TRANSCRIPT}", HeldMirror(), "transcript"),
        (f"{ESCALATED}, takeover: {{by: dana, at: -1m}}", HeldMirror(), "takeover"),
        (
            f"{ESCALATED}, takeover: {{by: dana, at: '2026-06-01T11:00:00+00:00'}}",
            HeldMirror(takeover_at=NOW),
            "takeover.at",
        ),
        (f"{ESCALATED}, takeover: null", HeldMirror(takeover_at=NOW), "takeover"),
        (f"{ESCALATED}, transcript: null", HeldMirror(segment=True), "transcript"),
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


def environment(
    tmp_path: Path, transcripts: str | None = None, host: bool = True, projects: str | None = None
) -> FixtureEnvironment:
    runtime = tmp_path / "runner"
    (runtime / "data").mkdir(parents=True)
    root = str(tmp_path / "scratch" / "env" / "transcripts") if transcripts is None else transcripts
    if host:
        bound = projects or '[{ project = "default", workspace = "w1" }]'
        (runtime / "blizzard-host.toml").write_text(
            f'[[runner]]\nid = "{RUNNER}"\ntranscripts_root = "{root}"\nprojects = {bound}\n'
        )
    variables = {"WINTER_ENV": "env", "BLIZZARD_MOCK_SCRATCH_ROOT": str(tmp_path / "scratch")}
    return FixtureEnvironment(variables, "http://hub", "http://forge", tmp_path / "hub", runtime)


def test_self_needs_a_host_file_a_runner_id_a_binding_shape_and_a_runner_store(tmp_path: Path) -> None:
    with pytest.raises(SelfRunnerUnavailable, match="self names no runner"):
        EnvSelfRunner(environment(tmp_path / "none", host=False)).identity()
    with pytest.raises(SelfRunnerUnavailable, match="does not exist"):
        EnvSelfRunner(environment(tmp_path / "storeless")).identity()
    unjoined = environment(tmp_path / "unjoined")
    (unjoined.runner_runtime / "blizzard-host.toml").write_text('[[runner]]\nname = "r"\n')
    with pytest.raises(SelfRunnerUnavailable, match="has no id"):
        EnvSelfRunner(unjoined).identity()
    misshapen = environment(tmp_path / "misshapen", projects='["default"]')
    runner_store(misshapen.runner_runtime / "data" / "host.db")
    with pytest.raises(SelfRunnerUnavailable, match="must name a project and a workspace"):
        EnvSelfRunner(misshapen).identity()


def test_the_runners_settings_record_replaces_what_its_host_file_declares(tmp_path: Path) -> None:
    target = environment(tmp_path)
    engine = runner_store(target.runner_runtime / "data" / "host.db")
    filed = EnvSelfRunner(target).identity()
    assert (filed.workspaces, filed.transcripts_root) == (
        {"default": "w1"},
        str(tmp_path / "scratch" / "env" / "transcripts"),
    )
    keep_settings(engine, projects=[{"project": "default", "workspace": "w2"}], transcripts_root=None)
    stored = EnvSelfRunner(target)
    assert (stored.identity().workspaces, stored.identity().transcripts_root) == ({"default": "w2"}, "")
    assert stored.transcripts_refusal() is not None


@pytest.mark.parametrize("root", ["", "/home/someone/.claude/projects", "relative/transcripts", "{tmp}/scratch/other"])
def test_a_transcripts_root_outside_the_envs_scratch_directory_is_refused(tmp_path: Path, root: str) -> None:
    target = environment(tmp_path, root.format(tmp=tmp_path))
    runner_store(target.runner_runtime / "data" / "host.db")
    assert EnvSelfRunner(target).transcripts_refusal() is not None


def declared_chunks(count: int) -> str:
    kinds = (
        f"{ESCALATED}, takeover: {{by: dana, at: -1m}}, transcript: {{generate: {{turns: 2, subagents: 1}}, finalized: true}}",
        f"{ASKING}, transcript: {{generate: {{turns: 2}}}}",
        f"{RUNNING}, transcript: {{generate: {{turns: 2}}}}",
        "status: stopped, node: build, runner: self, stopped: {at: -1h, by: dana}, transcript: {then: []}",
    )
    return fixture("".join(f"  - {{key: c{n}, work: [i{n}], {kinds[n % 4]}}}\n" for n in range(1, count + 1)))


class NoRows:
    """A hub store holding nothing the write phase reads back."""

    def query_keyed(self, table: str, column: str, keys: Collection[str], required: set[str]) -> list[Any]:
        return []


class RecordingRunner:
    """The env runner's real writer, noting each write in the apply's order of effects."""

    def __init__(self, writer: SelfRunnerWriter, effects: list[str]) -> None:
        self.writer = writer
        self.effects = effects

    def write(self, rows: Sequence[FactRow]) -> None:
        self.effects.append("runner store: " + ",".join(sorted({row.table for row in rows})))
        self.writer.write(rows)

    def write_session(self, session_id: str, files: SessionFiles) -> None:
        self.effects.append("session file")
        self.writer.write_session(session_id, files)


def test_an_apply_brakes_before_any_other_effect_and_writes_every_mirror_in_one_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    count = 40
    issues = {f"i{n}": f"o/r#{n}" for n in range(1, count + 1)}
    chunked = plan(declared_chunks(count), issues=issues)
    secret = Intention("secret", "s", "create", {"name": "s", "value": "v"})
    credential = Intention("credential", "legacy", "adopt")
    forge = Intention("forge", "mock", "create", {"slug": "mock"})
    planned = ApplicationPlan((secret, credential, forge, *chunked.intentions), ())
    target = environment(tmp_path)
    engine = runner_store(target.runner_runtime / "data" / "host.db")
    effects: list[str] = []
    opened = open_write_self_runner(target)
    hub_ids = {**inputs().hub_ids, ("credential", "legacy"): "cr", ("forge", "mock"): "fg"}

    class HubStore:
        def write(self, rows: Sequence[FactRow]) -> None:
            effects.append("hub store")

    prepared = SimpleNamespace(
        plan=planned,
        identities=hub_ids,
        repositories=(),
        store=None,
        writer=HubStore(),
        runner=ReadSelfRunnerAccess(opened.reader, opened.close),
        runner_writer=RecordingRunner(opened.writer, effects),
        close=opened.close,
    )
    loaded = SimpleNamespace(
        environment=SimpleNamespace(hub_url="http://hub", hub_runtime=target.hub_runtime),
        documents=[],
        first=TenantRecord("t", ""),
        ledger={
            ("", "issue", key, "forge"): LedgerEntry("", "issue", key, "forge", found, None, "done", CREATED)
            for key, found in issues.items()
        },
        selection=TenantSelection(None, "t", "first"),
    )

    def load(*_: object) -> SimpleNamespace:
        return loaded

    def prepare(*_: object, **__: object) -> SimpleNamespace:
        return prepared

    def post(_url: str, _tenant: str, path: str, _body: object) -> None:
        effects.append(path)

    def acknowledged(*_: object, **__: object) -> None:
        effects.append("ledger")

    def migrated(_runtime: Path, _tenant: str) -> None:
        effects.append("ledger migration")

    def ids(_url: str, _tenant: str, _kinds: set[str]) -> dict[tuple[str, str], str]:
        return hub_ids

    def graphs(_url: str, _tenant: str, _names: frozenset[str]) -> dict[str, GraphStructure]:
        return {"review-gated": GRAPH}

    def store(_environment: FixtureEnvironment, _tenant: str) -> app.ReadStoreAccess:
        return app.ReadStoreAccess(cast(ReadFixtureStore, NoRows()), lambda: None)

    monkeypatch.setattr(app, "_load", load)
    monkeypatch.setattr(app, "_plan", prepare)
    collaborators = replace(
        app._collaborators(),  # pyright: ignore[reportPrivateUsage]
        write_hub=post,
        acknowledge=acknowledged,
        migrate_ledger=migrated,
        read_hub_ids=ids,
        read_graph_structures=graphs,
        open_store=store,
    )
    statements: list[str] = []

    def observe(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", observe)
    try:
        app.apply_fixtures([], "env", tmp_path, now=lambda: NOW, collaborators=collaborators)
    finally:
        event.remove(Engine, "before_cursor_execute", observe)

    brake = "runner store: local_pause_facts,outbound_buffer"
    assert effects[0] == brake and "/api/secrets" in effects and "/api/config/apply" in effects, effects
    runner_writes = [found for found in effects if found.startswith("runner store")]
    assert len(runner_writes) == 2, runner_writes
    assert effects.index("hub store") < effects.index("session file") < effects.index(runner_writes[1])
    mirrored = {"leases", "lease_context", "env_bindings", "asks", "park_facts", "pause_parks", "takeovers"}
    mirrored |= {"lease_closures", "binding_releases", "transcript_segments", "transcript_outbound_buffer"}
    for table in mirrored:
        rows = table_rows(engine, table)
        inserts = [text for text in statements if text.startswith(f"INSERT INTO {table} ")]
        assert rows and len(inserts) == math.ceil(len(rows) / (900 // len(rows[0]))), table
    assert len([text for text in statements if text.startswith("UPDATE fact_counters")]) == 1
    seqs = sorted(
        int(str(row["seq"]))
        for table in ("leases", "env_bindings", "binding_releases", "pause_parks")
        for row in table_rows(engine, table)
    )
    assert seqs == list(range(1, len(seqs) + 1))
    entries = [e for e in app.read_ledger(target.hub_runtime, "t").values() if e.store == "runner"]
    assert len(entries) == count and {e.state for e in entries} == {"done"}
    runner = EnvSelfRunner(target)
    chunk_ids = {e.key: e.minted_id for e in app.read_ledger(target.hub_runtime, "t").values() if e.store == "hub"}
    held = runner.mirrors({str(e.minted_id): session_id_of(str(chunk_ids[e.key])) for e in entries})
    escalated = held[str(next(e for e in entries if e.key == "c4").minted_id)]
    assert (escalated.segment, escalated.finalized, escalated.takeover_at) == (True, True, NOW - timedelta(minutes=1))
    assert escalated.session is not None and len(escalated.session.sidecars) == 1 and runner.paused()
    assert not list((tmp_path / "scratch").rglob("*.partial"))
    runner.close()


def test_seeded_rows_in_a_runner_store_take_consecutive_seqs_and_a_store_without_counters_none(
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


class Runner:
    """The env runner as the snapshot reads it."""

    def identity(self) -> SelfIdentity:
        return IDENTITY

    def transcripts_refusal(self) -> str | None:
        return None

    def paused(self) -> bool:
        return False

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        return {}

    def validate_rows(self, rows: Sequence[FactRow]) -> None:
        return None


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
    assert snapshot.self_facts is not None
    if refusal is not None:
        with pytest.raises(SelfRunnerUnavailable, match=refusal):
            resolve_self(snapshot.self_facts)
        return
    assert resolve_self(snapshot.self_facts) == SERVED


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
