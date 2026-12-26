"""The activity kind's rows: the facts each status derives from, ids that survive a retry, and one column set per
table."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.activity import ActivityRecords, HeldRunner
from blizzard_mock.mock_data.domain.fixture.application import Intention
from blizzard_mock.mock_data.domain.fixture.persistence import EntropyNeed, ForgePull, LedgerEntry, StoreInputs
from tests.test_fixture_activity import NOW, fixture, plan, structure

HOUR = timedelta(hours=1)
GRAPH = replace(structure(), graph_id="gr_1")


def inputs(**changes: Any) -> StoreInputs:
    defaults: dict[str, Any] = {
        "tenant": "t",
        "instant": NOW,
        "identities": {
            ("runner", "box"): "rn_box",
            ("person", "dana"): "usr_dana",
            **{("chunk", key): f"ch_{key}" for key in "abcdefg"},
        },
        "token_hashes": {("chunk", key): f"hash_{key}" for key in "abcdefg"},
        "hub_ids": {("project", "default"): "pj", ("source", "gh"): "src", ("urgency", "standard"): "ug"},
        "issue_ids": {f"i{n}": f"o/r#{n}" for n in range(1, 8)},
        "graphs": {"review-gated": GRAPH},
    }
    return StoreInputs(**{**defaults, **changes})


def compose(chunks: str, runners: Mapping[str, HeldRunner] | None = None, **changes: Any) -> list[FactRow]:
    state = inputs(**changes)
    world_changes: dict[str, Any] = {} if runners is None else {"runners": runners}
    batch = ActivityRecords().compose(plan(fixture(chunks), **world_changes).intentions, {}, state)
    return list(batch.rows)


def table(rows: list[FactRow], name: str) -> list[dict[str, object]]:
    return [dict(row.values) for row in rows if row.table == name]


def tables(rows: list[FactRow]) -> set[str]:
    return {row.table for row in rows}


def test_a_not_ready_chunk_is_a_row_and_its_work_ref_and_a_ready_one_is_promoted_too() -> None:
    rows = compose("  - {key: a, work: [i1], status: not_ready}\n  - {key: b, work: [i2], status: ready}\n")
    assert tables(rows) == {"chunks", "chunk_work_refs", "chunk_promoted"}
    [first, second] = table(rows, "chunks")
    assert (first["chunk_id"], first["graph_id"], first["project_id"], first["urgency_id"]) == (
        "ch_a",
        "gr_1",
        "pj",
        "ug",
    )
    assert second["minted_at"] == NOW
    assert table(rows, "chunk_work_refs") == [
        {"chunk_id": "ch_a", "source": "src", "ref": "1"},
        {"chunk_id": "ch_b", "source": "src", "ref": "2"},
    ]
    assert [row["chunk_id"] for row in table(rows, "chunk_promoted")] == ["ch_b"]


def test_a_running_chunk_holds_a_lease_its_epoch_owner_and_a_live_route_with_a_token() -> None:
    rows = compose("  - {key: a, work: [i1], status: running, node: build, runner: box}\n")
    [lease] = table(rows, "lease_facts")
    assert (lease["epoch"], lease["runner_id"]) == (1, "rn_box")
    [owner] = table(rows, "epoch_owners")
    assert (owner["epoch"], owner["runner_id"]) == (1, "rn_box")
    [route] = table(rows, "route_created")
    assert (route["runner_id"], route["workspace_id"], route["seq"]) == ("rn_box", "box", 1)
    [token] = table(rows, "route_token_minted")
    assert (token["token_hash"], token["seq"]) == ("hash_a", 2)
    assert not table(rows, "route_released")
    assert not table(rows, "transitions")


def test_a_chunks_environments_are_its_live_routes_in_order_and_its_wanted_count() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: paused, node: build, runner: box, environments: [e2, e1], "
        "paused: {at: -1h, by: dana}}\n"
        "  - {key: b, work: [i2], status: running, node: build, runner: box}\n",
        runners={"box": HeldRunner(frozenset({"default"}), frozenset(), claim_limits={"box": 2})},
    )
    first, second = table(rows, "route_created")
    assert table(rows, "route_environments") == [
        {"route_id": first["route_id"], "environment_id": "e2"},
        {"route_id": first["route_id"], "environment_id": "e1"},
    ]
    assert [chunk.get("environments_wanted") for chunk in table(rows, "chunks")] == [2, None]
    assert (first["workspace_id"], second["workspace_id"]) == ("box", "box")


def test_a_hosted_runners_route_is_recorded_in_the_workspace_it_binds_the_project_to() -> None:
    hosted = HeldRunner(frozenset({"default"}), frozenset(), {"default": "rack-ws"})
    text = fixture("  - {key: a, work: [i1], status: running, node: build, runner: box, environments: [e1]}\n")
    intentions = plan(text, runners={"box": hosted}).intentions
    rows = ActivityRecords().compose(intentions, {}, inputs()).rows
    [route] = table(list(rows), "route_created")
    assert route["workspace_id"] == "rack-ws"


def test_the_first_visit_away_from_the_entry_node_is_reached_by_a_transition_with_no_origin() -> None:
    rows = compose("  - {key: a, work: [i1], status: running, node: signoff, runner: box}\n")
    [transition] = table(rows, "transitions")
    assert (transition["from_node_id"], transition["to_node_id"], transition["epoch"]) == (None, "signoff", 1)
    assert transition["runner_id"] == "rn_box"


def test_a_done_chunks_visits_each_hold_their_own_epoch_and_the_hub_owns_a_hub_nodes() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: done, runner: box, history: [{node: build, at: -3h}, "
        "{node: signoff, at: -2h}, {node: deliver, at: -1h}]}\n"
    )
    assert [(row["epoch"], row["runner_id"]) for row in table(rows, "lease_facts")] == [
        (1, "rn_box"),
        (2, "rn_box"),
        (3, "hub"),
    ]
    assert [(row["epoch"], row["runner_id"]) for row in table(rows, "epoch_owners")] == [
        (1, "rn_box"),
        (2, "rn_box"),
        (3, None),
    ]
    assert [
        (row["from_node_id"], row["to_node_id"], row["choice_name"], row["epoch"], row["runner_id"])
        for row in table(rows, "transitions")
    ] == [
        ("build", "signoff", "built", 1, "rn_box"),
        ("signoff", "deliver", "approve", 2, "rn_box"),
        ("deliver", "done", "landed", 3, "hub"),
    ]
    ended = table(rows, "transitions")[-1]["recorded_at"]
    assert ended == NOW - HOUR + timedelta(seconds=1)
    [landed] = table(rows, "delivery_landed")
    assert landed["landed_at"] == ended
    [closure] = table(rows, "work_item_closures")
    assert (closure["source"], closure["ref"], closure["outcome"]) == ("src", "1", "closed")
    [created] = table(rows, "route_created")
    [released] = table(rows, "route_released")
    assert (created["created_at"], released["released_at"], released["cause"]) == (NOW - HOUR, ended, "hub-step")
    assert table(rows, "chunks")[0]["minted_at"] == NOW - 3 * HOUR


def test_a_declared_mint_dates_the_chunk_its_promotion_and_the_claim_of_a_chunk_that_has_not_moved() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: ready, minted: -3h}\n"
        "  - {key: b, work: [i2], status: running, node: build, runner: box, minted: -2h}\n"
        "  - {key: c, work: [i3], status: ready}\n"
    )
    minted = {row["chunk_id"]: row["minted_at"] for row in table(rows, "chunks")}
    assert minted == {"ch_a": NOW - 3 * HOUR, "ch_b": NOW - 2 * HOUR, "ch_c": NOW}
    promoted = {row["chunk_id"]: row["promoted_at"] for row in table(rows, "chunk_promoted")}
    assert promoted == minted
    [lease] = [row for row in table(rows, "lease_facts") if row["chunk_id"] == "ch_b"]
    assert lease["minted_at"] == NOW - 2 * HOUR + timedelta(seconds=1)


def test_a_done_chunk_with_no_history_ends_by_one_transition_with_no_origin() -> None:
    rows = compose("  - {key: a, work: [i1], status: done}\n")
    [transition] = table(rows, "transitions")
    assert (transition["from_node_id"], transition["to_node_id"], transition["runner_id"]) == (None, "done", "hub")
    assert [row["epoch"] for row in table(rows, "lease_facts")] == [1]
    assert not table(rows, "route_created")


def test_a_stopped_or_paused_chunk_at_the_entry_node_with_no_runner_has_not_moved() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: stopped, node: build, stopped: {at: -1h, by: dana}}\n"
        "  - {key: b, work: [i2], status: paused, paused: {at: -2h, by: dana}}\n"
    )
    assert not table(rows, "transitions") and not table(rows, "lease_facts")
    assert table(rows, "chunk_stopped") == [{"chunk_id": "ch_a", "stopped_at": NOW - HOUR, "stopped_by": "usr_dana"}]
    assert table(rows, "chunk_pause_facts") == [
        {"chunk_id": "ch_b", "paused": True, "set_at": NOW - 2 * HOUR, "set_by": "usr_dana"}
    ]


def test_a_needs_human_chunk_carries_its_escalation_at_the_visits_epoch_and_a_live_route() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: needs_human, node: build, runner: box, "
        "escalation: {cause: forge-auth, at: -1h, detail: nope}}\n"
    )
    [escalation] = table(rows, "escalations")
    assert (escalation["cause"], escalation["detail"], escalation["epoch"]) == ("forge-auth", "nope", 1)
    assert escalation["recorded_at"] == NOW - HOUR
    assert [row["created_at"] for row in table(rows, "route_created")] == [NOW - HOUR]


def test_a_person_the_env_holds_but_the_ledger_lost_is_recorded_by_the_held_user_id() -> None:
    """After an env reset the ledger is gone but the user stays; the apply adopts the person with no minted id."""
    held = Intention("person", "dana", "adopt", {}, {"id": "usr_held", "membership_missing": False})
    identities = {key: value for key, value in inputs().identities.items() if key != ("person", "dana")}
    intentions = [
        held,
        *plan(fixture("  - {key: a, work: [i1], status: paused, paused: {at: -1h, by: dana}}\n")).intentions,
    ]
    batch = ActivityRecords().compose(intentions, {}, inputs(identities=identities))
    assert [row["set_by"] for row in table(list(batch.rows), "chunk_pause_facts")] == ["usr_held"]


def test_questions_and_a_gate_are_written_for_the_waiting_chunk_with_the_chunks_project() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: waiting_on_human, node: build, runner: box, questions: "
        "[{text: 'One?', at: -10m, options: [x, y]}, {text: 'Two?', at: -5m, answer: {text: 'Yes', by: dana, at: -1m}}]}\n"
        "  - {key: b, work: [i2], status: waiting_on_human, node: signoff, runner: box, decision: {}}\n"
        "  - {key: c, work: [i3], status: waiting_on_human, node: build, runner: box, "
        "decision: {imposed_by: box}}\n"
    )
    questions = table(rows, "questions")
    assert [(q["question"], q["epoch"], q["project_id"], q["runner_id"]) for q in questions] == [
        ("One?", 1, "pj", "rn_box"),
        ("Two?", 1, "pj", "rn_box"),
    ]
    [answer] = table(rows, "question_answers")
    assert (answer["answer"], answer["answered_by"], answer["answered_at"]) == (
        "Yes",
        "usr_dana",
        NOW - timedelta(minutes=1),
    )
    gate, imposed = table(rows, "decisions")
    # A graph's gate is stamped at the arriving transition's epoch, a runner's at the visit's own.
    assert (gate["node_name"], gate["epoch"], gate["imposed_by_runner_id"], gate["project_id"]) == (
        "signoff",
        1,
        None,
        "pj",
    )
    assert (imposed["node_name"], imposed["epoch"], imposed["imposed_by_runner_id"]) == ("build", 1, "rn_box")
    assert "approve" in str(gate["choices"])


def test_a_running_chunks_delivered_answer_is_delivered_a_second_after_it_is_given() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: running, node: build, runner: box, questions: "
        "[{text: 'One?', at: -10m, answer: {text: 'Yes', by: dana, at: -5m, delivered: true}}, "
        "{text: 'Two?', at: -4m, answer: {text: 'No', by: dana, at: -3m}}]}\n"
    )
    asked = table(rows, "questions")
    assert [(q["question"], q["epoch"], q["runner_id"]) for q in asked] == [
        ("One?", 1, "rn_box"),
        ("Two?", 1, "rn_box"),
    ]
    [delivery] = table(rows, "answer_deliveries")
    assert delivery["question_id"] == asked[0]["question_id"]
    assert delivery["delivered_at"] == NOW - timedelta(minutes=5) + timedelta(seconds=1)


def test_a_decision_after_history_is_stamped_at_the_arriving_transitions_epoch() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: waiting_on_human, node: signoff, runner: box, "
        "history: [{node: build, at: -2h}], decision: {}}\n"
    )
    [decision] = table(rows, "decisions")
    assert decision["epoch"] == 1
    assert table(rows, "lease_facts")[-1]["epoch"] == 2


def test_prerequisites_and_artifacts_are_written_with_ids_that_survive_a_retry() -> None:
    chunks = (
        "  - {key: a, work: [i1], status: ready}\n"
        "  - {key: b, work: [i2], status: running, node: build, runner: box, after: [a], "
        "artifacts: [{name: notes, kind: asset, node: build, content: hello}]}\n"
    )
    first, second = compose(chunks), compose(chunks)
    assert first == second
    [dependency] = table(first, "chunk_dependencies")
    assert (dependency["dependent_chunk_id"], dependency["prerequisite_chunk_id"]) == ("ch_b", "ch_a")
    [artifact] = table(first, "artifacts")
    assert (artifact["name"], artifact["data"], artifact["epoch"], artifact["seq"], artifact["kind"]) == (
        "notes",
        "hello",
        1,
        1,
        "asset",
    )
    assert artifact["produced_at"] == NOW
    assert str(artifact["artifact_id"]).startswith("art_")


def test_every_row_of_a_table_carries_the_same_columns() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: ready}\n"
        "  - {key: b, work: [i2], status: running, node: build, runner: box}\n"
        "  - {key: c, work: [i3], status: waiting_on_human, node: build, runner: box, questions: [{text: Q}]}\n"
        "  - {key: d, work: [i4], status: waiting_on_human, node: build, runner: box, questions: "
        "[{text: R, answer: {text: A, by: dana, at: -1m}}, {text: S}], after: [a]}\n"
    )
    columns: dict[str, set[frozenset[str]]] = {}
    for row in rows:
        columns.setdefault(row.table, set()).add(frozenset(row.values))
    assert all(len(shapes) == 1 for shapes in columns.values())


def test_a_chunk_minted_after_its_sources_link_is_moved_before_its_project_when_dated_and_to_the_link_when_not() -> (
    None
):
    link = NOW + timedelta(minutes=5)
    created = NOW - 30 * timedelta(minutes=1)
    changes: dict[str, Any] = {"project_created": {"pj": created}, "source_links": {("pj", "src"): link}}
    rows = compose(
        "  - {key: a, work: [i1], status: paused, node: build, paused: {at: -10m, by: dana}}\n"
        "  - {key: b, work: [i2], status: ready}\n",
        **changes,
    )
    dated, undated = table(rows, "chunks")
    assert dated["minted_at"] == created - timedelta(seconds=1)
    assert undated["minted_at"] == link
    assert [row["promoted_at"] for row in table(rows, "chunk_promoted")] == [created - timedelta(seconds=1), link]
    young = compose(
        "  - {key: a, work: [i1], status: ready}\n",
        project_created={"pj": NOW + timedelta(minutes=1)},
        source_links={("pj", "src"): link},
    )
    assert table(young, "chunks")[0]["minted_at"] == NOW


def test_chunks_declaring_a_mint_after_their_project_stay_apart_when_moved_before_it() -> None:
    created = NOW - 3 * HOUR
    rows = compose(
        "  - {key: a, work: [i1], status: ready, minted: -2h}\n  - {key: b, work: [i2], status: ready, minted: -1h}\n",
        project_created={"pj": created},
        source_links={("pj", "src"): NOW + timedelta(minutes=5)},
    )
    first, second = (row["minted_at"] for row in table(rows, "chunks"))
    assert isinstance(first, datetime) and isinstance(second, datetime)
    assert first < second < created
    assert second - first == HOUR
    assert [row["promoted_at"] for row in table(rows, "chunk_promoted")] == [first, second]


def test_entropy_asks_for_a_chunk_id_and_a_token_only_where_a_route_may_be_live() -> None:
    items = plan(
        fixture(
            "  - {key: a, work: [i1], status: ready}\n  - {key: b, work: [i2], status: running, node: build, runner: box}\n"
        )
    ).intentions
    assert ActivityRecords().entropy(items, "t", {}) == (
        EntropyNeed("chunk", "a", "ch", False),
        EntropyNeed("chunk", "b", "ch", True),
    )
    pending = {
        ("t", "chunk", "a", "hub"): LedgerEntry("t", "chunk", "a", "hub", "ch_a", None, "pending", NOW.isoformat())
    }
    reserved = plan(
        fixture("  - {key: a, work: [i1], status: ready}\n"), chunks={"a": pending[("t", "chunk", "a", "hub")]}
    )
    assert ActivityRecords().entropy(reserved.intentions, "t", pending) == ()


def test_the_ledger_reserves_each_chunk_pending_and_keeps_a_retrys_original_time() -> None:
    earlier = (NOW - HOUR).isoformat()
    previous = LedgerEntry("t", "chunk", "a", "hub", "ch_a", None, "pending", earlier)
    ledger = {("t", "chunk", "a", "hub"): previous}
    items = plan(fixture("  - {key: a, work: [i1], status: ready}\n"), chunks={"a": previous}).intentions
    batch = ActivityRecords().compose(items, ledger, inputs())
    assert batch.entries == [LedgerEntry("t", "chunk", "a", "hub", "ch_a", None, "pending", earlier)]
    assert table(list(batch.rows), "chunks")[0]["minted_at"] == NOW - HOUR


def test_a_stopped_chunk_a_runner_claimed_holds_a_route_the_stop_released() -> None:
    rows = compose(
        "  - {key: a, work: [i1], status: stopped, node: build, runner: box, stopped: {at: -1h, by: dana}}\n"
    )
    [route] = table(rows, "route_created")
    [released] = table(rows, "route_released")
    assert route["runner_id"] == "rn_box"
    assert (released["released_at"], released["cause"], released["seq"]) == (NOW - HOUR, "stop", 3)
    assert table(rows, "route_token_minted")


def _adopted(
    chunk: str, found: Mapping[str, Any] | None = None, **changes: Any
) -> tuple[list[FactRow], list[LedgerEntry]]:
    from tests.test_fixture_activity import (
        BACKLOG_HUB_ITEM,
        ActivityHandler,
        Reader,
        document,
        plan_with_backlog,
        world,
    )

    handlers: Any = {
        "activity": ActivityHandler(
            Reader(world(graphs={"default": structure()}, hub_items=frozenset({"hi"}), **(found or {})))
        )
    }
    documents = [
        document(BACKLOG_HUB_ITEM, "backlog.yaml"),
        document(fixture(chunk, "defaults: {graph: default}\n")),
    ]
    intentions = plan_with_backlog(documents, handlers).intentions
    state = inputs(
        graphs={"default": GRAPH},
        hub_item_chunks={"hi": "ch_hub"},
        hub_item_refs={"hi": "12"},
        token_hashes={("chunk", "a"): "hash_a"},
        **changes,
    )
    batch = ActivityRecords().compose(intentions, {}, state)
    return list(batch.rows), list(batch.entries)


def test_a_hub_items_chunk_gets_its_state_but_not_a_second_chunk_or_work_ref() -> None:
    rows, entries = _adopted("  - {key: a, work: [hi], status: running, node: build, runner: box}\n")
    assert not table(rows, "chunks") and not table(rows, "chunk_work_refs")
    assert {row.values["chunk_id"] for row in rows if "chunk_id" in row.values} == {"ch_hub"}
    assert [row["runner_id"] for row in table(rows, "route_created")] == ["rn_box"]
    assert entries == [LedgerEntry("t", "chunk", "a", "hub", "ch_hub", None, "pending", NOW.isoformat())]


def test_a_done_hub_items_chunk_leaves_a_pending_close_intent_and_no_closure() -> None:
    rows, _ = _adopted("  - {key: a, work: [hi], status: done}\n")
    assert not table(rows, "work_item_closures")
    [intent] = table(rows, "close_intents")
    assert (intent["chunk_id"], intent["source"], intent["ref"], intent["retired_at"]) == ("ch_hub", "hub", "12", None)
    assert table(rows, "delivery_landed")


def test_a_hub_items_chunk_not_done_with_a_landing_leaves_a_pending_close_intent_and_no_closure() -> None:
    from tests.test_fixture_activity_delivery import DELIVERY

    rows, _ = _adopted(
        "  - {key: a, work: [hi], repositories: [r, w], status: delivering, node: deliver, runner: box, "
        "pull_requests: [{repo: r, branch: feat, state: merged, at: -1h}, {repo: w, branch: feat, state: open}]}\n",
        DELIVERY,
        pulls={"a/o/r": ForgePull(41, "head", "merge"), "a/o/w": ForgePull(42, "head")},
    )
    assert not table(rows, "work_item_closures")
    [intent] = table(rows, "close_intents")
    assert (intent["source"], intent["ref"], intent["enqueued_at"], intent["retired_at"]) == (
        "hub",
        "12",
        NOW - HOUR,
        None,
    )
