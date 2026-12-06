"""Garden planning resolves relationships before any configuration or store write."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, Unpack

import pytest
from click.testing import CliRunner

from blizzard_mock.mock_data.cli import cli
from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    DeclarationView,
    Document,
    plan_application,
)
from blizzard_mock.mock_data.domain.fixture.gardening import GardeningHandler, GardeningSnapshot
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture

NOW = datetime(2026, 1, 2, tzinfo=UTC)


def doc(text: str) -> Document:
    return Document("garden.yaml", parse_fixture(text, "garden.yaml", {}))


class Reader:
    def __init__(self, snapshot: GardeningSnapshot) -> None:
        self.value = snapshot

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> GardeningSnapshot:
        return self.value


def garden(extra: str = "") -> Document:
    return doc(
        """fixture: 1
kind: gardening
name: garden
scopes: [{slug: src, project: alpha}]
routines: [{slug: audit, project: alpha, graph_name: review, default_scope_slug: src}]
"""
        + extra
    )


class SnapshotOverrides(TypedDict, total=False):
    proposals: Mapping[str, Mapping[str, object]]
    closures: Mapping[str, Mapping[str, object]]
    person_ids: Mapping[str, str]
    users: Sequence[Mapping[str, object]]
    ledger_ids: Mapping[str, str]
    pending_ids: Mapping[str, str]
    ledger_times: Mapping[str, str]


def snap(**kwargs: Unpack[SnapshotOverrides]) -> GardeningSnapshot:
    return GardeningSnapshot(
        config={"projects": [{"slug": "alpha"}]},
        graphs={"review": "x"},
        project_ids={"alpha": "prj-1"},
        instant=NOW,
        **kwargs,
    )


def plan(
    documents: Sequence[Document], snapshot: GardeningSnapshot, prefix: str = "", seed: int = 1
) -> ApplicationPlan:
    # Shell and graph handlers are represented by no-op readers: declaration resolution
    # is built for the entire apply before the gardening handler runs.
    class Empty:
        def validate(self, documents: Sequence[Document]) -> None:
            pass

        def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
            return ApplicationPlan((), ())

    return plan_application(
        documents, {"gardening": GardeningHandler(Reader(snapshot), seed), "graphs": Empty(), "shell": Empty()}, prefix
    )


def test_configuration_create_and_same_apply_declarations():
    docs = [
        doc(
            "fixture: 1\nkind: shell\nname: shell\nprojects: [{slug: alpha}]\n"
            "people: [{key: operator, username: op, display_name: Op, email: op@example.com, role: admin}]\n"
        ),
        doc("fixture: 1\nkind: graphs\nname: graphs\ngraphs: [{definition: {name: review}}]\n"),
        garden("""cadences: [{slug: daily, project: alpha, spacing: 1d, chores: [{key: c, routine: audit, scopes: [src]}]}]
proposals:
- key: p
  routine: audit
  class: issue
  at: now
  title: Hello
  body: text
  closure: {kind: passed, by: operator, at: now}
"""),
    ]
    result = plan(docs, GardeningSnapshot(config={}, instant=NOW))
    assert [(x.kind, x.action) for x in result.intentions] == [
        ("scope", "create"),
        ("routine", "create"),
        ("cadence", "create"),
        ("proposal", "create"),
    ]
    item = result.intentions[-1]
    assert item.value["closure"] == {"kind": "passed", "by": "operator", "at": "now"}
    assert item.context["project"] == "alpha" and item.context["project_id"] is None
    assert item.context["closure_actor_key"] == "operator" and item.context["closure_actor_id"] is None


def test_sparse_comparison_and_project_scoped_references():
    snapshot = snap()
    config = {"projects": [{"slug": "alpha"}, {"slug": "beta"}], "scopes": [{"slug": "src", "project": "beta"}]}
    with pytest.raises(ApplicationRefusal, match="unresolved scope reference src"):
        plan(
            [
                doc(
                    "fixture: 1\nkind: gardening\nname: g\nroutines: "
                    "[{slug: x, project: alpha, graph_name: review, default_scope_slug: src}]"
                )
            ],
            GardeningSnapshot(config=config, graphs={"review": "x"}, instant=NOW),
        )
    config = {
        "projects": [{"slug": "alpha"}],
        "scopes": [{"slug": "src", "project": "alpha", "description": "held"}],
        "routines": [
            {
                "slug": "audit",
                "project": "alpha",
                "graph_name": "review",
                "default_scope_slug": "src",
                "default_model": ["held"],
            }
        ],
    }
    result = plan([garden()], GardeningSnapshot(config=config, graphs=snapshot.graphs, instant=NOW))
    assert not result.differences
    assert all(i.action == "unchanged" for i in result.intentions)


def test_proposal_closure_diff_and_pending_recovery():
    body = """proposals:
- key: p
  routine: audit
  class: issue
  at: '-1d'
  title: Hello
  body: text
  closure: {kind: accepted, item_outcome: declined, by: op, at: now}
"""
    held = {
        "proposal_id": "gprop-1",
        "routine_name": "audit",
        "class": "issue",
        "title": "Hello",
        "body": "text",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "project_id": "prj-1",
    }
    closure = {"closure": "passed", "item_outcome": None, "closed_by": "usr-1", "closed_at": NOW}
    snapshot = snap(
        proposals={"gprop-1": held},
        closures={"gprop-1": closure},
        person_ids={"op": "usr-1"},
        pending_ids={"p": "gprop-1"},
        ledger_times={"p": NOW.isoformat()},
    )
    result = plan([garden(body)], snapshot)
    item = result.intentions[-1]
    assert item.action == "unreconciled" and item.context["id"] == "gprop-1"
    assert [d.field for d in result.differences] == ["closure"]
    closure.update(closure="accepted", item_outcome="declined")
    assert plan([garden(body)], snapshot).intentions[-1].action == "adopt"


def test_duplicate_and_ambiguous_project():
    with pytest.raises(ApplicationRefusal, match="duplicate scope"):
        plan([garden(), garden()], snap())
    cfg = {
        "projects": [{"slug": "alpha"}, {"slug": "beta"}],
        "routines": [{"slug": "audit", "project": "alpha"}, {"slug": "audit", "project": "beta"}],
    }
    with pytest.raises(ApplicationRefusal, match="ambiguous routine"):
        plan(
            [
                doc(
                    "fixture: 1\nkind: gardening\nname: g\nproposals: "
                    "[{key: p, routine: audit, class: bug, at: now, title: hi, body: hi}]"
                )
            ],
            GardeningSnapshot(config=cfg, instant=NOW),
        )


def test_filler_seed_is_deterministic():
    fixture = garden(
        "proposals: [{key: p, routine: audit, class: bug, at: now, title: hi, body: {generate: {paragraphs: 2}}}]\n"
    )
    first = plan([fixture], snap(), seed=7).intentions[-1].value["body"]
    assert first == plan([fixture], snap(), seed=7).intentions[-1].value["body"]
    assert first != plan([fixture], snap(), seed=8).intentions[-1].value["body"]


def test_filler_prefix_changes_generated_body():
    prefixed_fixture = garden(
        "proposals: [{key: p, routine: audit, class: bug, at: now, title: hi, body: {generate: {paragraphs: 2}}}]\n"
    )
    plain_fixture = garden(
        "proposals: [{key: one-p, routine: audit, class: bug, at: now, title: hi, body: {generate: {paragraphs: 2}}}]\n"
    )
    plain = plan([plain_fixture], snap(), seed=7).intentions[-1]
    prefixed = plan([prefixed_fixture], snap(), prefix="one-", seed=7).intentions[-1]
    assert plain.key == prefixed.key == "one-p"
    assert plain.value["body"] != prefixed.value["body"]


@pytest.mark.parametrize("field", ["class", "title", "body"])
def test_blank_proposal_fields_are_refused(field: str):
    values = {"class": "issue", "title": "Hi", "body": "text"}
    values[field] = "  "
    fixture = garden(
        "proposals: [{key: p, routine: audit, at: now, "
        + ", ".join(f"{key}: '{value}'" for key, value in values.items())
        + "}]\n"
    )
    with pytest.raises(ApplicationRefusal, match=rf"garden.yaml:1: {field} must not be blank"):
        plan([fixture], snap())


def test_blank_generated_body_is_refused(monkeypatch: pytest.MonkeyPatch):
    def blank_text(*args: object, **kwargs: object) -> str:
        return " \n "

    monkeypatch.setattr("blizzard_mock.mock_data.domain.fixture.gardening.generate_text", blank_text)
    fixture = garden(
        "proposals: [{key: p, routine: audit, class: bug, at: now, title: hi, body: {generate: {paragraphs: 2}}}]\n"
    )
    with pytest.raises(ApplicationRefusal, match="body must not be blank"):
        plan([fixture], snap())


def test_prefixed_declarations_and_same_apply_actor_keys():
    docs = [
        doc(
            "fixture: 1\nkind: shell\nname: shell\nprojects: [{slug: alpha}]\n"
            "people: [{key: op, username: op, display_name: Op, email: op@example.com, role: admin}]\n"
        ),
        doc("fixture: 1\nkind: graphs\nname: graphs\ngraphs: [{definition: {name: review}}]\n"),
        garden("""proposals:
- key: p
  routine: audit
  class: issue
  at: now
  title: Hello
  body: text
  closure: {kind: passed, by: op, at: now}
"""),
    ]
    result = plan(docs, GardeningSnapshot(config={}, instant=NOW), prefix="one-")
    scope, routine, proposal = result.intentions
    assert scope.key == "one-src" and scope.context["project"] == "one-alpha"
    assert routine.value["graph_name"] == "one-review"
    assert routine.value["default_scope_slug"] == "one-src"
    assert proposal.key == "one-p" and proposal.value["routine"] == "one-audit"
    assert proposal.context["closure_actor_key"] == "one-op"


def test_explicit_open_and_invalid_timestamp():
    held = {
        "routine_name": "audit",
        "class": "issue",
        "title": "Hi",
        "body": "text",
        "created_at": NOW,
        "project_id": "prj-1",
    }
    snapshot = snap(
        proposals={"id": held},
        closures={"id": {"closure": "passed", "closed_by": "usr", "closed_at": NOW}},
        ledger_ids={"p": "id"},
        ledger_times={"p": NOW.isoformat()},
    )
    template = "proposals: [{key: p, routine: audit, class: issue, at: now, title: Hi, body: text%s}]\n"
    assert not plan([garden(template % "")], snapshot).differences
    assert [d.field for d in plan([garden(template % ", closure: null")], snapshot).differences] == ["closure"]
    with pytest.raises(ApplicationRefusal, match="Invalid"):
        plan([garden(template.replace("at: now", "at: yesterday") % "")], snapshot)


def test_cadence_chores_compare_only_declared_fields():
    document = garden("cadences: [{slug: daily, project: alpha, spacing: 1d, chores: [{key: c, routine: audit}]}]\n")
    config: dict[str, object] = {
        "projects": [{"slug": "alpha"}],
        "cadences": [
            {
                "slug": "daily",
                "project": "alpha",
                "spacing": "1d",
                "chores": [
                    {
                        "key": "c",
                        "routine": "audit",
                        "mode": None,
                        "scopes": None,
                        "note": None,
                        "promote": None,
                        "urgency": None,
                    }
                ],
            }
        ],
    }
    result = plan([document], GardeningSnapshot(config=config, graphs={"review": "x"}, instant=NOW))
    assert not result.differences
    assert result.intentions[-1].action == "unchanged"


def test_declared_adopted_person_resolves_held_username_for_closure():
    shell = doc(
        "fixture: 1\nkind: shell\nname: shell\n"
        "people: [{key: op, username: alice, display_name: Alice, email: a@example.com, role: admin}]\n"
    )
    fixture = garden("""proposals:
- key: p
  routine: audit
  class: issue
  at: now
  title: Hi
  body: text
  closure: {kind: passed, by: op, at: now}
""")
    snapshot = snap(
        proposals={
            "id": {
                "routine_name": "audit",
                "class": "issue",
                "title": "Hi",
                "body": "text",
                "created_at": NOW,
                "project_id": "prj-1",
            }
        },
        closures={"id": {"closure": "passed", "item_outcome": None, "closed_by": "usr-1", "closed_at": NOW}},
        users=[{"username": "alice", "id": "usr-1"}],
        ledger_ids={"p": "id"},
        ledger_times={"p": NOW.isoformat()},
    )
    result = plan([shell, fixture], snapshot)
    assert not result.differences
    assert result.intentions[-1].context["closure_actor_id"] == "usr-1"
    assert result.intentions[-1].action == "unchanged"


def test_declared_person_username_takes_precedence_over_ledger_identity():
    shell = doc(
        "fixture: 1\nkind: shell\nname: shell\n"
        "people: [{key: op, username: alice, display_name: Alice, email: a@example.com, role: admin}]\n"
    )
    fixture = garden("""proposals:
- key: p
  routine: audit
  class: issue
  at: now
  title: Hi
  body: text
  closure: {kind: passed, by: op, at: now}
""")
    snapshot = snap(
        proposals={
            "id": {
                "routine_name": "audit",
                "class": "issue",
                "title": "Hi",
                "body": "text",
                "created_at": NOW,
                "project_id": "prj-1",
            }
        },
        closures={"id": {"closure": "passed", "item_outcome": None, "closed_by": "usr-current", "closed_at": NOW}},
        person_ids={"op": "usr-old"},
        users=[{"username": "alice", "id": "usr-current"}],
        ledger_ids={"p": "id"},
        ledger_times={"p": NOW.isoformat()},
    )
    result = plan([shell, fixture], snapshot)
    assert not result.differences
    assert result.intentions[-1].context["closure_actor_id"] == "usr-current"
    assert result.intentions[-1].action == "unchanged"


def test_new_declared_person_does_not_reuse_stale_ledger_actor():
    shell = doc(
        "fixture: 1\nkind: shell\nname: shell\n"
        "people: [{key: op, username: newuser, display_name: New, email: new@example.com, role: admin}]\n"
    )
    fixture = garden("""proposals:
- key: p
  routine: audit
  class: issue
  at: now
  title: Hi
  body: text
  closure: {kind: passed, by: op, at: now}
""")
    result = plan([shell, fixture], snap(person_ids={"op": "usr-old"}, users=[{"username": "old", "id": "usr-old"}]))
    assert result.intentions[-1].context["closure_actor_id"] is None
    assert result.intentions[-1].context["closure_actor_key"] == "op"


def test_missing_done_proposal_discards_stale_id_but_pending_reuses_it():
    fixture = garden("proposals: [{key: p, routine: audit, class: issue, at: now, title: Hi, body: text}]\n")
    done = snap(ledger_ids={"p": "stale"}, ledger_times={"p": "2020-01-01T00:00:00+00:00"})
    item = plan([fixture], done).intentions[-1]
    assert item.action == "create" and "id" not in item.context
    pending = snap(pending_ids={"p": "reserved"})
    item = plan([fixture], pending).intentions[-1]
    assert item.action == "create" and item.context["id"] == "reserved"


@pytest.mark.parametrize("report", ["text", "json"])
def test_timestamp_differences_are_cli_serializable(monkeypatch: pytest.MonkeyPatch, report: str) -> None:
    fixture = garden("""proposals:
- key: p
  routine: audit
  class: issue
  at: now
  title: Hi
  body: text
  closure: {kind: passed, by: op, at: now}
""")
    snapshot = snap(
        proposals={
            "id": {
                "routine_name": "audit",
                "class": "issue",
                "title": "Hi",
                "body": "text",
                "created_at": "2025-12-01T00:00:00+00:00",
                "project_id": "prj-1",
            }
        },
        closures={"id": {"closure": "passed", "closed_by": "usr", "closed_at": "2025-12-01T00:00:00+00:00"}},
        person_ids={"op": "usr"},
        ledger_ids={"p": "id"},
        ledger_times={"p": NOW.isoformat()},
    )
    result_plan = plan([fixture], snapshot)
    assert [difference.field for difference in result_plan.differences] == ["at", "closure"]
    assert result_plan.differences[0].fixture == NOW.isoformat()

    def workspace(_path: Path) -> Path:
        return Path("/workspace")

    def check(*_args: object, **_kwargs: object) -> ApplicationPlan:
        return result_plan

    monkeypatch.setattr(app, "workspace_root", workspace)
    monkeypatch.setattr(app, "check_fixtures", check)
    result = CliRunner().invoke(cli, ["fixture", "check", "test.yaml", "--env", "test", "--report", report])
    assert result.exit_code == 3
    assert NOW.isoformat() in result.output
    assert "2025-12-01T00:00:00+00:00" in result.output


def test_pending_routine_name_recovery_requires_matching_project_and_temporary_name():
    document = doc("""fixture: 1
kind: gardening
name: garden
routines: [{slug: p-Prune, name: Prune, project: alpha, graph_name: review, default_scope_slug: src}]
""")

    def snapshot(name: str, pending: Mapping[tuple[str, str], str]) -> GardeningSnapshot:
        return GardeningSnapshot(
            config={
                "projects": [{"slug": "alpha"}],
                "scopes": [{"slug": "src", "project": "alpha"}],
                "routines": [
                    {
                        "slug": "p-Prune",
                        "name": name,
                        "project": "alpha",
                        "graph_name": "review",
                        "default_scope_slug": "src",
                    }
                ],
            },
            graphs={"review": "x"},
            pending_routine_names=pending,
        )

    assert plan([document], snapshot("p-Prune", {})).intentions[0].action == "unreconciled"
    assert plan([document], snapshot("p-Prune", {("other", "p-Prune"): "Prune"})).intentions[0].action == "unreconciled"
    assert plan([document], snapshot("p-Prune", {("alpha", "p-Prune"): "Prune"})).intentions[0].action == "recover"
    assert plan([document], snapshot("Prune", {("alpha", "p-Prune"): "Prune"})).intentions[0].action == "acknowledge"
    assert plan([document], snapshot("foreign", {("alpha", "p-Prune"): "Prune"})).intentions[0].action == "unreconciled"
    changed = doc("""fixture: 1
kind: gardening
name: garden
routines: [{slug: p-Prune, name: Prune, project: alpha, graph_name: review,
            default_scope_slug: src, default_effort: high}]
""")
    result = plan([changed], snapshot("p-Prune", {("alpha", "p-Prune"): "Prune"}))
    assert result.intentions[0].action == "unreconciled"
    assert [difference.field for difference in result.differences] == ["default_effort"]


@pytest.mark.parametrize("prefix", ["", "p-"])
@pytest.mark.parametrize("name", ["", ", name: Prune", ", name: Other"])
def test_invalid_explicit_routine_slug_refused_only_on_create(prefix: str, name: str) -> None:
    document = doc(
        "fixture: 1\nkind: gardening\nname: garden\n"
        f"routines: [{{slug: Prune{name}, project: alpha, graph_name: review, default_scope_slug: src}}]\n"
    )
    config: dict[str, object] = {
        "projects": [{"slug": "alpha"}],
        "scopes": [{"slug": "src", "project": "alpha"}],
    }
    with pytest.raises(ApplicationRefusal, match="invalid routine slug"):
        plan([document], GardeningSnapshot(config=config, graphs={"review": "x"}), prefix)
    config["routines"] = [
        {
            "slug": prefix + "Prune",
            "name": "Other" if name.endswith("Other") else "Prune",
            "project": "alpha",
            "graph_name": "review",
            "default_scope_slug": "src",
        }
    ]
    assert (
        plan([document], GardeningSnapshot(config=config, graphs={"review": "x"}), prefix).intentions[0].action
        == "unchanged"
    )
