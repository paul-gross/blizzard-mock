from collections.abc import Sequence

from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    DeclarationView,
    Document,
    plan_application,
)
from blizzard_mock.mock_data.domain.fixture.models import (
    ActivityFixture,
    BacklogFixture,
    CodebaseFixture,
    GardeningFixture,
    GraphsFixture,
    RunnersFixture,
    Running,
    ShellFixture,
)
from blizzard_mock.mock_data.domain.fixture.prefix import generated_event_key, prefix_fixtures


def test_prefix_across_documents_and_preserves_sources():
    shell = ShellFixture.model_validate(
        {
            "fixture": 1,
            "kind": "shell",
            "name": "shell",
            "secrets": [{"name": "token", "value": "token"}],
            "credentials": [{"slug": "cred", "forge": "forge", "binding": "x", "secret": "token"}],
            "work_sources": [
                {
                    "slug": "source",
                    "provider": "github",
                    "locator": "owner/repo",
                    "forge": "forge",
                    "credential": "cred",
                }
            ],
            "repositories": [
                {
                    "slug": "repo",
                    "forge": "forge",
                    "owner": "owner",
                    "repo": "repo",
                    "base_branch": "main",
                    "credential": "cred",
                }
            ],
            "projects": [
                {
                    "slug": "project",
                    "sources": ["source", "external"],
                    "repositories": ["repo"],
                    "repository_branches": {"repo": "main"},
                }
            ],
            "urgencies": [{"slug": "high"}],
            "urgency_order": ["high", "external"],
            "people": [
                {
                    "key": "person",
                    "username": "dana",
                    "display_name": "Dana",
                    "email": "dana@example.com",
                    "role": "admin",
                }
            ],
        }
    )
    backlog = BacklogFixture.model_validate(
        {
            "fixture": 1,
            "kind": "backlog",
            "name": "b",
            "issues": [
                {
                    "key": "issue",
                    "repo": "repo",
                    "title": "repo",
                    "body": "person",
                    "author": "person",
                    "comments": [{"author": "external", "body": "x"}],
                }
            ],
        }
    )
    code = CodebaseFixture.model_validate(
        {
            "fixture": 1,
            "kind": "codebase",
            "name": "c",
            "repo": {"owner": "owner", "name": "repo", "default_branch": "main"},
            "history": [{"message": "repo", "author": "person", "at": "-1d", "files": {"repo": "repo"}}],
        }
    )
    original = shell.model_dump()
    b, c, s = prefix_fixtures([backlog, code, shell], "p-")
    assert isinstance(s, ShellFixture) and isinstance(b, BacklogFixture) and isinstance(c, CodebaseFixture)
    assert shell.model_dump() == original
    assert s.work_sources[0].locator == "owner/p-repo"
    assert s.repositories[0].owner == "owner" and s.repositories[0].repo == "p-repo"
    assert s.credentials[0].secret == "p-token"
    assert s.projects[0].sources == ["p-source", "external"]
    assert s.projects[0].repository_branches == {"p-repo": "main"}
    assert s.people[0].email == "p-dana@example.com"
    assert b.issues[0].key == "p-issue" and b.issues[0].author == "p-person"
    assert isinstance(b.issues[0].comments, list)
    assert b.issues[0].title == "repo" and b.issues[0].comments[0].author == "external"
    assert c.repo.name == "p-repo" and c.history[0].files == {"repo": "repo"}


def test_activity_gardening_and_runners():
    graphs = GraphsFixture.model_validate(
        {
            "fixture": 1,
            "kind": "graphs",
            "name": "g",
            "packaged": ["packaged"],
            "graphs": [{"definition": {"name": "graph", "nodes": ["graph"]}}],
        }
    )
    garden = GardeningFixture.model_validate(
        {
            "fixture": 1,
            "kind": "gardening",
            "name": "g",
            "scopes": [{"slug": "scope"}],
            "routines": [{"slug": "routine", "graph_name": "graph", "default_scope_slug": "scope"}],
            "cadences": [
                {"slug": "cadence", "chores": [{"key": "chore", "routine": "routine", "scopes": ["scope", "external"]}]}
            ],
        }
    )
    runners = RunnersFixture.model_validate(
        {
            "fixture": 1,
            "kind": "runners",
            "name": "r",
            "hosts": [
                {
                    "key": "host",
                    "name": "Host",
                    "presence": "online",
                    "subscriptions": [{"slug": "sub", "name": "Sub", "provider": "p"}],
                }
            ],
            "runners": [
                {"key": "runner", "name": "Runner", "presence": "online", "host": "host", "subscription": "sub"}
            ],
        }
    )
    activity = ActivityFixture.model_validate(
        {
            "fixture": 1,
            "kind": "activity",
            "name": "log",
            "chunks": [{"key": "chunk", "status": "ready", "work": ["external"], "runner": "self", "graph": "graph"}],
            "events": [{"kind": "needs-human", "at": "-1d", "chunk": "chunk", "runner": "runner"}],
        }
    )
    a, g, r, gr = prefix_fixtures([activity, garden, runners, graphs], "p-")
    assert (
        isinstance(a, ActivityFixture)
        and isinstance(g, GardeningFixture)
        and isinstance(r, RunnersFixture)
        and isinstance(gr, GraphsFixture)
    )
    assert a.events[0].key == "p-log#1" and a.events[0].chunk == "p-chunk"
    assert a.chunks[0].runner == "self" and a.chunks[0].work == ["external"]
    assert a.chunks[0].graph == "p-graph"
    assert g.cadences[0].chores[0].scopes == ["p-scope", "external"]
    assert g.routines[0].graph_name == "p-graph"
    assert r.runners[0].host == "p-host" and r.runners[0].subscription == "p-sub"
    assert gr.packaged == ["packaged"] and gr.graphs[0].definition["nodes"] == ["graph"]
    assert generated_event_key("log", 2, "p-") == "p-log#generated-2"


def test_routine_effective_identity_and_references() -> None:
    garden = GardeningFixture.model_validate(
        {
            "fixture": 1,
            "kind": "gardening",
            "name": "garden",
            "routines": [
                {"name": "named", "graph_name": "graph", "default_scope_slug": "scope"},
                {"name": "Cleanup job", "graph_name": "graph", "default_scope_slug": "scope"},
                {"slug": "explicit", "name": "display", "graph_name": "graph", "default_scope_slug": "scope"},
                {"slug": "slug-only", "graph_name": "graph", "default_scope_slug": "scope"},
            ],
            "cadences": [
                {
                    "slug": "cadence",
                    "chores": [
                        {"key": f"chore-{i}", "routine": name}
                        for i, name in enumerate(
                            ["named", "Cleanup job", "explicit", "slug-only", "display", "external"]
                        )
                    ],
                }
            ],
            "proposals": [
                {"key": name, "routine": name, "class": "c", "at": "now", "title": "t", "body": "b"}
                for name in ["named", "explicit", "slug-only", "display", "external"]
            ],
        }
    )
    original = garden.model_dump()
    (result,) = prefix_fixtures([garden], "p-")
    assert isinstance(result, GardeningFixture)
    assert [(r.slug, r.name) for r in result.routines] == [
        ("p-named", "named"),
        ("p-Cleanup job", "Cleanup job"),
        ("p-explicit", "display"),
        ("p-slug-only", "slug-only"),
    ]
    expected = ["p-named", "p-explicit", "p-slug-only", "display", "external"]
    assert [c.routine for c in result.cadences[0].chores] == [
        "p-named",
        "p-Cleanup job",
        "p-explicit",
        "p-slug-only",
        "display",
        "external",
    ]
    assert [p.routine for p in result.proposals] == expected
    assert garden.model_dump() == original
    (unprefixed,) = prefix_fixtures([garden], "")
    assert isinstance(unprefixed, GardeningFixture)
    assert unprefixed.routines[0].slug is None
    assert unprefixed.routines[0].name == "named"


def test_planning_preserves_generated_slug_and_sparse_presence() -> None:
    garden = GardeningFixture.model_validate(
        {
            "fixture": 1,
            "kind": "gardening",
            "name": "garden",
            "routines": [{"name": "prune", "graph_name": "graph", "default_scope_slug": "scope"}],
            "cadences": [{"slug": "yearly", "chores": [{"key": "chore", "routine": "prune"}]}],
            "proposals": [{"key": "p", "routine": "prune", "class": "c", "at": "now", "title": "t", "body": "b"}],
        }
    )

    class Handler:
        def validate(self, documents: Sequence[Document]) -> None:
            pass

        def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
            fixture = documents[0].fixture
            assert isinstance(fixture, GardeningFixture)
            routine = fixture.routines[0]
            assert routine.model_dump(exclude_unset=True) == {
                "slug": "p-prune",
                "name": "prune",
                "graph_name": "graph",
                "default_scope_slug": "scope",
            }
            assert declarations.resolve("routine", "p-prune", {}) is routine
            assert fixture.cadences[0].chores[0].routine == "p-prune"
            assert fixture.proposals[0].routine == "p-prune"
            return ApplicationPlan((), ())

    plan_application([Document("garden", garden)], {"gardening": Handler()}, "p-")
    assert garden.routines[0].slug is None


def test_thread_authors_and_reserved_runner_identity():
    shell = ShellFixture.model_validate(
        {
            "fixture": 1,
            "kind": "shell",
            "name": "s",
            "people": [
                {
                    "key": "person",
                    "username": "person",
                    "display_name": "Person",
                    "email": "p@example.com",
                    "role": "guest",
                }
            ],
        }
    )
    backlog = BacklogFixture.model_validate(
        {
            "fixture": 1,
            "kind": "backlog",
            "name": "b",
            "issues": [
                {
                    "key": "issue",
                    "repo": "outside",
                    "title": "title",
                    "body": "body",
                    "author": "outside",
                    "comments": {"generate": {"comments": 2, "authors": ["person", "outside"]}},
                }
            ],
        }
    )
    runners = RunnersFixture.model_validate(
        {
            "fixture": 1,
            "kind": "runners",
            "name": "r",
            "runners": [{"key": "self", "name": "Self", "presence": "online"}],
        }
    )
    activity = ActivityFixture.model_validate(
        {
            "fixture": 1,
            "kind": "activity",
            "name": "log",
            "chunks": [
                {"key": "c", "status": "running", "work": ["issue", "outside"], "node": "work", "runner": "self"}
            ],
            "events": [
                {"kind": "needs-human", "at": "-1d", "runner": "self"},
                {"key": "explicit", "kind": "needs-human", "at": "-1d", "chunk": "outside", "runner": "outside"},
            ],
        }
    )
    original = [x.model_dump() for x in (shell, backlog, runners, activity)]
    _, b, r, a = prefix_fixtures([shell, backlog, runners, activity], "p-")
    assert isinstance(b, BacklogFixture) and not isinstance(b.issues[0].comments, list)
    assert b.issues[0].comments.generate.authors == ["p-person", "outside"]
    assert b.issues[0].repo == "outside" and b.issues[0].author == "outside"
    assert isinstance(r, RunnersFixture) and r.runners[0].key == "self"
    assert isinstance(a, ActivityFixture)
    assert a.chunks[0].runner == "self" and a.chunks[0].work == ["p-issue", "outside"]
    assert [(e.key, e.runner, e.chunk) for e in a.events] == [
        ("p-log#1", "self", None),
        ("p-explicit", "outside", "outside"),
    ]
    assert [x.model_dump() for x in (shell, backlog, runners, activity)] == original


def test_two_prefixed_copies_declare_different_branches() -> None:
    activity = ActivityFixture.model_validate(
        {
            "fixture": 1,
            "kind": "activity",
            "name": "log",
            "chunks": [
                {
                    "key": "chunk",
                    "status": "ready",
                    "work": ["external"],
                    "pull_requests": [
                        {
                            "repo": "shared",
                            "branch": "feat/x",
                            "state": "open",
                            "commits": [{"message": "m", "author": "person", "at": "-1h", "files": {"a": "b"}}],
                        }
                    ],
                    "artifacts": [
                        {"name": "commit", "kind": "git_commit", "node": "build", "repo": "shared", "branch": "feat/x"},
                        {"name": "notes", "kind": "asset", "node": "build"},
                    ],
                }
            ],
        }
    )
    shell = ShellFixture.model_validate(
        {
            "fixture": 1,
            "kind": "shell",
            "name": "s",
            "people": [
                {"key": "person", "username": "p", "display_name": "P", "email": "p@example.com", "role": "guest"}
            ],
        }
    )
    copies: list[tuple[str, str | None, str | None, str]] = []
    for prefix in ("a-", "b-"):
        _, result = prefix_fixtures([shell, activity], prefix)
        assert isinstance(result, ActivityFixture)
        [chunk] = result.chunks
        [pull] = chunk.pull_requests
        assert pull.repo == "shared"
        copies.append((pull.branch, chunk.artifacts[0].branch, chunk.artifacts[1].branch, pull.commits[0].author))
    assert copies == [
        ("a-feat/x", "a-feat/x", None, "a-person"),
        ("b-feat/x", "b-feat/x", None, "b-person"),
    ]
    assert activity.chunks[0].pull_requests[0].branch == "feat/x"


def test_a_prefix_prefixes_each_environment_a_chunk_declares() -> None:
    activity = ActivityFixture.model_validate(
        {
            "fixture": 1,
            "kind": "activity",
            "name": "log",
            "chunks": [
                {"key": "c", "status": "running", "node": "build", "runner": "r", "work": ["i"], "environments": ["e1"]}
            ],
        }
    )
    [result] = prefix_fixtures([activity], "a-")
    assert isinstance(result, ActivityFixture)
    [chunk] = result.chunks
    assert isinstance(chunk, Running) and chunk.environments == ["a-e1"]
