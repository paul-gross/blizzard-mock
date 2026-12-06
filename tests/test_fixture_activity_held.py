"""A held chunk read back from its fact rows: the status, node, and runner the hub would derive."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from blizzard_mock.mock_data.domain.fixture.activity.held import derive_status, held_chunk

T0 = datetime(2026, 6, 1, tzinfo=UTC)
CHUNK = {"chunk_id": "ch_1", "graph_id": "g", "project_id": "pj", "urgency_id": "ug"}


def read(rows: Mapping[str, Sequence[Mapping[str, object]]], **kwargs: Any) -> str:
    held = held_chunk(CHUNK, rows, runner_keys={"rn_1": "box"}, **kwargs)
    return derive_status(held, hub_node=False)


def test_a_chunk_with_no_facts_is_untouched_and_rests_not_ready() -> None:
    held = held_chunk(CHUNK, {}, runner_keys={})
    assert (held.touched, derive_status(held, hub_node=False)) == (False, "not_ready")


def test_the_hubs_precedence_orders_stopped_over_done_over_escalation_over_questions_over_pause() -> None:
    base: dict[str, list[dict[str, Any]]] = {
        "chunk_promoted": [{"promoted_at": T0}],
        "chunk_pause_facts": [{"paused": True, "set_at": T0}],
    }
    assert read(base) == "paused"
    asked = {**base, "questions": [{"question_id": "q1"}]}
    assert read(asked) == "waiting_on_human"
    assert read(asked, answered=frozenset({"q1"})) == "paused"
    escalated = {**asked, "escalations": [{"recorded_at": T0}]}
    assert read(escalated) == "needs_human"
    done = {**escalated, "transitions": [{"to_node_id": "done", "recorded_at": T0, "epoch": 1}]}
    assert read(done) == "done"
    assert read({**done, "chunk_stopped": [{"stopped_at": T0}]}) == "stopped"


def test_a_later_lease_supersedes_an_escalation_and_a_later_pause_fact_lifts_a_pause() -> None:
    rows: dict[str, list[dict[str, Any]]] = {
        "chunk_promoted": [{"promoted_at": T0}],
        "escalations": [{"recorded_at": T0}],
        "lease_facts": [{"epoch": 2, "runner_id": "rn_1", "minted_at": T0 + timedelta(minutes=1)}],
        "chunk_pause_facts": [{"paused": True, "set_at": T0}, {"paused": False, "set_at": T0 + timedelta(seconds=1)}],
    }
    assert read(rows) == "ready"


def test_a_live_route_makes_a_chunk_running_and_names_its_runner_by_key() -> None:
    rows: dict[str, list[dict[str, Any]]] = {
        "route_created": [{"runner_id": "rn_1", "seq": 1}],
        "route_released": [],
    }
    held = held_chunk(CHUNK, rows, runner_keys={"rn_1": "box"})
    assert (derive_status(held, hub_node=False), held.runner) == ("running", "box")
    released = held_chunk(CHUNK, {**rows, "route_released": [{"seq": 3}]}, runner_keys={"rn_1": "box"})
    assert derive_status(released, hub_node=False) == "not_ready"


def test_an_unpromoted_chunk_whose_newest_movement_enters_a_hub_node_is_delivering_once_promoted() -> None:
    rows: dict[str, list[dict[str, Any]]] = {"chunk_promoted": [{"promoted_at": T0}]}
    held = held_chunk(CHUNK, rows, runner_keys={})
    assert derive_status(held, hub_node=True) == "delivering"
    assert held.node_id is None
