"""Activity planning against read-only snapshots: the step-3 refusals at their line, creation, and the later
slices' fields refused as not yet applied before any read."""

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from blizzard_mock.mock_data.domain.fixture.activity import ActivityHandler, ActivitySnapshot, HeldRunner
from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    Document,
    plan_application,
    validate_application,
)
from blizzard_mock.mock_data.domain.fixture.graph_structure import GraphStructure, structure_of_definition
from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture
from blizzard_mock.mock_data.internal.fixture_locations import fixture_locations

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)

GATED = {
    "name": "review-gated",
    "entry": "build",
    "nodes": {
        "build": {
            "executor": "runner",
            "judgement": {"choices": {"built": {"to": "signoff"}, "blocked": {"to": "escalate"}}},
        },
        "signoff": {
            "executor": "runner",
            "judgement": {"by": "human", "choices": {"approve": {"to": "deliver"}, "rework": {"to": "build"}}},
        },
        "deliver": {
            "executor": "hub",
            "action": "land",
            "judgement": {
                "choices": {"landed": {"to": "done"}, "conflict": {"to": "build"}, "failure": {"to": "build"}}
            },
        },
        "twice": {
            "executor": "runner",
            "judgement": {"choices": {"a": {"to": "done"}, "b": {"to": "done"}}},
        },
    },
}


class Reader:
    def __init__(self, snapshot: ActivitySnapshot) -> None:
        self.value = snapshot
        self.calls = 0
        self.probed: list[Mapping[str, str]] = []
        self.states: Mapping[str, str] | None = None
        self.holders: Mapping[tuple[str, str], str] = {}

    def snapshot(self, graphs: frozenset[str]) -> ActivitySnapshot:
        self.calls += 1
        return self.value

    def issue_states(self, issues: Mapping[str, str]) -> Mapping[str, str]:
        self.probed.append(dict(issues))
        return dict.fromkeys(issues, "closed") if self.states is None else self.states

    def live_holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], str]:
        return self.holders


def structure() -> GraphStructure:
    found = structure_of_definition(GATED)
    assert found is not None
    return found


def world(**changes: Any) -> ActivitySnapshot:
    issues = {name: f"o/r#{number}" for number, name in enumerate(["i1", "i2", "i3", "i4", "i5"], start=1)}
    defaults: dict[str, Any] = {
        "instant": NOW,
        "graphs": {"review-gated": structure()},
        "projects": {"default": frozenset({"gh"}), "other": frozenset({"gh"})},
        "sources": {"gh": "o/r"},
        "repositories": {"r": "o/r"},
        "urgencies": frozenset({"standard"}),
        "runners": {
            "box": HeldRunner(frozenset({"default"}), frozenset({"build"})),
            "away": HeldRunner(frozenset({"other"}), frozenset()),
        },
        "people": {"dana": "dana"},
        "issues": issues,
    }
    return ActivitySnapshot(**{**defaults, **changes})


def document(text: str, source: str = "activity.yaml") -> Document:
    fixture = parse_fixture(text, source, {})
    lines = fixture_locations(text, source).lines

    def line_for(parts: tuple[str | int, ...]) -> int:
        while parts not in lines and parts:
            parts = parts[:-1]
        return lines.get(parts, 1)

    return Document(source, fixture, line_for)


def fixture(chunks: str, head: str = "defaults: {graph: review-gated}\n") -> str:
    return f"fixture: 1\nkind: activity\nname: a\n{head}" + (f"chunks:\n{chunks}" if chunks else "")


def plan(text: str, reader: Reader | None = None, **changes: Any) -> ApplicationPlan:
    reader = reader or Reader(world(**changes))
    return plan_application([document(text)], {"activity": ActivityHandler(reader)})


def refusal(text: str, match: str, reader: Reader | None = None, **changes: Any) -> None:
    with pytest.raises(ApplicationRefusal, match=match):
        plan(text, reader, **changes)


def line_of(text: str, needle: str) -> int:
    return next(index for index, line in enumerate(text.splitlines(), 1) if needle in line)


CHUNKS = """\
  - {key: nr, work: [i1], status: not_ready}
  - {key: rd, work: [i2], status: ready, after: [nr]}
  - {key: rn, work: [i3], status: running, node: build, runner: box}
  - {key: ps, work: [i4], status: paused, paused: {at: -1h, by: dana}}
  - {key: wq, work: [i5], status: waiting_on_human, node: build, runner: box, questions: [{text: "Which way?", at: -10m}]}
"""


def test_a_chunk_in_each_status_is_planned_for_creation() -> None:
    result = plan(fixture(CHUNKS))
    assert [(item.kind, item.key, item.action) for item in result.intentions] == [
        ("chunk", key, "create") for key in ("nr", "rd", "rn", "ps", "wq")
    ]
    assert result.differences == ()


@pytest.mark.parametrize(
    ("chunk", "field"),
    [
        ("{key: c, work: [i1], status: ready, pull_requests: [{repo: r, branch: b, state: open}]}", "pull_requests"),
        (
            "{key: c, work: [i1], status: ready, artifacts: [{name: x, kind: git_commit, node: build, repo: r, "
            "branch: b}]}",
            "git_commit artifacts",
        ),
        ("{key: c, work: [i1], status: ready, bounces: [{cause: conflict, at: -1h}]}", "bounces"),
        ("{key: c, work: [i1], status: delivering, node: deliver, runner: box}", "status delivering"),
        (
            "{key: c, work: [i1], status: needs_human, node: build, runner: box, "
            "escalation: {cause: bounce-cap, at: -1h}}",
            "escalation cause bounce-cap",
        ),
        ("{key: c, work: [i1], status: running, node: build, runner: self}", "runner self"),
        (
            "{key: c, work: [i1], status: running, node: build, runner: box, transcript: {generate: {turns: 2}}}",
            "transcript",
        ),
        (
            "{key: c, work: [i1], status: needs_human, node: build, runner: box, escalation: {cause: spend-cap, "
            "at: -1h}, takeover: {by: dana, at: -1m}}",
            "takeover",
        ),
        (
            "{key: c, work: [i1], status: running, node: build, runner: box, usage: [{kind: spawn, node: build, "
            "model: m, input_tokens: 1, output_tokens: 1, cost_usd: 1.0}]}",
            "usage",
        ),
    ],
)
def test_a_later_slices_chunk_field_is_refused_at_its_line_before_any_read(chunk: str, field: str) -> None:
    text = fixture(f"  - {chunk}\n")
    reader = Reader(world())
    with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:\d+: {field} is not yet applied"):
        validate_application([document(text)], {"activity": ActivityHandler(reader)})
    assert reader.calls == 0


def test_events_and_generate_are_refused_as_not_yet_applied() -> None:
    for head, field in (
        ("events: [{kind: needs-human, at: now}]\n", "events"),
        ("generate: {count: 3, over: 1d, severities: {info: 1.0}}\n", "generate"),
    ):
        with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:4: {field} is not yet applied"):
            plan(fixture("", head))


def refuses(chunk: str, match: str, **changes: Any) -> None:
    text = fixture(chunk if chunk.endswith("\n") else chunk + "\n")
    refusal(text, match, **changes)


def test_every_refusal_beyond_the_models_names_its_file_and_line() -> None:
    cases = [
        (
            "  - {key: c, work: [i1], status: waiting_on_human, node: build, runner: box, questions: "
            "[{text: Q, answer: {text: A, by: dana, at: -1m}}]}",
            "every question is answered",
        ),
        ("  - {key: c, work: [i1], status: running, node: deliver, runner: box}", "derives delivering"),
        ("  - {key: c, work: [i1], status: running, node: build, runner: ghost}", "unresolved runner reference ghost"),
        ("  - {key: c, work: [i1], status: running, node: build, runner: away}", "does not serve project default"),
        (
            "  - {key: c, work: [i1], status: needs_human, node: build, escalation: {cause: spend-cap, at: -1h}}",
            "needs a runner",
        ),
        ("  - {key: c, work: [i1], status: paused, node: signoff, paused: {at: -1h, by: dana}}", "needs a runner"),
        (
            "  - {key: c, work: [i1], status: done, runner: box, history: [{node: build, at: -2h}, "
            "{node: signoff, at: -1h, choice: nope}]}",
            "choice nope is not a choice",
        ),
        (
            "  - {key: c, work: [i1], status: done, runner: box, history: [{node: build, at: -2h, choice: blocked}, "
            "{node: signoff, at: -1h}]}",
            "does not lead to signoff",
        ),
        (
            "  - {key: c, work: [i1], status: done, runner: box, history: [{node: twice, at: -1h}]}",
            "all lead to done",
        ),
        (
            "  - {key: c, work: [i1], status: done, runner: box, history: [{node: build, at: -1h}]}",
            "no choice of node build leads to done",
        ),
        (
            "  - {key: c, work: [i1], status: done, runner: box, history: [{node: build, at: -1h}, "
            "{node: signoff, at: -2h}]}",
            "strictly ascend",
        ),
        (
            "  - {key: c, work: [i1], status: needs_human, node: signoff, runner: box, history: [{node: build, at: -1h}],"
            " escalation: {cause: spend-cap, at: -2h}}",
            "dated before the visit",
        ),
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: box, artifacts: [{name: x, kind: asset, "
            "node: signoff, content: hi}]}",
            "never visits",
        ),
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: box, artifacts: [{name: x, kind: asset, "
            "node: build}]}",
            "has no content",
        ),
        ("  - {key: c, work: [nope], status: ready}", "unresolved work reference nope"),
        ("  - {key: c, work: [i1], status: ready, after: [nope]}", "unresolved chunk reference nope"),
        ("  - {key: c, work: [i1], status: ready, project: nope}", "unresolved project reference nope"),
        ("  - {key: c, work: [i1], status: ready, urgency: nope}", "unresolved urgency reference nope"),
        ("  - {key: c, work: [i1], status: ready, graph: nope}", "unresolved graph reference nope"),
        ("  - {key: c, work: [i1], status: ready, after: [c]}", "come after itself"),
        (
            "  - {key: c, work: [i1], status: paused, paused: {at: -1h, by: ghost}}",
            "unresolved person reference ghost",
        ),
        (
            "  - {key: c, work: [i1], status: waiting_on_human, node: build, runner: box, decision: {}}",
            "judged by no human",
        ),
    ]
    for chunk, match in cases:
        text = fixture(chunk + "\n")
        with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:{line_of(text, 'key: c')}: .*{match}"):
            plan(text)


def test_an_after_cycle_and_duplicate_keys_are_refused_without_a_read() -> None:
    reader = Reader(world())
    cycle = fixture(
        "  - {key: a, work: [i1], status: ready, after: [b]}\n  - {key: b, work: [i2], status: ready, after: [a]}\n"
    )
    with pytest.raises(ApplicationRefusal, match=r"activity.yaml:\d+: .*after cycle: a -> b -> a"):
        validate_application([document(cycle)], {"activity": ActivityHandler(reader)})
    twice = fixture("  - {key: a, work: [i1], status: ready}\n  - {key: a, work: [i2], status: ready}\n")
    with pytest.raises(ApplicationRefusal, match=r"activity.yaml:7: duplicate chunk key a"):
        validate_application([document(twice)], {"activity": ActivityHandler(reader)})
    assert reader.calls == 0


def test_a_decision_at_the_graphs_human_gate_applies_and_one_elsewhere_needs_the_runners_gate() -> None:
    gate = "  - {key: c, work: [i1], status: waiting_on_human, node: signoff, runner: box, decision: {}}\n"
    assert plan(fixture(gate)).intentions[0].action == "create"
    elsewhere = "  - {key: c, work: [i1], status: waiting_on_human, node: build, runner: box, decision: {}}\n"
    refusal(fixture(elsewhere), "judged by no human")
    imposed = elsewhere.replace("decision: {}", "decision: {imposed_by: box}")
    assert plan(fixture(imposed)).intentions[0].action == "create"
    imposed_elsewhere = imposed.replace("node: build", "node: signoff")
    refusal(fixture(imposed_elsewhere), "box imposes no gate at node signoff")


def test_a_default_choice_is_the_one_leading_on_and_a_done_chunk_ends_through_its_choice() -> None:
    chunk = (
        "  - {key: c, work: [i1], status: done, runner: box, history: [{node: build, at: -3h}, "
        "{node: signoff, at: -2h}, {node: deliver, at: -1h}]}\n"
    )
    [item] = plan(fixture(chunk)).intentions
    assert item.action == "create"


def test_issues_resolve_through_the_one_source_linked_to_the_chunks_project() -> None:
    refusal(
        fixture("  - {key: c, work: [i1], status: ready}\n"),
        "no work source at o/r is linked",
        projects={"default": frozenset()},
    )
    refusal(
        fixture("  - {key: c, work: [i1], status: ready}\n"),
        "work sources gh, mirror at o/r are all linked",
        projects={"default": frozenset({"gh", "mirror"})},
        sources={"gh": "o/r", "mirror": "o/r"},
    )
    refusal(
        fixture("  - {key: c, work: [i1], status: ready}\n"),
        "written by an older build; re-apply the backlog",
        issues={"i1": "7"},
    )


def test_a_finished_chunk_needs_its_issue_closed_on_the_forge() -> None:
    chunk = "  - {key: c, work: [i1], status: stopped, stopped: {at: -1h, by: dana}}\n"
    reader = Reader(world())
    reader.states = {"i1": "open"}
    refusal(fixture(chunk), "issue i1 is open on the forge", reader)
    assert reader.probed == [{"i1": "o/r#1"}]
    reader = Reader(world())
    reader.states = {"i1": "closed"}
    assert plan(fixture(chunk), reader).intentions[0].action == "create"


def test_an_issue_two_live_chunks_hold_is_refused_in_the_apply_and_in_the_env() -> None:
    twice = "  - {key: a, work: [i1], status: ready}\n  - {key: b, work: [i1], status: ready}\n"
    refusal(fixture(twice), "issue i1 is already held by chunk a")
    reader = Reader(world())
    reader.holders = {("gh", "1"): "ch_other"}
    refusal(fixture("  - {key: c, work: [i1], status: ready}\n"), "held by live chunk ch_other", reader)


def test_hub_items_are_refused_beside_other_work_and_as_not_yet_adopted() -> None:
    backlog = (
        "fixture: 1\nkind: backlog\nname: b\nhub_items: [{key: hi, project: default, source: hub, title: T, body: B}]\n"
    )
    documents = [
        document(backlog, "backlog.yaml"),
        document(fixture("  - {key: c, work: [hi, i1], status: ready}\n")),
    ]
    handlers: Any = {"activity": ActivityHandler(Reader(world()))}
    with pytest.raises(ApplicationRefusal, match="hub item hi is named beside other work"):
        _plan_with_backlog(documents, handlers)
    sole = [documents[0], document(fixture("  - {key: c, work: [hi], status: ready}\n"))]
    with pytest.raises(ApplicationRefusal, match="adopting a hub item is not yet applied"):
        _plan_with_backlog(sole, handlers)


def _plan_with_backlog(documents: list[Document], handlers: Any) -> ApplicationPlan:
    from blizzard_mock.mock_data.domain.fixture.application import DeclarationView

    groups = validate_application(documents[1:], handlers)
    declarations = DeclarationView.of(documents)
    return handlers["activity"].plan(groups["activity"], "", declarations)


def test_a_held_chunk_is_adopted_when_pending_and_a_missing_one_is_created_under_its_reserved_id() -> None:
    created = NOW.isoformat()
    pending = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "pending", created)
    chunk = "  - {key: c, work: [i1], status: ready}\n"
    [item] = plan(fixture(chunk), chunks={"c": pending}).intentions
    assert (item.action, item.context["id"]) == ("create", "ch_1")
    [item] = plan(fixture(chunk), chunks={"c": pending}, held=frozenset({"ch_1"})).intentions
    assert (item.action, item.context["id"]) == ("adopt", "ch_1")
    done = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", created)
    [item] = plan(fixture(chunk), chunks={"c": done}).intentions
    assert (item.action, item.context["id"]) == ("create", None)


def test_a_graph_definition_reads_as_its_nodes_choices_and_edges() -> None:
    found = structure()
    assert (found.name, found.entry_node_id) == ("review-gated", "build")
    signoff = found.node("signoff")
    assert signoff is not None and (signoff.executor, signoff.judged_by) == ("runner", "human")
    deliver = found.node("deliver")
    assert deliver is not None and deliver.executor == "hub"
    assert [(edge.choice_id, edge.to_node_name) for edge in found.edges_from("signoff")] == [
        ("signoff/approve", "deliver"),
        ("signoff/rework", "build"),
    ]
    assert structure_of_definition({"name": "broken"}) is None
