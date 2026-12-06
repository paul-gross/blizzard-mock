"""A backlog apply against a real mock forge: its round trips, its ledger rows, and its recovery."""

import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_forge import FixtureForge
from blizzard_mock.mock_data.internal.fixture_hub import HubRefusal, HubSnapshot, MintedHubItem
from tests.forge_world import REPO, forge
from tests.support.round_trips import HTTPObserver

INSTANT = datetime(2026, 3, 1, tzinfo=UTC)
SEED = ("POST", "/_seed/batch")


class _Bridge(httpx.BaseTransport):
    """Carries each request to an in-process forge app; after ``fail_after`` writes, every write fails."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.fail_after: int | None = None
        self.writes = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/_seed/batch" and b'"check":false' in request.content.replace(b" ", b""):
            if self.fail_after is not None and self.writes >= self.fail_after:
                raise httpx.ConnectError("injected forge failure", request=request)
            self.writes += 1
        response = self.client.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
            headers={"content-type": request.headers.get("content-type", "application/json")},
        )
        return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))


@pytest.fixture
def world(tmp_path: Path) -> Iterator[tuple[TestClient, _Bridge, HTTPObserver]]:
    with forge(tmp_path / "forge") as client:
        bridge = _Bridge(client)
        yield client, bridge, HTTPObserver(bridge)


def _collaborators(tmp_path: Path, observer: HTTPObserver) -> app.Collaborators:
    environment = FixtureEnvironment(
        {"BZ_FORGE_PORT": "4421"}, "http://127.0.0.1:1234", "http://127.0.0.1:4421", tmp_path, tmp_path
    )
    config: dict[str, object] = {
        "version": 3,
        "repositories": [{"slug": "toy", "owner": REPO.split("/")[0], "repo": REPO.split("/")[1]}],
    }

    def no_write(*_args: object) -> None:
        pytest.fail("a backlog apply wrote to the hub")

    def no_create(*_args: object) -> str:
        pytest.fail("apply without --tenant created a tenant")

    return app.Collaborators(
        lambda _env, _workspace: environment,
        lambda _url: [TenantRecord("tenant", "")],
        lambda _url: [],
        lambda _url, _tenant: HubSnapshot("tenant", config, [], {}),
        lambda _url, _tenant, _kinds: {},
        no_create,
        no_write,
        app.read_ledger,
        app.migrate_ledger,
        app.acknowledge,
        lambda env, url: FixtureForge(env, url, transport=observer),
    )


def _backlog(tmp_path: Path, issues: int, comments: int) -> Path:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    with sqlite3.connect(data / "hub.db") as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT OR IGNORE INTO tenants VALUES ('tenant', 'Tenant');
            CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, username TEXT NOT NULL, display_name TEXT NOT NULL,
                                              email TEXT, created_at DATETIME NOT NULL);
            INSERT OR IGNORE INTO users VALUES ('usr_dana', 'dana-user', 'Dana', NULL, '2026-01-01 00:00:00');
        """)
    app.acknowledge(tmp_path, "tenant", "person", "dana", "old", minted_id="usr_dana")
    document = tmp_path / "backlog.yaml"
    document.write_text(
        "fixture: 1\nkind: backlog\nname: work\nlabels: [{repo: toy, names: [bug, triage]}]\nissues:\n"
        + "".join(
            f"  - {{key: issue-{n}, repo: toy, title: Issue {n}, body: {{generate: {{paragraphs: 1}}}},"
            f" labels: [bug], author: dana, comments: {{generate: {{comments: {comments}, authors: [dana]}}}}}}\n"
            for n in range(issues)
        )
    )
    return document


def _forge_rows(tmp_path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(tmp_path / "fixtures" / "ledger.db") as db:
        return db.execute(
            "SELECT tenant_id, kind, key, store, minted_id, state FROM fixture_keys WHERE store = 'forge' ORDER BY 2, 3"
        ).fetchall()


def test_first_apply_checks_and_writes_each_batch_once_and_a_rerun_only_checks(
    tmp_path: Path, world: tuple[TestClient, _Bridge, HTTPObserver]
) -> None:
    client, _bridge, observer = world
    document = _backlog(tmp_path, issues=3, comments=60)
    collaborators = _collaborators(tmp_path, observer)

    plan = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert [(item.kind, item.action) for item in plan.intentions].count(("issue", "create")) == 3
    assert observer.requests == [SEED] * 6
    issues = client.get(f"/repos/{REPO}/issues", params={"state": "all", "per_page": 100}).json()
    numbers = {issue["title"]: issue["number"] for issue in issues}
    assert set(numbers) == {"Issue 0", "Issue 1", "Issue 2"}
    assert all(issue["user"]["login"] == "dana-user" for issue in issues)
    assert all([label["name"] for label in issue["labels"]] == ["bug"] for issue in issues)
    for number in numbers.values():
        thread = client.get(f"/repos/{REPO}/issues/{number}/comments", params={"per_page": 100}).json()
        assert len(thread) == 60
    assert {label["name"] for label in client.get(f"/repos/{REPO}/labels").json()} >= {"bug", "triage"}
    assert _forge_rows(tmp_path) == [
        *(("", "issue", f"issue-{n}", "forge", f"{REPO}#{numbers[f'Issue {n}']}", "done") for n in range(3)),
        ("", "label", f"{REPO}/bug", "forge", f"{REPO}/bug", "done"),
        ("", "label", f"{REPO}/triage", "forge", f"{REPO}/triage", "done"),
    ]

    observer.requests.clear()
    ledger = (tmp_path / "fixtures" / "ledger.db").read_bytes()
    again = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert {item.action for item in again.intentions} == {"unchanged"}
    assert observer.requests == [SEED] * 3
    assert (tmp_path / "fixtures" / "ledger.db").read_bytes() == ledger


@pytest.mark.parametrize("fail_after", [0, 1, 2])
def test_an_apply_stopped_after_any_write_finishes_on_rerun_with_whole_threads(
    tmp_path: Path, world: tuple[TestClient, _Bridge, HTTPObserver], fail_after: int
) -> None:
    client, bridge, observer = world
    document = _backlog(tmp_path, issues=3, comments=60)
    collaborators = _collaborators(tmp_path, observer)
    bridge.fail_after = fail_after

    with pytest.raises(app.ApplyFailure, match="forge request failed"):
        app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    written = client.get(f"/repos/{REPO}/issues", params={"state": "all"}).json()
    assert len(written) == fail_after
    bridge.fail_after = None
    rerun = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert rerun.differences == ()
    assert [item.action for item in rerun.intentions if item.kind == "issue"].count("create") == 3 - fail_after
    issues = client.get(f"/repos/{REPO}/issues", params={"state": "all"}).json()
    assert len(issues) == 3
    for issue in issues:
        thread = client.get(f"/repos/{REPO}/issues/{issue['number']}/comments", params={"per_page": 100}).json()
        assert len(thread) == 60
    assert [row[4] for row in _forge_rows(tmp_path) if row[1] == "issue"] == [
        f"{REPO}#{next(issue['number'] for issue in issues if issue['title'] == f'Issue {n}')}" for n in range(3)
    ]


class _Hub:
    """The hub's item route over the test store: each POST takes the counter's ref and mints an item and its chunk."""

    def __init__(self, runtime: Path) -> None:
        self.database = runtime / "data" / "hub.db"
        self.ledger = runtime / "fixtures" / "ledger.db"
        self.posts: list[tuple[str, dict[str, object]]] = []
        self.pending_at_post: list[tuple[object, ...]] = []
        self.lose_answer = False

    def post(self, _url: str, tenant: str, project: str, body: Mapping[str, object]) -> MintedHubItem:
        self.posts.append((project, dict(body)))
        with sqlite3.connect(self.ledger) as db:
            self.pending_at_post.extend(
                db.execute("SELECT key, minted_id, after_ref, state FROM fixture_keys WHERE kind = 'hub_item'")
            )
        with sqlite3.connect(self.database) as db:
            row = db.execute("SELECT next_ref FROM work_item_sequence WHERE source = 'hub'").fetchone()
            ref = row[0] if row else 1
            db.execute("INSERT OR REPLACE INTO work_item_sequence VALUES (?, 'hub', ?)", (tenant, ref + 1))
            chunk = f"ch_{ref}"
            db.execute(
                "INSERT INTO work_items VALUES (?, 'hub', ?, 'p_1', ?, ?, 'normal')",
                (tenant, str(ref), body["title"], body["body"]),
            )
            db.execute("INSERT INTO chunks VALUES (?, ?, 'u_1')", (tenant, chunk))
            db.execute("INSERT INTO chunk_work_refs VALUES (?, ?, 'hub', ?)", (tenant, chunk, str(ref)))
        if self.lose_answer:
            raise HubRefusal("hub request /api/work-sources/hub/items failed")
        return MintedHubItem(str(ref), chunk)


def _hub_items(tmp_path: Path, count: int) -> tuple[Path, _Hub, app.Collaborators]:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    with sqlite3.connect(data / "hub.db") as conn:
        conn.executescript("""
            CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO tenants VALUES ('tenant', 'Tenant');
            CREATE TABLE work_item_sequence (tenant_id TEXT NOT NULL, source TEXT NOT NULL, next_ref INTEGER NOT NULL,
                                             PRIMARY KEY (tenant_id, source));
            CREATE TABLE work_items (tenant_id TEXT NOT NULL, source TEXT NOT NULL, ref TEXT NOT NULL,
                                     project_id TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
                                     stated_priority TEXT);
            CREATE TABLE chunks (tenant_id TEXT NOT NULL, chunk_id TEXT PRIMARY KEY, urgency_id TEXT);
            CREATE TABLE chunk_work_refs (tenant_id TEXT NOT NULL, chunk_id TEXT NOT NULL, source TEXT NOT NULL,
                                          ref TEXT NOT NULL);
        """)
    document = tmp_path / "hub.yaml"
    document.write_text(
        "fixture: 1\nkind: backlog\nname: work\nhub_items:\n"
        + "".join(
            f"  - {{key: item-{n}, source: hub, project: default, title: Item {n}, body: Body {n}.}}\n"
            for n in range(count)
        )
    )
    hub = _Hub(tmp_path)

    def no_forge(*_args: object) -> FixtureForge:
        pytest.fail("a backlog of hub items called the forge")

    def ids(_url: str, _tenant: str, _kinds: set[str]) -> dict[tuple[str, str], str]:
        return {("project", "default"): "p_1", ("urgency", "standard"): "u_1"}

    collaborators = replace(
        _collaborators(tmp_path, HTTPObserver(httpx.MockTransport(lambda _request: httpx.Response(500)))),
        read_hub_ids=ids,
        forge=no_forge,
        post_hub_item=hub.post,
    )
    return document, hub, collaborators


def _hub_rows(tmp_path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(tmp_path / "fixtures" / "ledger.db") as db:
        return db.execute(
            "SELECT tenant_id, key, minted_id, after_ref, state FROM fixture_keys WHERE kind = 'hub_item' ORDER BY 2"
        ).fetchall()


def test_each_hub_item_takes_one_post_after_its_pending_row_and_a_rerun_takes_none(tmp_path: Path) -> None:
    document, hub, collaborators = _hub_items(tmp_path, 3)

    plan = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert [(item.key, item.action) for item in plan.intentions] == [(f"item-{n}", "create") for n in range(3)]
    assert hub.posts == [("default", {"title": f"Item {n}", "body": f"Body {n}."}) for n in range(3)]
    assert hub.pending_at_post == [
        ("item-0", None, 1, "pending"),
        ("item-0", "ch_1", None, "done"),
        ("item-1", None, 2, "pending"),
        ("item-0", "ch_1", None, "done"),
        ("item-1", "ch_2", None, "done"),
        ("item-2", None, 3, "pending"),
    ]
    assert _hub_rows(tmp_path) == [("tenant", f"item-{n}", f"ch_{n + 1}", None, "done") for n in range(3)]

    hub.posts.clear()
    again = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert {item.action for item in again.intentions} == {"unchanged"}
    assert hub.posts == []


def test_a_post_whose_answer_is_lost_leaves_a_pending_row_the_rerun_adopts(tmp_path: Path) -> None:
    document, hub, collaborators = _hub_items(tmp_path, 1)
    hub.lose_answer = True

    with pytest.raises(app.ApplyFailure, match="hub/items failed"):
        app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert _hub_rows(tmp_path) == [("tenant", "item-0", None, 1, "pending")]
    hub.lose_answer = False
    hub.posts.clear()
    rerun = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert [(item.key, item.action) for item in rerun.intentions] == [("item-0", "adopt")]
    assert hub.posts == []
    assert _hub_rows(tmp_path) == [("tenant", "item-0", "ch_1", None, "done")]


def test_an_issue_the_forge_holds_differently_is_unreconciled_and_not_written(
    tmp_path: Path, world: tuple[TestClient, _Bridge, HTTPObserver]
) -> None:
    client, _bridge, observer = world
    document = _backlog(tmp_path, issues=2, comments=1)
    collaborators = _collaborators(tmp_path, observer)
    app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)
    renamed = document.read_text().replace("title: Issue 0,", "title: Renamed,")
    document.write_text(renamed.replace("issue-1, repo: toy", "issue-new, repo: toy"))
    observer.requests.clear()

    plan = app.apply_fixtures([document], "work", tmp_path, now=lambda: INSTANT, collaborators=collaborators)

    assert [(d.key, d.field, d.env, d.fixture) for d in plan.differences] == [
        ("issue-0", "title", "Issue 0", "Renamed")
    ]
    assert [(item.key, item.action) for item in plan.intentions if item.kind == "issue"] == [
        ("issue-0", "unreconciled"),
        ("issue-new", "create"),
    ]
    assert observer.requests == [SEED, SEED]
    titles = sorted(issue["title"] for issue in client.get(f"/repos/{REPO}/issues", params={"state": "all"}).json())
    assert titles == ["Issue 0", "Issue 1", "Issue 1"]
