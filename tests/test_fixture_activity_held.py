"""A held chunk read back from its fact rows: the status, node, and runner the hub would derive."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from blizzard_mock.mock_data.domain.fixture.activity.held import Names, derive_status, held_chunk

T0 = datetime(2026, 6, 1, tzinfo=UTC)
CHUNK = {"chunk_id": "ch_1", "graph_id": "g", "project_id": "pj", "urgency_id": "ug"}


NAMES = Names(
    nodes={"n1": ("build", "runner"), "n2": ("deliver", "hub")},
    graphs={"g": ("gated", "n1")},
    runners={"rn_1": "box"},
)


def read(rows: Mapping[str, Sequence[Mapping[str, object]]]) -> str:
    return derive_status(held_chunk(CHUNK, rows, NAMES))


def move(source: str | None, target: str, minutes: int, choice: str | None = None) -> dict[str, Any]:
    at = T0 + timedelta(minutes=minutes)
    return {"from_node_id": source, "to_node_id": target, "choice_name": choice, "recorded_at": at, "epoch": 1}


def test_a_chunk_with_no_facts_is_untouched_and_rests_not_ready() -> None:
    held = held_chunk(CHUNK, {}, NAMES)
    assert (held.touched, held.node, derive_status(held)) == (False, "build", "not_ready")


def test_the_hubs_precedence_orders_completed_over_stopped_over_done_over_escalation_over_questions_over_pause() -> (
    None
):
    base: dict[str, list[dict[str, Any]]] = {
        "chunk_promoted": [{"promoted_at": T0}],
        "chunk_pause_facts": [{"paused": True, "set_at": T0, "set_by": "dana"}],
    }
    assert read(base) == "paused"
    asked = {**base, "questions": [{"question_id": "q1", "question": "Q", "options": "[]", "asked_at": T0}]}
    assert read(asked) == "waiting_on_human"
    answer = {"question_id": "q1", "answer": "A", "answered_by": "dana", "answered_at": T0}
    assert read({**asked, "question_answers": [answer]}) == "paused"
    escalated = {**asked, "escalations": [{"recorded_at": T0, "cause": "spend-cap", "detail": None}]}
    assert read(escalated) == "needs_human"
    done = {**escalated, "transitions": [move("n1", "done", 0)]}
    assert read(done) == "done"
    stopped = {**done, "chunk_stopped": [{"stopped_at": T0, "stopped_by": "dana"}]}
    assert read(stopped) == "stopped"
    assert read({**stopped, "chunk_completed": [{"completed_at": T0}]}) == "done"


def test_an_answer_with_a_delivery_row_reads_back_delivered() -> None:
    asked = {"question_id": "q1", "question": "Q", "options": "[]", "asked_at": T0}
    answer = {"question_id": "q1", "answer": "A", "answered_by": "dana", "answered_at": T0}
    rows = {"questions": [asked], "question_answers": [answer]}
    [held] = held_chunk(CHUNK, rows, NAMES).questions
    assert held.answer is not None and not held.answer.delivered
    [held] = held_chunk(CHUNK, {**rows, "answer_deliveries": [{"question_id": "q1"}]}, NAMES).questions
    assert held.answer is not None and held.answer.delivered


def test_a_later_lease_supersedes_an_escalation_and_a_later_pause_fact_lifts_a_pause() -> None:
    rows: dict[str, list[dict[str, Any]]] = {
        "chunk_promoted": [{"promoted_at": T0}],
        "escalations": [{"recorded_at": T0, "cause": "spend-cap", "detail": None}],
        "lease_facts": [{"epoch": 2, "runner_id": "rn_1", "minted_at": T0 + timedelta(minutes=1)}],
        "chunk_pause_facts": [
            {"paused": True, "set_at": T0, "set_by": "dana"},
            {"paused": False, "set_at": T0 + timedelta(seconds=1), "set_by": "dana"},
        ],
    }
    assert read(rows) == "ready"


def test_a_live_route_makes_a_chunk_running_and_names_its_runner_by_key() -> None:
    rows: dict[str, list[dict[str, Any]]] = {
        "route_created": [{"runner_id": "rn_1", "seq": 1}],
        "route_released": [],
    }
    held = held_chunk(CHUNK, rows, NAMES)
    assert (derive_status(held), held.runner) == ("running", "box")
    assert read({**rows, "route_released": [{"seq": 3}]}) == "not_ready"


def test_an_unpromoted_chunk_whose_newest_movement_enters_a_hub_node_is_delivering_once_promoted() -> None:
    rows: dict[str, list[dict[str, Any]]] = {"chunk_promoted": [{"promoted_at": T0}]}
    held = held_chunk(CHUNK, {**rows, "transitions": [move("n1", "n2", 0)]}, NAMES)
    assert (derive_status(held), held.node) == ("delivering", "deliver")


def test_a_migration_newer_than_the_terminal_transition_supersedes_done() -> None:
    migration = {"landed_node_id": None, "recorded_at": T0 + timedelta(minutes=1), "epoch": 2}
    rows: dict[str, list[dict[str, Any]]] = {
        "chunk_promoted": [{"promoted_at": T0}],
        "transitions": [move("n1", "done", 0)],
        "chunk_migrations": [migration],
    }
    held = held_chunk(CHUNK, rows, NAMES)
    assert (derive_status(held), held.node) == ("ready", "build")


def test_the_transitions_read_back_as_the_nodes_visited_and_the_choices_out_of_them() -> None:
    rows = {"transitions": [move("n1", "n2", 0, "built"), move("n2", "done", 1, "landed")]}
    held = held_chunk(CHUNK, rows, NAMES)
    assert (held.path, held.choices, held.done_from) == (("build", "deliver"), ("built", "landed"), "deliver")


def test_the_live_routes_environments_read_back_in_the_order_recorded() -> None:
    routes = [
        {"route_id": "rt_old", "runner_id": "rn_1", "seq": 1},
        {"route_id": "rt_live", "runner_id": "rn_1", "seq": 3},
    ]
    environments = [
        {"id": 3, "route_id": "rt_live", "environment_id": "e1"},
        {"id": 1, "route_id": "rt_old", "environment_id": "e0"},
        {"id": 2, "route_id": "rt_live", "environment_id": "e2"},
    ]
    rows = {"route_created": routes, "route_released": [{"seq": 2}], "route_environments": environments}
    assert held_chunk(CHUNK, rows, NAMES).environments == ("e2", "e1")
    assert held_chunk(CHUNK, {**rows, "route_released": [{"seq": 4}]}, NAMES).environments == ()
