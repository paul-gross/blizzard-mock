"""Read-only application planning across complete inputs."""

import pytest

from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationRefusal,
    DeclarationView,
    Document,
    plan_application,
)
from blizzard_mock.mock_data.domain.fixture.shell import ShellHandler, ShellSnapshot
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture


class Reader:
    def __init__(self, snapshot: ShellSnapshot):
        self.value = snapshot
        self.calls = 0

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot:
        self.calls += 1
        return self.value


def doc(text: str, source: str = "fixture.yaml") -> Document:
    return Document(source, parse_fixture(text, source, {}))


def test_unsupported_second_file_is_refused_before_reads():
    reader = Reader(ShellSnapshot({}, frozenset(), frozenset(), frozenset()))
    documents = [
        doc("fixture: 1\nkind: shell\nname: first"),
        doc("fixture: 1\nkind: gardening\nname: second", "second.yaml"),
    ]
    with pytest.raises(ApplicationRefusal, match=r"second\.yaml:1: kind gardening is not yet applied"):
        plan_application(documents, {"shell": ShellHandler(reader)})
    assert reader.calls == 0


def test_shared_declarations_override_held_and_remain_project_scoped():
    view = DeclarationView.of(
        [
            doc("fixture: 1\nkind: shell\nname: x\nprojects: [{slug: alpha}]\n"),
            doc("fixture: 1\nkind: gardening\nname: x\nscopes: [{slug: s, project: alpha}]\n"),
        ]
    )
    held: dict[tuple[str, str | None, str], object] = {
        ("scope", "alpha", "s"): "held",
        ("scope", "beta", "s"): "other",
    }
    assert view.resolve("scope", "s", held, "alpha") != "held"
    assert view.resolve("scope", "s", held, "beta") == "other"
    assert view.resolve("scope", "s", held, "gamma") is None
    assert view.resolve("project", "alpha", {}) is not None


def test_declarations_index_sources_repositories_issues_hub_items_runners_and_chunks():
    view = DeclarationView.of(
        [
            doc(
                "fixture: 1\nkind: shell\nname: s\n"
                "work_sources: [{slug: gh, provider: github, locator: o/r, forge: f}]\n"
                "repositories: [{slug: r, forge: f, owner: o, repo: r, base_branch: main, credential: c}]\n"
            ),
            doc(
                "fixture: 1\nkind: backlog\nname: b\n"
                "issues: [{key: i, repo: r, title: T, body: B, author: a}]\n"
                "hub_items: [{key: h, project: p, source: hub, title: T, body: B}]\n"
            ),
            doc("fixture: 1\nkind: runners\nname: r\nrunners: [{key: rn, name: R, presence: online}]\n"),
            doc("fixture: 1\nkind: activity\nname: a\nchunks: [{key: c, work: [i], status: ready}]\n"),
        ]
    )
    for kind, key in (
        ("source", "gh"),
        ("repository", "r"),
        ("issue", "i"),
        ("hub_item", "h"),
        ("runner", "rn"),
        ("chunk", "c"),
    ):
        assert view.resolve(kind, key, {}) is not None, kind


def test_unscoped_resolution_refuses_cross_project_ambiguity():
    view = DeclarationView.of([doc("fixture: 1\nkind: gardening\nname: x\nscopes: [{slug: s, project: alpha}]\n")])
    held: dict[tuple[str, str | None, str], object] = {("scope", "alpha", "s"): "held"}
    result = view.resolve_unscoped("scope", "s", held)
    assert result is not None and result[0] == "alpha" and result[1] != "held"
    assert view.resolve_unscoped("scope", "missing", held) is None
    held[("scope", "beta", "s")] = "other"
    with pytest.raises(ApplicationRefusal, match="ambiguous scope reference s"):
        view.resolve_unscoped("scope", "s", held)


def test_complete_apply_resolves_forward_references_and_does_not_compare_secrets():
    reader = Reader(ShellSnapshot({}, frozenset(), frozenset({"token"}), frozenset()))
    documents = [
        doc(
            "fixture: 1\nkind: shell\nname: a\ncredentials:\n- {slug: c, forge: f, binding: github.token, secret: token}"
        ),
        doc("fixture: 1\nkind: shell\nname: b\nforges:\n- {slug: f, kind: github, api_base: 'http://localhost'}"),
    ]
    plan = plan_application(documents, {"shell": ShellHandler(reader)})
    assert {(item.kind, item.key, item.action) for item in plan.intentions} == {
        ("credential", "c", "create"),
        ("forge", "f", "create"),
    }
    assert reader.calls == 1


def test_adoption_diff_and_absent_secret_are_reported_without_secret_in_repr():
    reader = Reader(
        ShellSnapshot(
            {
                "work_sources": [{"slug": "s", "provider": "github", "locator": "old", "forge": "f"}],
                "forges": [{"slug": "f", "kind": "github", "api_base": "http://localhost"}],
            },
            frozenset(),
            frozenset(),
            frozenset(),
        )
    )
    document = doc("""fixture: 1
kind: shell
name: x
secrets: [{name: token, value: sensitive}]
work_sources: [{slug: s, provider: github, locator: new, forge: f}]
""")
    plan = plan_application([document], {"shell": ShellHandler(reader)})
    assert [(d.kind, d.key, d.field, d.env, d.fixture) for d in plan.differences] == [
        ("source", "s", "locator", "old", "new")
    ]
    assert "sensitive" not in repr(plan)
