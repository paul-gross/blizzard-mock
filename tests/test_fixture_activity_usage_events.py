"""A chunk's usage and the activity kind's events, planned against read-only snapshots and composed into rows: where
each sits, the refusals at their line, which log an event goes to, retries, and the comparison with what is held."""

import json
from datetime import datetime, timedelta
from typing import Any, Literal, cast

import pytest

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.activity import ActivityHandler, ActivityRecords
from blizzard_mock.mock_data.domain.fixture.activity.held import HeldUsage
from blizzard_mock.mock_data.domain.fixture.activity.usage_events import HeldEvent, PlannedEvent
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, ApplicationRefusal, plan_application
from blizzard_mock.mock_data.domain.fixture.backlog import SeedResult
from blizzard_mock.mock_data.domain.fixture.persistence import EntropyNeed, LedgerEntry
from tests.test_fixture_activity import (
    NOW,
    Reader,
    document,
    fixture,
    held,
    line_of,
    plan,
    refusal,
    structure,
    world,
)
from tests.test_fixture_activity_delivery import DELIVERING, delivery_reader
from tests.test_fixture_activity_records import inputs, table

HOUR = timedelta(hours=1)
RUNNING = "  - {key: a, work: [i1], status: running, node: signoff, runner: box, history: [{node: build, at: -2h}]"
#: A done chunk whose last visit, at the hub's land node, follows two runner visits.
DONE = (
    "  - {key: a, work: [i1], status: done, runner: box, history: [{node: build, at: -3h}, {node: signoff, at: -2h}, "
    "{node: deliver, at: -90m}]"
)
HOURLY = "{generate: {every: 1h, for: 3h, models: [m, n], cost_per_call: [0.1, 0.2]}}"


def row(node: str = "build", cost: str = "0.5") -> str:
    return f"{{kind: spawn, node: {node}, model: m, input_tokens: 10, output_tokens: 2, cost_usd: {cost}}}"


def events(lines: str, head: str = "defaults: {graph: review-gated}\n") -> str:
    return fixture("", head + "events:\n" + lines)


def compose(text: str, reader: Reader | None = None, **changes: Any) -> list[FactRow]:
    result = plan(text, reader)
    identities = {("runner", "box"): "rn_box", **{("chunk", key): f"ch_{key}" for key in "abc"}}
    identities.update({("event", item.key): f"evt_{item.key}" for item in result.intentions if item.kind == "event"})
    return list(ActivityRecords().compose(result.intentions, {}, inputs(identities=identities, **changes)).rows)


def actions(result: ApplicationPlan) -> list[tuple[str, str, str]]:
    return [(item.kind, item.key, item.action) for item in result.intentions]


def test_a_written_out_row_sits_at_the_last_visit_at_its_node_dated_when_that_visit_began() -> None:
    rows = compose(fixture(f"{RUNNING}, usage: [{row()}, {row('signoff', 'null')}]}}\n"))
    usage = table(rows, "usage_facts")
    assert [(item["node_id"], item["epoch"], item["runner_id"], item["recorded_at"]) for item in usage] == [
        ("build", 1, "rn_box", NOW - 2 * HOUR),
        ("signoff", 2, "rn_box", NOW - 2 * HOUR + timedelta(seconds=1)),
    ]
    assert usage[1]["cost_usd"] is None


def test_generated_usage_sits_at_the_last_runner_node_and_ends_at_the_apply_instant() -> None:
    usage = table(compose(fixture(f"{DONE}, usage: {HOURLY}}}\n")), "usage_facts")
    assert [(item["node_id"], item["epoch"], item["kind"], item["model"]) for item in usage] == [
        ("signoff", 2, "spawn", "m"),
        ("signoff", 2, "resume", "n"),
        ("signoff", 2, "resume", "m"),
    ]
    assert [item["recorded_at"] for item in usage] == [NOW - 2 * HOUR, NOW - HOUR, NOW]
    assert all(0.1 <= float(str(item["cost_usd"])) <= 0.2 for item in usage)


def test_usage_never_moves_the_chunks_mint_instant() -> None:
    rows = compose(fixture(f"  - {{key: a, work: [i1], status: running, node: build, runner: box, usage: {HOURLY}}}\n"))
    [chunk] = table(rows, "chunks")
    assert chunk["minted_at"] == NOW
    assert min(cast(datetime, item["recorded_at"]) for item in table(rows, "usage_facts")) == NOW - 2 * HOUR


@pytest.mark.parametrize(
    ("chunk", "needle", "match"),
    [
        pytest.param(
            f"{RUNNING}, usage: [{row('deliver')}]}}",
            "usage",
            "usage is at node deliver, which the chunk never visits",
            id="unvisited",
        ),
        pytest.param(
            f"{DONE}, usage: [{row('deliver')}]}}",
            "usage",
            "node deliver is executed by the hub, which runs no model",
            id="hub-node",
        ),
        pytest.param(
            f"  - {{key: a, work: [i1], status: paused, node: build, paused: {{at: -1h, by: dana}}, usage: [{row()}]}}",
            "usage",
            "usage is at node build, where a chunk no runner claimed holds no visit to record it",
            id="unclaimed",
        ),
        pytest.param(
            f"  - {{key: a, work: [i1], status: ready, usage: {HOURLY}}}",
            "usage",
            "generated usage needs a visit at a runner node",
            id="no-runner-visit",
        ),
        pytest.param(
            f"{RUNNING}, usage: {{generate: {{every: soon, for: 1d, models: [m], cost_per_call: [0, 1]}}}}}}",
            "usage",
            "invalid duration 'soon'",
            id="invalid-every",
        ),
        pytest.param(
            f"{RUNNING}, usage: {{generate: {{every: 999999999999d, for: 1d, models: [m], cost_per_call: [0, 1]}}}}}}",
            "usage",
            "invalid duration '999999999999d'",
            id="overflowing-every",
        ),
        pytest.param(
            f"{RUNNING}, usage: {{generate: {{every: 1h, for: 900000d, models: [m], cost_per_call: [0, 1]}}}}}}",
            "usage",
            "duration '900000d' is out of range",
            id="out-of-range-for",
        ),
        pytest.param(
            f"{RUNNING}, usage: {{generate: {{every: 0h, for: 1d, models: [m], cost_per_call: [0, 1]}}}}}}",
            "usage",
            "usage interval must be positive",
            id="zero-every",
        ),
        pytest.param(
            f"{RUNNING}, usage: {{generate: {{every: 1h, for: -1d, models: [m], cost_per_call: [0, 1]}}}}}}",
            "usage",
            "usage duration must be nonnegative",
            id="negative-for",
        ),
    ],
)
def test_usage_the_hub_could_not_hold_is_refused_at_its_line(chunk: str, needle: str, match: str) -> None:
    text = fixture(chunk + "\n")
    refusal(text, rf"activity\.yaml:{line_of(text, needle)}: {match}")


def test_events_are_keyed_by_their_key_else_their_position_and_generated_ones_by_their_place() -> None:
    text = events(
        "  - {kind: worker-lost, at: -1h}\n  - {key: noted, kind: flow-landed, at: now, message: Shipped.}\n",
        "generate: {count: 2, over: 1d, severities: {info: 1.0}}\n",
    )
    reader = Reader(world())
    result = plan(text, reader)
    assert actions(result) == [
        ("event", "a#1", "create"),
        ("event", "noted", "create"),
        ("event", "a#generated-1", "create"),
        ("event", "a#generated-2", "create"),
    ]
    assert reader.references.events == frozenset({"a#1", "noted", "a#generated-1", "a#generated-2"})
    assert reader.asked_events == []


def test_an_event_goes_to_the_tenants_log_unless_it_is_a_hub_level_kind_naming_nothing() -> None:
    text = fixture(
        "  - {key: a, work: [i1], status: running, node: build, runner: box}\n",
        "defaults: {graph: review-gated}\nevents:\n"
        "  - {kind: worker-lost, at: -1h, chunk: a, runner: box}\n"
        "  - {kind: trace-export-failed, at: now}\n"
        "  - {kind: trace-export-failed, at: now, runner: box}\n",
    )
    rows = compose(text)
    tenant = table(rows, "event_log")
    assert [(item["kind"], item["chunk_id"], item["runner_id"], item["severity"]) for item in tenant] == [
        ("worker-lost", "ch_a", "rn_box", "critical"),
        ("trace-export-failed", None, "rn_box", "warning"),
    ]
    assert tenant[0]["recorded_at"] == NOW - HOUR
    [hub] = table(rows, "hub_event_log")
    assert (hub["kind"], hub["message"]) == ("trace-export-failed", "Trace export failed.")
    assert [json.loads(str(item["detail"])) for item in [*tenant, hub]] == [
        {"fixture_event": "evt_a#1"},
        {"fixture_event": "evt_a#3"},
        {"fixture_event": "evt_a#2"},
    ]


def test_an_empty_message_is_written_as_its_kinds_phrase() -> None:
    [first, second] = table(
        compose(events("  - {kind: worker-lost, at: now}\n  - {kind: worker-lost, at: now, message: Gone.}\n")),
        "event_log",
    )
    assert (first["message"], second["message"]) == ("Worker lost.", "Gone.")


def test_a_fixture_with_events_and_no_chunks_reads_no_graph() -> None:
    reader = Reader(world())
    result = plan(events("  - {kind: flow-landed, at: now}\n"), reader)
    assert actions(result) == [("event", "a#1", "create")]
    assert reader.asked == []


@pytest.mark.parametrize(
    ("lines", "head", "needle", "match"),
    [
        pytest.param(
            "  - {key: x, kind: flow-landed, at: now}\n  - {key: x, kind: worker-lost, at: now}\n",
            "",
            "worker-lost",
            "duplicate event key x",
            id="shared-key",
        ),
        pytest.param(
            "  - {kind: flow-landed, at: yesterday}\n", "", "yesterday", "invalid time 'yesterday'", id="time"
        ),
        pytest.param(
            "  - {kind: flow-landed, at: now}\n",
            "generate: {count: 1, over: -1d, severities: {info: 1.0}}\n",
            "generate",
            "event duration must be nonnegative",
            id="negative-over",
        ),
        pytest.param(
            "  - {kind: flow-landed, at: now}\n",
            "generate: {count: 1, over: often, severities: {info: 1.0}}\n",
            "generate",
            "invalid duration 'often'",
            id="invalid-over",
        ),
        pytest.param(
            "  - {kind: flow-landed, at: -999999999999d}\n",
            "",
            "flow-landed",
            "invalid time '-999999999999d'",
            id="huge",
        ),
        pytest.param("  - {kind: flow-landed, at: -900000d}\n", "", "flow-landed", "invalid time '-900000d'", id="far"),
        pytest.param(
            "  - {kind: flow-landed, at: now}\n",
            "generate: {count: 1, over: 999999999999d, severities: {info: 1.0}}\n",
            "generate",
            "invalid duration '999999999999d'",
            id="overflowing-over",
        ),
        pytest.param(
            "  - {kind: flow-landed, at: now}\n",
            "generate: {count: 1, over: 900000d, severities: {info: 1.0}}\n",
            "generate",
            "duration '900000d' is out of range",
            id="out-of-range-over",
        ),
        pytest.param(
            "  - {kind: flow-landed, at: now, chunk: ghost}\n",
            "",
            "ghost",
            "unresolved chunk reference ghost",
            id="chunk",
        ),
        pytest.param(
            "  - {kind: flow-landed, at: now, runner: self}\n", "", "self", "runner self is not yet applied", id="self"
        ),
        pytest.param(
            "  - {kind: flow-landed, at: now, runner: ghost}\n",
            "",
            "ghost",
            "unresolved runner reference ghost",
            id="runner",
        ),
    ],
)
def test_an_event_refusal_names_its_line_before_any_write(lines: str, head: str, needle: str, match: str) -> None:
    text = events(lines, head)
    refusal(text, rf"activity\.yaml:{line_of(text, needle)}: {match}")


def test_two_fixtures_of_one_name_collide_by_position() -> None:
    text = events("  - {kind: flow-landed, at: now}\n")
    with pytest.raises(ApplicationRefusal, match=r"b\.yaml:\d+: duplicate event key a#1"):
        plan_application([document(text), document(text, "b.yaml")], {"activity": ActivityHandler(Reader(world()))})


def test_an_event_naming_a_chunk_the_plan_leaves_unwritten_is_left_unwritten_on_chunk() -> None:
    reader = delivery_reader()
    reader.pulls = {"c/o/r": SeedResult("c/o/r", False, 7, {"state": "merged"}, "abc")}
    text = fixture(DELIVERING, "defaults: {graph: review-gated}\nevents:\n  - {kind: worker-lost, at: now, chunk: c}\n")
    result = plan(text, reader)
    assert actions(result) == [("chunk", "c", "unreconciled"), ("event", "a#1", "unreconciled")]
    assert ("a#1", "chunk", None, "c") in [(d.key, d.field, d.env, d.fixture) for d in result.differences]


def test_an_event_naming_a_held_chunk_no_apply_recorded_names_the_chunk_the_env_holds() -> None:
    reader = Reader(
        world(graphs={"default-delivery": structure()}, hub_items=frozenset({"hi"}), hub_item_chunks={"hi": "ch_1"})
    )
    reader.chunks = {"ch_1": held(paused=True, graph="default-delivery", work=(("hub", "7"),))}
    text = fixture(
        "  - {key: c, work: [hi], status: ready}\n",
        "defaults: {graph: default-delivery}\nevents:\n  - {kind: worker-lost, at: now, chunk: c}\n",
    )
    result = plan(text, reader)
    assert actions(result) == [("chunk", "c", "unreconciled"), ("event", "a#1", "create")]
    batch = ActivityRecords().compose(result.intentions, {}, inputs(identities={("event", "a#1"): "evt_1"}))
    [written] = table(list(batch.rows), "event_log")
    assert written["chunk_id"] == "ch_1"


def test_a_rerun_reads_a_held_chunk_no_apply_recorded_by_its_declared_key() -> None:
    """The store reader names a chunk with no ledger row by its id, on an event and on a prerequisite alike."""
    recorded = {
        kind: LedgerEntry("t", kind, key, "hub", minted, None, "done", NOW.isoformat())
        for kind, key, minted in (("chunk", "d", "ch_2"), ("event", "a#1", "evt_1"))
    }
    reader = Reader(
        world(
            graphs={"default-delivery": structure()},
            hub_items=frozenset({"hi"}),
            hub_item_chunks={"hi": "ch_1"},
            chunks={"d": recorded["chunk"]},
            held=frozenset({"ch_2"}),
            events={"a#1": recorded["event"]},
        )
    )
    reader.chunks = {
        "ch_1": held(paused=True, graph="default-delivery", work=(("hub", "7"),)),
        "ch_2": held(chunk_id="ch_2", graph="default-delivery", after=frozenset({"ch_1"})),
    }
    reader.held_events = {"evt_1": HeldEvent("worker-lost", "Worker lost.", NOW, "ch_1")}
    text = fixture(
        "  - {key: c, work: [hi], status: ready}\n  - {key: d, work: [i1], status: ready, after: [c]}\n",
        "defaults: {graph: default-delivery}\nevents:\n  - {kind: worker-lost, at: now, chunk: c}\n",
    )
    result = plan(text, reader)
    assert actions(result) == [
        ("chunk", "c", "unreconciled"),
        ("chunk", "d", "unchanged"),
        ("event", "a#1", "unchanged"),
    ]
    assert {difference.key for difference in result.differences} == {"c"}


def test_a_new_chunk_after_a_held_chunk_no_apply_recorded_waits_on_the_chunk_the_env_holds() -> None:
    reader = Reader(
        world(graphs={"default-delivery": structure()}, hub_items=frozenset({"hi"}), hub_item_chunks={"hi": "ch_1"})
    )
    reader.chunks = {"ch_1": held(paused=True, graph="default-delivery", work=(("hub", "7"),))}
    text = fixture(
        "  - {key: c, work: [hi], status: ready}\n  - {key: d, work: [i1], status: ready, after: [c]}\n",
        "defaults: {graph: default-delivery}\n",
    )
    result = plan(text, reader)
    assert actions(result) == [("chunk", "c", "unreconciled"), ("chunk", "d", "create")]
    given = inputs(identities={("chunk", "d"): "ch_2"}, graphs={"default-delivery": structure()})
    batch = ActivityRecords().compose(result.intentions, {}, given)
    [waits] = table(list(batch.rows), "chunk_dependencies")
    assert waits["prerequisite_chunk_id"] == "ch_1"


def _earlier(held_ids: frozenset[str]) -> Reader:
    """A tenant holding chunk ``c`` as an earlier apply recorded it, as ``ch_1``, and the runner ``box``."""
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    return Reader(world(chunks={"c": entry}, held=held_ids))


def test_an_event_may_name_a_chunk_and_runner_an_earlier_apply_wrote() -> None:
    reader = _earlier(frozenset({"ch_1"}))
    result = plan(events("  - {kind: worker-lost, at: now, chunk: c, runner: box}\n"), reader)
    assert actions(result) == [("event", "a#1", "create")]
    assert (reader.references.chunks, reader.references.runners) == (frozenset({"c"}), frozenset({"box"}))
    ledger = {
        ("t", kind, key, "hub"): LedgerEntry("t", kind, key, "hub", minted, None, "done", NOW.isoformat())
        for kind, key, minted in (("chunk", "c", "ch_1"), ("runner", "box", "rn_1"))
    }
    batch = ActivityRecords().compose(result.intentions, ledger, inputs(identities={("event", "a#1"): "evt_1"}))
    [written] = table(list(batch.rows), "event_log")
    assert (written["chunk_id"], written["runner_id"]) == ("ch_1", "rn_1")


def test_an_event_naming_a_recorded_chunk_the_store_lost_is_refused_at_its_line() -> None:
    text = events("  - {kind: worker-lost, at: now, chunk: c}\n")
    lost = "chunk c is recorded as ch_1 but the store lost it"
    refusal(text, rf"activity\.yaml:{line_of(text, 'worker-lost')}: {lost}", _earlier(frozenset()))


State = Literal["pending", "done"]


def _ledger(state: State, created: str = NOW.isoformat()) -> LedgerEntry:
    return LedgerEntry("t", "event", "a#1", "hub", "evt_1", None, state, created)


def _held_plan(
    state: State, held_event: HeldEvent | None, lines: str = "  - {kind: worker-lost, at: -1h}\n"
) -> ApplicationPlan:
    reader = Reader(world(events={"a#1": _ledger(state)}))
    if held_event is not None:
        reader.held_events = {"evt_1": held_event}
    result = plan(events(lines), reader)
    assert reader.asked_events == [{"evt_1"}]
    return result


LOST = HeldEvent("worker-lost", "Worker lost.", NOW - HOUR)


def test_a_pending_event_the_store_holds_is_adopted_and_one_it_lacks_is_created_under_its_reserved_id() -> None:
    adopted = _held_plan("pending", LOST)
    assert actions(adopted) == [("event", "a#1", "adopt")]
    assert ActivityRecords().entropy(adopted.intentions, "t", {}) == ()
    earlier = (NOW - 3 * HOUR).isoformat()
    ledger = {("t", "event", "a#1", "hub"): _ledger("pending", earlier)}
    lacking = _held_plan("pending", None)
    assert actions(lacking) == [("event", "a#1", "create")]
    assert ActivityRecords().entropy(lacking.intentions, "t", ledger) == ()
    batch = ActivityRecords().compose(lacking.intentions, ledger, inputs())
    [written] = table(list(batch.rows), "event_log")
    assert (written["detail"], written["recorded_at"]) == ('{"fixture_event":"evt_1"}', NOW - 4 * HOUR)
    assert batch.entries == [_ledger("pending", earlier)]


def test_a_done_event_whose_row_is_gone_is_created_again_under_a_new_id() -> None:
    result = _held_plan("done", None)
    assert actions(result) == [("event", "a#1", "create")]
    ledger = {("t", "event", "a#1", "hub"): _ledger("done")}
    assert ActivityRecords().entropy(result.intentions, "t", ledger) == (EntropyNeed("event", "a#1", "evt", False),)


def test_a_held_event_is_compared_on_its_declared_fields_and_an_absolute_time() -> None:
    assert actions(_held_plan("done", LOST)) == [("event", "a#1", "unchanged")]
    moved = HeldEvent("worker-lost", "Gone.", NOW - 5 * HOUR, chunk="z", runner="box")
    assert actions(_held_plan("done", moved)) == [("event", "a#1", "unchanged")]
    declared = "  - {kind: worker-lost, at: '2026-06-01T11:00:00Z', message: Lost it., runner: box}\n"
    result = _held_plan("done", moved, declared)
    assert actions(result) == [("event", "a#1", "unreconciled")]
    assert [(d.field, d.env, d.fixture) for d in result.differences] == [
        ("message", "Gone.", "Lost it."),
        ("at", (NOW - 5 * HOUR).isoformat(), "2026-06-01T11:00:00Z"),
    ]


def test_a_held_event_repointed_at_another_chunk_or_runner_is_unreconciled() -> None:
    chunk = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    reader = Reader(world(events={"a#1": _ledger("done")}, chunks={"c": chunk}, held=frozenset({"ch_1"})))
    reader.held_events = {"evt_1": HeldEvent("worker-lost", "Worker lost.", NOW, chunk="z", runner="away")}
    result = plan(events("  - {kind: worker-lost, at: now, chunk: c, runner: box}\n"), reader)
    assert actions(result) == [("event", "a#1", "unreconciled")]
    assert [(d.field, d.env, d.fixture) for d in result.differences] == [("chunk", "z", "c"), ("runner", "away", "box")]


def test_a_generated_event_is_compared_on_kind_and_message_alone() -> None:
    lines = "generate: {count: 1, over: 1d, severities: {critical: 1.0}}\n"
    reader = Reader(world())
    [generated] = plan(fixture("", lines), reader).intentions
    entry = LedgerEntry("t", "event", "a#generated-1", "hub", "evt_1", None, "done", NOW.isoformat())
    record = cast(PlannedEvent, generated.context["record"])
    for kind, action in ((record.kind, "unchanged"), ("flow-landed", "unreconciled")):
        reader = Reader(world(events={"a#generated-1": entry}))
        reader.held_events = {"evt_1": HeldEvent(kind, record.message, NOW - 30 * HOUR)}
        assert actions(plan(fixture("", lines), reader)) == [("event", "a#generated-1", action)]


def _usage(**changes: Any) -> HeldUsage:
    defaults: dict[str, Any] = {
        "kind": "spawn",
        "node": "build",
        "model": "m",
        "input_tokens": 10,
        "output_tokens": 2,
        "cache_read_tokens": 0,
        "cache_create_tokens": 0,
        "cost_usd": 0.5,
        "estimated_cost_usd": None,
    }
    return HeldUsage(**{**defaults, **changes})


def _comparing(usage: str, rows: tuple[HeldUsage, ...]) -> ApplicationPlan:
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    reader = Reader(world(chunks={"c": entry}, held=frozenset({"ch_1"})))
    reader.chunks = {"ch_1": held(runner="box", live_route=True, path=("build",), usage=rows)}
    return plan(fixture(f"  - {{key: c, work: [i1], status: running, node: build, runner: box{usage}}}\n"), reader)


def test_a_held_chunks_usage_is_compared_only_when_declared_in_order_on_every_field_but_time() -> None:
    assert _comparing("", (_usage(model="other"),)).differences == ()
    assert _comparing(f", usage: [{row()}]", (_usage(),)).differences == ()
    changed = _comparing(f", usage: [{row()}]", (_usage(model="other", cost_usd=None),))
    assert [(d.field, d.env, d.fixture) for d in changed.differences] == [
        ("usage.0.model", "other", "m"),
        ("usage.0.cost_usd", None, 0.5),
    ]
    counted = _comparing(f", usage: [{row()}]", (_usage(), _usage()))
    assert [(d.field, d.env, d.fixture) for d in counted.differences] == [("usage", "2 rows", "1 rows")]


def test_generated_usage_differs_as_one_difference_however_many_rows_differ() -> None:
    planned = _comparing(f", usage: {HOURLY}", ())
    assert [(d.field, d.env) for d in planned.differences] == [("usage", "0 rows")]
    rows = tuple(_usage(model="other") for _ in range(3))
    [difference] = _comparing(f", usage: {HOURLY}", rows).differences
    assert (difference.field, difference.env, difference.fixture) == ("usage", "3 of 3 rows differ", "generated usage")
