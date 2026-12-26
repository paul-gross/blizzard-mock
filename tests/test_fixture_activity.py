"""Activity planning against read-only snapshots: the step-3 refusals at their line, creation, and the fields not yet
applied, refused before any read."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Literal

import pytest

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.activity import (
    ActivityHandler,
    ActivitySnapshot,
    HeldRunner,
    References,
)
from blizzard_mock.mock_data.domain.fixture.activity.held import HeldAnswer, HeldArtifact, HeldChunk, HeldQuestion
from blizzard_mock.mock_data.domain.fixture.activity.self_runner import HeldMirror, SelfRunnerUnavailable
from blizzard_mock.mock_data.domain.fixture.activity.usage_events import HeldEvent
from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    DeclarationView,
    Document,
    plan_application,
    validate_application,
)
from blizzard_mock.mock_data.domain.fixture.backlog import ForgeItem, SeedResult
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
        self.named: Mapping[tuple[str, str], list[str]] = {}
        self.chunks: Mapping[str, HeldChunk] = {}
        self.asked: list[Collection[str]] = []
        self.checked: list[list[ForgeItem]] = []
        self.pulls: Mapping[str, SeedResult] = {}
        self.absent: frozenset[str] = frozenset()
        self.held_mirrors: Mapping[str, HeldMirror] = {}
        self.leases: list[Mapping[str, str]] = []
        self.validated: list[Sequence[FactRow]] = []
        self.held_events: Mapping[str, HeldEvent] = {}
        self.asked_events: list[Collection[str]] = []
        self.events_self_id: str | None = None

    def absent_repositories(self, repositories: Collection[str]) -> frozenset[str]:
        return frozenset(repositories) & self.absent

    def check_pulls(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]:
        self.checked.append(list(items))
        return [self.pulls.get(str(item["key"]), SeedResult(str(item["key"]), True)) for item in items]

    def snapshot(self, graphs: frozenset[str], references: References) -> ActivitySnapshot:
        self.references = references
        self.calls += 1
        return self.value

    def held(self, chunk_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldChunk]:
        self.asked.append(set(chunk_ids))
        return {key: value for key, value in self.chunks.items() if key in chunk_ids}

    def events(self, event_ids: Collection[str], self_id: str | None) -> Mapping[str, HeldEvent]:
        self.asked_events.append(set(event_ids))
        self.events_self_id = self_id
        return {key: value for key, value in self.held_events.items() if key in event_ids}

    def issue_states(self, issues: Mapping[str, str]) -> Mapping[str, str]:
        self.probed.append(dict(issues))
        return dict.fromkeys(issues, "closed") if self.states is None else self.states

    def holders(self, refs: Collection[tuple[str, str]]) -> Mapping[tuple[str, str], Sequence[str]]:
        return self.named

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        self.leases.append(dict(leases))
        return self.held_mirrors

    def validate_runner_rows(self, rows: Sequence[FactRow]) -> None:
        facts = self.value.self_facts
        if facts is not None and facts.unavailable is not None:
            # As the env's reader does: with no runner there is no store to open, and no line to name.
            raise SelfRunnerUnavailable(facts.unavailable)
        self.validated.append(rows)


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
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: box, questions: [{text: Q}]}",
            "an open question makes the hub derive waiting_on_human",
        ),
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: box, questions: "
            "[{text: Q, at: -1m, answer: {text: A, by: dana, at: -2m, delivered: true}}]}",
            "an answer cannot precede its question",
        ),
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: box, environments: [e1, e1]}",
            "environments names e1 more than once",
        ),
        (
            "  - {key: c, work: [i1], status: paused, environments: [e1], paused: {at: -1h, by: dana}}",
            "no runner holds no route",
        ),
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: self, environments: [e1]}",
            "runner self binds one environment per chunk",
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
            "  - {key: c, work: [i1], status: running, node: signoff, runner: box, history: [{node: build, at: -1h}],"
            " questions: [{text: q, at: -2h, answer: {text: a, by: dana, at: -30m}}]}",
            "dated before the visit",
        ),
        (
            "  - {key: c, work: [i1], status: running, node: build, runner: box, environments: [e1, e2]}",
            "takes at most 1 environments in one claim",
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
        (
            "  - {key: c, work: [i1], status: paused, minted: -1h, paused: {at: -2h, by: dana}}",
            "minted after its first dated fact",
        ),
        ("  - {key: c, work: [i1], status: ready, minted: soon}", "invalid time"),
        ("  - {key: c, work: [nope], status: ready}", "unresolved work reference nope"),
        ("  - {key: c, work: [i1], status: ready, after: [nope]}", "unresolved chunk reference nope"),
        ("  - {key: c, work: [i1], status: ready, project: nope}", "unresolved project reference nope"),
        ("  - {key: c, work: [i1], status: ready, urgency: nope}", "unresolved urgency reference nope"),
        ("  - {key: c, work: [i1], status: ready, graph: nope}", "unresolved graph reference nope"),
        ("  - {key: c, work: [i1], status: ready, after: [c]}", "come after itself"),
        (
            "  - {key: c, work: [i1], status: running, node: nowhere, runner: box}",
            "node nowhere is not a node of graph review-gated",
        ),
        ("  - {key: c, work: [i1], status: ready, repositories: [nope]}", "unresolved repository reference nope"),
        (
            "  - {key: c, work: [i1], status: waiting_on_human, node: signoff, runner: box, "
            "decision: {imposed_by: ghost}}",
            "unresolved runner reference ghost",
        ),
        (
            "  - {key: c, work: [i1], status: waiting_on_human, node: build, runner: box, questions: "
            "[{text: Q, at: -1m, answer: {text: A, by: dana, at: -2m}}, {text: R}]}",
            "an answer cannot precede its question",
        ),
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


HOSTS = """\
fixture: 1
kind: runners
name: fleet
hosts:
  - {key: rack, name: rack, presence: PRESENCE, workspaces: [{workspace_id: ws, env_capacity: 4, claim_limit: 2}]}
"""
HOSTED = """\
runners:
  - {key: hosted, name: hosted, host: rack, presence: online, bindings: [{project: default, workspace: ws}]}
"""
BARE_HOSTED = "fixture: 1\nkind: runners\nname: fleet\n" + HOSTED


@pytest.mark.parametrize(
    ("runners", "held_hosts", "admitted"),
    [
        (HOSTS.replace("PRESENCE", "online") + HOSTED, {}, True),
        (HOSTS.replace("PRESENCE", "never-connected") + HOSTED, {}, False),
        (BARE_HOSTED, {"rack": {"ws": 2}}, True),
        (BARE_HOSTED, {"rack": {}}, False),
    ],
)
def test_a_claim_holds_only_as_many_environments_as_the_bound_workspaces_connected_host_allows(
    runners: str, held_hosts: Mapping[str, Mapping[str, int]], admitted: bool
) -> None:
    chunk = "  - {key: c, work: [i1], status: running, node: build, runner: hosted, environments: [e1, e2]}\n"
    reader = Reader(world(hosts=held_hosts))
    handlers: Any = {"activity": ActivityHandler(reader)}
    documents = [document(runners, "runners.yaml"), document(fixture(chunk))]
    if admitted:
        plan_with_backlog(documents, handlers)
    else:
        with pytest.raises(ApplicationRefusal, match="runner hosted takes at most 1 environments in one claim"):
            plan_with_backlog(documents, handlers)


def test_an_environment_two_live_chunks_hold_in_one_workspace_is_refused_at_the_second() -> None:
    chunks = (
        "  - {key: a, work: [i1], status: running, node: build, runner: box, environments: [e1]}\n"
        "  - {key: b, work: [i2], status: running, node: build, runner: box, environments: [e2, e1]}\n"
    )
    text = fixture(chunks)
    box = HeldRunner(frozenset({"default"}), frozenset(), claim_limits={"box": 2})
    with pytest.raises(ApplicationRefusal, match=rf"activity.yaml:{line_of(text, 'key: b')}: .*held by chunk a in box"):
        plan(text, runners={"box": box})
    elsewhere = HeldRunner(frozenset({"default"}), frozenset(), {"default": "ws-2"}, {"ws-2": 2})
    runners = {"box": box, "other": elsewhere}
    assert (
        plan(
            fixture(chunks.replace("runner: box, environments: [e2", "runner: other, environments: [e2")),
            runners=runners,
        ).differences
        == ()
    )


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
    reader.named = {("gh", "1"): ["ch_other"]}
    refusal(fixture("  - {key: c, work: [i1], status: ready}\n"), "held by live chunk ch_other", reader)


BACKLOG_HUB_ITEM = (
    "fixture: 1\nkind: backlog\nname: b\nhub_items: [{key: hi, project: default, source: hub, title: T, body: B}]\n"
)


def test_a_hub_item_is_refused_beside_other_work_and_adopted_alone_on_the_hubs_graph() -> None:
    documents = [
        document(BACKLOG_HUB_ITEM, "backlog.yaml"),
        document(fixture("  - {key: c, work: [hi, i1], status: ready}\n")),
    ]
    handlers: Any = {
        "activity": ActivityHandler(Reader(world(graphs={"default": structure(), "review-gated": structure()})))
    }
    with pytest.raises(ApplicationRefusal, match="hub item hi is named beside other work"):
        plan_with_backlog(documents, handlers)
    sole = [
        documents[0],
        document(fixture("  - {key: c, work: [hi], status: not_ready}\n", "defaults: {graph: default}\n")),
    ]
    [item] = plan_with_backlog(sole, handlers).intentions
    assert (item.action, item.context["hub_item"]) == ("adopt-write", "hi")
    routed = "  - {key: c, work: [hi], status: running, node: build, runner: box, environments: [e1]}\n"
    with pytest.raises(ApplicationRefusal, match="its environments cannot be set"):
        plan_with_backlog([documents[0], document(fixture(routed, "defaults: {graph: default}\n"))], handlers)
    elsewhere = [documents[0], document(fixture("  - {key: c, work: [hi], status: not_ready, graph: review-gated}\n"))]
    with pytest.raises(ApplicationRefusal, match="mints a hub item's chunk on graph default, not review-gated"):
        plan_with_backlog(elsewhere, handlers)
    other = "defaults: {graph: default, project: other}\n"
    wrong = [documents[0], document(fixture("  - {key: c, work: [hi], status: not_ready}\n", other))]
    with pytest.raises(ApplicationRefusal, match="in project default, not other"):
        plan_with_backlog(wrong, handlers)
    urgent = "  - {key: c, work: [hi], status: not_ready, urgency: high}\n"
    raised = [documents[0], document(fixture(urgent, "defaults: {graph: default}\n"))]
    snapshot = world(graphs={"default": structure()}, urgencies=frozenset({"standard", "high"}))
    with pytest.raises(ApplicationRefusal, match="at urgency standard, not high"):
        plan_with_backlog(raised, {"activity": ActivityHandler(Reader(snapshot))})


def test_a_hub_item_lands_on_the_default_graph_the_tenant_settings_name() -> None:
    graphs = {"default": structure(), "default-delivery": structure()}
    handlers: Any = {"activity": ActivityHandler(Reader(world(graphs=graphs, default_graph="default-delivery")))}
    kept = [
        document(BACKLOG_HUB_ITEM, "backlog.yaml"),
        document(fixture("  - {key: c, work: [hi], status: not_ready}\n", "defaults: {graph: default-delivery}\n")),
    ]
    [item] = plan_with_backlog(kept, handlers).intentions
    assert item.context["hub_item"] == "hi"
    packaged = [
        kept[0],
        document(fixture("  - {key: c, work: [hi], status: not_ready, graph: default}\n")),
    ]
    with pytest.raises(ApplicationRefusal, match="mints a hub item's chunk on graph default-delivery, not default"):
        plan_with_backlog(packaged, handlers)


class NamedGraphs(Reader):
    """A reader that, like the hub's, returns only the graphs it is asked for."""

    def snapshot(self, graphs: frozenset[str], references: References) -> ActivitySnapshot:
        held = super().snapshot(graphs, references)
        return replace(held, graphs={name: graph for name, graph in held.graphs.items() if name in graphs})


def test_a_chunk_naming_no_graph_is_minted_on_the_graph_the_tenant_settings_name() -> None:
    reader = NamedGraphs(world(graphs={"default-delivery": structure()}, default_graph="default-delivery"))
    [item] = plan(fixture("  - {key: c, work: [i1], status: ready}\n", ""), reader).intentions
    assert (item.action, reader.calls) == ("create", 2)


@pytest.mark.parametrize("tenant", ["default", "default-delivery"])
def test_a_hub_items_chunk_follows_the_tenants_graph_over_its_fixtures_default(tenant: str) -> None:
    graphs = {tenant: structure(), "review-gated": structure()}
    handlers: Any = {"activity": ActivityHandler(NamedGraphs(world(graphs=graphs, default_graph=tenant)))}
    documents = [
        document(BACKLOG_HUB_ITEM, "backlog.yaml"),
        document(fixture("  - {key: c, work: [hi], status: not_ready}\n")),
    ]
    [item] = plan_with_backlog(documents, handlers).intentions
    assert (item.action, item.context["hub_item"]) == ("adopt-write", "hi")


def test_a_hub_item_lands_on_the_default_graph_the_same_apply_sets() -> None:
    graphs = {"default": structure(), "lane": structure()}
    handlers: Any = {"activity": ActivityHandler(NamedGraphs(world(graphs=graphs)))}
    shell = document("fixture: 1\nkind: shell\nname: s\nsettings: {default_graph: lane}\n", "shell.yaml")
    chunk = document(fixture("  - {key: c, work: [hi], status: not_ready, graph: lane}\n"))
    declarations = DeclarationView.of([shell, document(BACKLOG_HUB_ITEM, "backlog.yaml"), chunk])
    [item] = handlers["activity"].plan([chunk], "", declarations).intentions
    assert item.action == "adopt-write"
    with pytest.raises(ApplicationRefusal, match="on graph default, not lane"):
        handlers["activity"].plan([chunk], "p1-", declarations)


class BacklogStub:
    """A backlog kind that plans nothing: the activity handler reads its declarations from the apply's view."""

    def validate(self, documents: Sequence[Document]) -> None:
        return None

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
        return ApplicationPlan((), ())


def plan_with_backlog(documents: list[Document], handlers: Any) -> ApplicationPlan:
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


def held(**changes: Any) -> HeldChunk:
    """A ready chunk at the entry node, as the hub would leave one."""
    defaults: dict[str, Any] = {
        "chunk_id": "ch_1",
        "graph": "review-gated",
        "project": "default",
        "urgency": "standard",
        "promoted": True,
        "node": "build",
        "work": (("gh", "1"),),
        "touched": True,
    }
    return HeldChunk(**{**defaults, **changes})


def comparing(
    chunk: str, state: HeldChunk, *, ledger: Literal["pending", "done"] = "done", **changes: Any
) -> ApplicationPlan:
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, ledger, NOW.isoformat())
    reader = Reader(world(chunks={"c": entry}, held=frozenset({"ch_1"}), **changes))
    reader.chunks = {"ch_1": state}
    return plan(fixture(chunk), reader)


READY = "  - {key: c, work: [i1], status: ready}\n"


def test_a_held_chunk_that_reads_as_declared_is_unchanged_and_one_that_reads_otherwise_is_unreconciled() -> None:
    result = comparing(READY, held())
    assert [(item.action, item.key) for item in result.intentions] == [("unchanged", "c")]
    assert result.differences == ()
    moved = comparing(READY, held(paused=True))
    assert [item.action for item in moved.intentions] == ["unreconciled"]
    [difference] = moved.differences
    assert (difference.key, difference.field, difference.env, difference.fixture) == ("c", "status", "paused", "ready")


def test_a_held_chunk_is_compared_on_status_as_the_hub_derives_it_in_its_precedence() -> None:
    asked = comparing("  - {key: c, work: [i1], status: ready}\n", held(asking=True, paused=True))
    assert asked.differences[0].env == "waiting_on_human"
    hubbed = comparing(READY, held(node="deliver", hub_node=True))
    assert hubbed.differences[0].env == "delivering"
    done = comparing(READY, held(node="done", terminal=True, stopped=True))
    assert done.differences[0].env == "stopped"
    ended = comparing(READY, held(node="done", terminal=True))
    assert ended.differences[0].env == "done"
    resting = comparing(READY, held(promoted=False))
    assert resting.differences[0].env == "not_ready"
    running = comparing(READY, held(live_route=True))
    assert running.differences[0].env == "running"


def test_a_held_chunk_is_compared_on_its_declared_node_and_runner() -> None:
    running = "  - {key: c, work: [i1], status: running, node: build, runner: box}\n"
    assert comparing(running, held(live_route=True, runner="box")).intentions[0].action == "unchanged"
    other = comparing(running, held(live_route=True, node="signoff", runner="away"))
    assert [(d.field, d.env, d.fixture) for d in other.differences] == [
        ("node", "signoff", "build"),
        ("runner", "away", "box"),
    ]


def test_a_held_chunk_not_declared_with_a_runner_is_not_compared_on_it() -> None:
    assert comparing(READY, held(runner="box")).intentions[0].action == "unchanged"


def test_only_the_ids_of_declared_chunks_the_env_holds_are_read() -> None:
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    other = LedgerEntry("t", "chunk", "z", "hub", "ch_9", None, "done", NOW.isoformat())
    reader = Reader(world(chunks={"c": entry, "z": other}, held=frozenset({"ch_1", "ch_9"})))
    reader.chunks = {"ch_1": held()}
    plan(fixture(READY), reader)
    assert reader.asked == [{"ch_1"}]


def _adopting(
    state: HeldChunk | None, *, ledger: Literal["pending", "done"] | None, status: str = "not_ready"
) -> ApplicationPlan:
    """A chunk adopting hub item ``hi``, whose chunk the hub minted as ``ch_1``."""
    chunks = (
        {} if ledger is None else {"c": LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, ledger, NOW.isoformat())}
    )
    reader = Reader(
        world(
            graphs={"default": structure()},
            chunks=chunks,
            held=frozenset({"ch_1"}) if ledger else frozenset(),
            hub_items=frozenset({"hi"}),
            hub_item_chunks={"hi": "ch_1"} if state is not None else {},
        )
    )
    reader.chunks = {} if state is None else {"ch_1": replace(state, graph="default", work=(("hub", "7"),))}
    text = fixture(f"  - {{key: c, work: [hi], status: {status}}}\n", "defaults: {graph: default}\n")
    return plan(text, reader)


def test_a_hub_items_chunk_still_as_the_hub_minted_it_gets_its_declared_state_written() -> None:
    unposted = _adopting(None, ledger=None)
    assert [(i.action, i.context["id"]) for i in unposted.intentions] == [("adopt-write", None)]
    minted = _adopting(held(promoted=False, touched=False), ledger=None)
    assert [(i.action, i.context["id"]) for i in minted.intentions] == [("adopt-write", "ch_1")]
    reserved = _adopting(held(promoted=False, touched=False), ledger="pending")
    assert [(i.action, i.context["id"]) for i in reserved.intentions] == [("adopt-write", "ch_1")]


def test_a_hub_items_chunk_that_already_matches_is_recorded_and_any_other_is_unreconciled() -> None:
    matching = _adopting(held(promoted=False), ledger="pending")
    assert [i.action for i in matching.intentions] == ["adopt"] and matching.differences == ()
    moved = _adopting(held(), ledger="pending")
    assert [i.action for i in moved.intentions] == ["unreconciled"]
    assert [d.field for d in moved.differences] == ["status"]
    untracked = _adopting(held(paused=True), ledger=None)
    assert [i.action for i in untracked.intentions] == ["unreconciled"]
    done = _adopting(held(promoted=False), ledger="done")
    assert [i.action for i in done.intentions] == ["unchanged"]


def test_a_hub_items_chunk_the_store_no_longer_holds_is_refused() -> None:
    state = None
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, "done", NOW.isoformat())
    reader = Reader(world(graphs={"default": structure()}, hub_items=frozenset({"hi"}), hub_item_chunks={"hi": "ch_1"}))
    del state, entry
    with pytest.raises(ApplicationRefusal, match="ch_1 the hub minted for hub item hi is gone"):
        plan(fixture("  - {key: c, work: [hi], status: not_ready}\n", "defaults: {graph: default}\n"), reader)


def test_a_held_chunk_is_compared_on_every_declared_field_naming_its_path() -> None:
    chunk = (
        "  - {key: c, work: [i1], status: running, node: build, runner: box, project: default, urgency: standard, "
        "after: [p], artifacts: [{name: n, kind: asset, node: build, content: new}]}\n  - {key: p, work: [i2], "
        "status: ready}\n"
    )
    state = held(
        live_route=True,
        runner="box",
        graph="other",
        project="other",
        urgency="high",
        work=(("gh", "9"),),
        artifacts=(HeldArtifact("n", "build", "old"),),
    )
    assert [d.field for d in comparing(chunk, state).differences] == [
        "graph",
        "project",
        "urgency",
        "work",
        "after",
        "artifacts.0.content",
    ]


def test_a_held_chunks_absolute_times_are_compared_and_its_relative_ones_are_not() -> None:
    paused = "  - {{key: c, work: [i1], status: paused, paused: {{at: {at}, by: dana}}}}\n"
    state = held(paused=True, pause=("dana", NOW))
    assert comparing(paused.format(at="-3h"), state).differences == ()
    [difference] = comparing(paused.format(at="'2020-01-01T00:00:00Z'"), state).differences
    assert difference.field == "paused.at"


def test_a_held_done_chunk_is_compared_on_the_node_it_ended_from() -> None:
    done = (
        "  - {key: c, work: [i1], status: done, runner: box, node: deliver, "
        "history: [{node: build, at: -3h}, {node: signoff, at: -2h}]}\n"
    )
    state = held(
        node="done",
        terminal=True,
        done_from="deliver",
        runner="box",
        path=("build", "signoff", "deliver"),
        choices=("built", "approve", "landed"),
        entered=(NOW, NOW, NOW),
    )
    assert comparing(done, state).differences == ()
    [difference] = comparing(done, replace(state, done_from="signoff")).differences
    assert (difference.field, difference.env, difference.fixture) == ("node", "signoff", "deliver")


@pytest.mark.parametrize(
    ("chunk", "match"),
    [
        ("{key: c, work: [i1, i1], status: ready}", "work names i1 more than once"),
        ("{key: c, work: [i1], status: ready, after: [d, d]}", "after names d more than once"),
        (
            "{key: c, work: [i1], status: paused, node: build, paused: {at: -1h, by: dana}, artifacts: "
            "[{name: n, kind: asset, node: build, content: x}]}",
            "holds no visit to record it",
        ),
        ("{key: c, work: [i1], status: ready, runner: box}", "nothing records runner box"),
        ("{key: c, work: [i1], status: done, runner: box, node: deliver}", "nothing records runner box"),
    ],
)
def test_a_declaration_the_write_phase_could_not_hold_is_refused_at_its_line(chunk: str, match: str) -> None:
    refusal(fixture(f"  - {chunk}\n"), rf"activity.yaml:\d+: .*{match}")


def test_a_declared_issue_held_as_a_bare_number_is_probed_under_its_repository() -> None:
    backlog = document(
        "fixture: 1\nkind: backlog\nname: b\nissues: [{key: i1, repo: r, title: T, body: B, author: dana, "
        "state: closed}]\n",
        "backlog.yaml",
    )
    reader = Reader(world(issues={"i1": "7"}))
    handlers = {"activity": ActivityHandler(reader), "backlog": BacklogStub()}
    plan_application([document(fixture("  - {key: c, work: [i1], status: done}\n")), backlog], handlers)
    assert reader.probed == [{"i1": "o/r#7"}]


@pytest.mark.parametrize(("state", "live"), [({}, True), ({"completed": True}, False), ({"stopped": True}, False)])
def test_another_chunk_holds_an_issue_only_while_it_derives_live(state: dict[str, Any], live: bool) -> None:
    reader = Reader(world())
    reader.named = {("gh", "1"): ["ch_other"]}
    reader.chunks = {"ch_other": held(**state)}
    text = fixture("  - {key: c, work: [i1], status: ready}\n")
    if live:
        refusal(text, "held by live chunk ch_other", reader)
    else:
        assert plan(text, reader).intentions[0].action == "create"


def test_the_snapshot_is_asked_only_for_what_the_declarations_name() -> None:
    reader = Reader(world())
    plan(
        fixture(
            "  - {key: c, work: [i1], status: stopped, stopped: {at: -1h, by: dana}, after: [p]}\n"
            "  - {key: p, work: [i2], status: ready}\n"
        ),
        reader,
    )
    assert reader.references == References(
        frozenset({"c", "p"}), frozenset({"i1", "i2"}), frozenset(), frozenset({"dana"})
    )


@pytest.mark.parametrize("ledger", ["pending", "done"])
def test_a_held_hub_item_chunk_pointed_at_another_hub_item_is_unreconciled(ledger: Literal["pending", "done"]) -> None:
    entry = LedgerEntry("t", "chunk", "c", "hub", "ch_1", None, ledger, NOW.isoformat())
    reader = Reader(
        world(
            graphs={"default": structure()},
            chunks={"c": entry},
            held=frozenset({"ch_1"}),
            hub_items=frozenset({"hi"}),
            hub_item_chunks={"hi": "ch_2"},
        )
    )
    reader.chunks = {
        "ch_1": held(graph="default", work=(("hub", "7"),), promoted=False, touched=False),
    }
    chunk = fixture("  - {key: c, work: [hi], status: not_ready}\n", "defaults: {graph: default}\n")
    result = plan(chunk, reader)
    assert [i.action for i in result.intentions] == ["unreconciled"]
    assert [d.field for d in result.differences] == ["work"]


def test_questions_sharing_a_text_are_each_matched_with_their_own_held_one() -> None:
    chunk = (
        "  - {key: c, work: [i1], status: waiting_on_human, node: build, runner: box, questions: "
        "[{text: Q, options: [a], answer: {text: a, by: dana, at: -1m}}, {text: Q, options: [b]}, {text: Q}]}\n"
    )
    answered = HeldQuestion("Q", ("a",), NOW, HeldAnswer("a", "dana", NOW), "qn_a")
    questions = (HeldQuestion("Q", (), NOW, None, "qn_c"), HeldQuestion("Q", ("b",), NOW, None, "qn_b"), answered)
    state = held(live_route=True, runner="box", asking=True, questions=questions)
    assert comparing(chunk, state).differences == ()
    changed = replace(state, questions=(*questions[:1], HeldQuestion("Q", ("z",), NOW, None, "qn_b"), answered))
    [difference] = comparing(chunk, changed).differences
    assert (difference.field, difference.env, difference.fixture) == ("questions.1.options", ["z"], ["b"])


def test_a_held_running_chunks_answer_differing_on_delivery_is_unreconciled_under_its_path() -> None:
    chunk = (
        "  - {key: c, work: [i1], status: running, node: build, runner: box, questions: "
        "[{text: Q, answer: {text: a, by: dana, at: -1m, delivered: true}}]}\n"
    )
    delivered = HeldQuestion("Q", (), NOW, HeldAnswer("a", "dana", NOW, delivered=True), "qn_a")
    state = held(live_route=True, runner="box", questions=(delivered,))
    assert comparing(chunk, state).differences == ()
    undelivered = replace(delivered, answer=HeldAnswer("a", "dana", NOW))
    [difference] = comparing(chunk, replace(state, questions=(undelivered,))).differences
    assert (difference.field, difference.env, difference.fixture) == ("questions.0.answer.delivered", False, True)


def test_a_held_chunks_environments_are_compared_in_order_and_undeclared_as_none() -> None:
    chunk = "  - {key: c, work: [i1], status: running, node: build, runner: box, environments: [e1, e2]}\n"
    state = held(live_route=True, runner="box", environments=("e1", "e2"))
    runners = {"box": HeldRunner(frozenset({"default"}), frozenset(), claim_limits={"box": 2})}
    assert comparing(chunk, state, runners=runners).differences == ()
    [difference] = comparing(chunk, replace(state, environments=("e2", "e1")), runners=runners).differences
    assert (difference.field, difference.env, difference.fixture) == ("environments", ["e2", "e1"], ["e1", "e2"])
    undeclared = "  - {key: c, work: [i1], status: running, node: build, runner: box}\n"
    [difference] = comparing(undeclared, state).differences
    assert (difference.field, difference.fixture) == ("environments", [])


@pytest.mark.parametrize(
    ("kept", "contents", "differences"),
    [
        (["alpha", "beta"], ["beta", "alpha"], []),
        (["alpha", "beta"], ["beta", "beta"], [("artifacts.1.content", "alpha")]),
        (["alpha", "beta"], ["gamma", "beta"], [("artifacts.0.content", "alpha")]),
        (["alpha", "beta"], ["alpha", "beta", "beta"], [("artifacts.2", None)]),
        (["same", "same"], ["same", "same", "same"], [("artifacts.2", None)]),
        (["alpha", "beta"], ["alpha"], [("artifacts", ["n at build", "n at build"])]),
        (["alpha"], [], [("artifacts", ["n at build"])]),
    ],
)
def test_each_declared_artifact_is_matched_with_a_held_one_of_its_own(
    kept: list[str], contents: list[str], differences: list[tuple[str, object]]
) -> None:
    artifacts = ", ".join(f"{{name: n, kind: asset, node: build, content: {content}}}" for content in contents)
    chunk = f"  - {{key: c, work: [i1], status: running, node: build, runner: box, artifacts: [{artifacts}]}}\n"
    state = held(live_route=True, runner="box", artifacts=tuple(HeldArtifact("n", "build", item) for item in kept))
    assert [(d.field, d.env) for d in comparing(chunk, state).differences] == differences


def test_a_history_declared_empty_is_compared_with_a_chunk_that_moved() -> None:
    state = held(path=("build", "signoff"), choices=("built",), entered=(NOW, NOW))
    assert comparing("  - {key: c, work: [i1], status: ready}\n", state).differences == ()
    [difference] = comparing("  - {key: c, work: [i1], status: ready, history: []}\n", state).differences
    assert difference.field == "history"


def test_a_prerequisite_list_declared_empty_is_compared_and_an_undeclared_one_is_not() -> None:
    state = held(after=("p",))
    assert comparing("  - {key: c, work: [i1], status: ready}\n", state).differences == ()
    [difference] = comparing("  - {key: c, work: [i1], status: ready, after: []}\n", state).differences
    assert difference.field == "after"
