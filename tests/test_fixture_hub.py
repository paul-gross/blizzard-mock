import json

import httpx2 as httpx
import pytest
import yaml

from blizzard_mock.mock_data.domain.fixture.graph_structure import LAND_ACTION, structure_of_definition
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal.fixture_hub import (
    GraphSync,
    HubRefusal,
    MintedHubItem,
    TenantNameRefused,
    create_tenant,
    list_open_tenants,
    post_hub_item,
    read_graph_structures,
    read_graphs,
    read_hub,
    read_identity,
    sync_graphs,
)
from tests.support.round_trips import HTTPObserver


def _identity() -> dict[str, object]:
    return {
        "hub_admin": True,
        "permissions": [],
        "tenants": [
            {
                "tenant_id": "first",
                "name": "one",
                "permissions": ["config:edit", "graph:edit", "chunk:control", "chunk:ingest"],
            },
            {"tenant_id": "second", "name": "two", "permissions": []},
            {
                "tenant_id": "third",
                "name": "three",
                "permissions": ["config:edit", "graph:edit", "chunk:control", "chunk:ingest"],
            },
        ],
    }


def test_graph_inventory_reads_only_requested_effective_definitions() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-blizzard-tenant"] == "first"
        if request.url.path == "/api/graphs":
            return httpx.Response(
                200,
                json=[
                    {"name": "custom", "graph_id": "old", "effective": False},
                    {"name": "custom", "graph_id": "new", "effective": True},
                    {"name": "packaged", "graph_id": "package", "effective": True},
                ],
            )
        assert request.url.path == "/api/graphs/new"
        return httpx.Response(200, json={"definition_yaml": "name: custom"})

    transport = HTTPObserver(httpx.MockTransport(handle))
    assert read_graphs("http://localhost:1234", "first", {"custom", "missing"}, transport=transport) == {
        "custom": "name: custom",
        "packaged": "",
    }
    assert transport.requests == [("GET", "/api/graphs"), ("GET", "/api/graphs/new")]
    transport.requests.clear()
    assert set(read_graphs("http://localhost:1234", "first", set(), transport=transport)) == {"custom", "packaged"}
    assert transport.requests == [("GET", "/api/graphs")]


def test_reads_ordered_tenant_and_actual_inventory() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        responses: dict[str, object] = {
            "/api/me": _identity(),
            "/api/config/export": {"version": 3, "credentials": [{"slug": "synthetic"}]},
            "/api/credentials": {"credentials": [{"slug": "stored"}]},
            "/api/secrets": [{"name": "token", "retired": False, "value": "never retain"}],
            "/api/settings": {"default_urgency": {"urgency_id": "urg_1", "slug": "standard"}, "default_graph": "x"},
        }
        return httpx.Response(200, json=responses[request.url.path])

    result = read_hub("http://localhost:1234", "first", transport=httpx.MockTransport(handle))
    assert result.tenant_id == "first"
    assert result.credentials == [{"slug": "stored"}]
    assert result.secrets == {"token": False}
    assert result.config["settings"] == {"default_graph": "x"}
    assert [r.method for r in requests] == ["GET"] * 5
    assert "x-blizzard-tenant" not in requests[0].headers
    assert all(r.headers["x-blizzard-tenant"] == "first" for r in requests[1:])
    assert requests[1].url.params["version"] == "3"
    assert all(r.url.params["include_retired"] == "true" for r in requests[2:4])


_REFUSED_IDENTITIES: list[dict[str, object]] = [
    {"hub_admin": False, "tenants": []},
    {"hub_admin": True, "tenants": []},
    {
        "hub_admin": True,
        "permissions": ["config:edit", "graph:edit", "chunk:control", "chunk:ingest"],
        "tenants": [{"tenant_id": "first", "permissions": []}],
    },
    {
        "hub_admin": True,
        "tenants": [{"tenant_id": "first", "permissions": ["config:edit", "graph:edit", "chunk:control"]}],
    },
    {"hub_admin": "true", "tenants": []},
]


@pytest.mark.parametrize("identity", _REFUSED_IDENTITIES)
def test_refuses_identity_before_scoped_reads(identity: dict[str, object]) -> None:
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=identity)

    with pytest.raises(HubRefusal):
        read_hub("http://localhost:1234", "first", transport=httpx.MockTransport(handle))
    assert paths == ["/api/me"]


def test_redirect_is_not_followed() -> None:
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(302, headers={"location": "http://elsewhere/unsafe"})

    with pytest.raises(HubRefusal, match="HTTP 302"):
        read_hub("http://localhost:1234", "first", transport=httpx.MockTransport(handle))
    assert paths == ["/api/me"]


def test_read_ids_uses_public_tenant_inventories() -> None:
    from blizzard_mock.mock_data.internal.fixture_hub import read_hub_ids

    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        responses: dict[str, object] = {
            "/api/forges": {"forges": [{"slug": "mock", "forge_id": "fg_1"}]},
            "/api/projects": {"projects": [{"slug": "default", "project_id": "p_1"}]},
            "/api/work-sources": {
                "sources": [
                    {"slug": "hub", "work_source_id": None, "built_in": True},
                    {"slug": "work", "work_source_id": "ws_1"},
                ]
            },
        }
        return httpx.Response(200, json=responses[request.url.path])

    assert read_hub_ids(
        "http://localhost:1234", "first", {"forge", "project", "source"}, transport=httpx.MockTransport(handle)
    ) == {
        ("forge", "mock"): "fg_1",
        ("project", "default"): "p_1",
        ("source", "work"): "ws_1",
        ("source", "hub"): "hub",
    }
    assert all(request.headers["x-blizzard-tenant"] == "first" for request in calls)


def test_sync_graphs_posts_untenanted_and_names_each_failed_graph() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        entries = [{"name": "g1", "status": "failed"}, {"name": "g2", "status": "unchanged"}]
        tenant = {"tenant_id": "first", "name": "alpha", "ok": False, "entries": entries}
        return httpx.Response(200, json={"ok": False, "tenants": [tenant]})

    assert sync_graphs("http://localhost:1234", transport=httpx.MockTransport(handle)) == GraphSync(
        ok=False, failed=("alpha / g1",)
    )
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/api/admin/graphs/sync")
    assert request.content == b"{}"
    assert "x-blizzard-tenant" not in request.headers


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"ok": True, "tenants": []}),
        httpx.Response(200, json={"ok": "yes", "tenants": []}),
        httpx.Response(200, content=b"not json"),
    ],
)
def test_sync_graphs_refuses_a_failed_or_malformed_reply(response: httpx.Response) -> None:
    with pytest.raises(HubRefusal):
        sync_graphs("http://localhost:1234", transport=httpx.MockTransport(lambda _request: response))


def _scoped(identity: dict[str, object]) -> tuple[list[httpx.Request], httpx.MockTransport]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        responses: dict[str, object] = {
            "/api/me": identity,
            "/api/config/export": {"version": 3},
            "/api/credentials": {"credentials": []},
            "/api/secrets": [],
            "/api/settings": {},
        }
        return httpx.Response(200, json=responses[request.url.path])

    return requests, httpx.MockTransport(handle)


def test_reads_selected_tenant_rather_than_first() -> None:
    requests, transport = _scoped(_identity())

    result = read_hub("http://localhost:1234", "third", transport=transport)

    assert result.tenant_id == "third"
    assert [r.url.path for r in requests] == [
        "/api/me",
        "/api/config/export",
        "/api/credentials",
        "/api/secrets",
        "/api/settings",
    ]
    assert "x-blizzard-tenant" not in requests[0].headers
    assert all(r.headers["x-blizzard-tenant"] == "third" for r in requests[1:])


@pytest.mark.parametrize("tenant_id", ["second", "absent"])
def test_refuses_selected_tenant_unlisted_or_without_permissions(tenant_id: str) -> None:
    requests, transport = _scoped(_identity())

    with pytest.raises(HubRefusal, match="selected tenant"):
        read_hub("http://localhost:1234", tenant_id, transport=transport)
    assert [r.url.path for r in requests] == ["/api/me"]


def test_read_identity_lists_tenants_in_order_without_tenant_header() -> None:
    requests, transport = _scoped(_identity())

    assert read_identity("http://localhost:1234", transport=transport) == [
        TenantRecord("first", "one"),
        TenantRecord("second", "two"),
        TenantRecord("third", "three"),
    ]
    assert [r.url.path for r in requests] == ["/api/me"]
    assert "x-blizzard-tenant" not in requests[0].headers


def test_list_open_tenants_drops_closed_without_tenant_header() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=[
                {"tenant_id": "t_1", "name": "one", "state": "open"},
                {"tenant_id": "t_2", "name": "two", "state": "closed"},
                {"tenant_id": "t_3", "name": "three", "state": "open"},
            ],
        )

    tenants = list_open_tenants("http://localhost:1234", transport=httpx.MockTransport(handle))

    assert tenants == [TenantRecord("t_1", "one"), TenantRecord("t_3", "three")]
    assert [(r.method, r.url.path) for r in requests] == [("GET", "/api/admin/tenants")]
    assert "x-blizzard-tenant" not in requests[0].headers


def test_create_tenant_posts_name_without_tenant_header() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json={"tenant_id": "t_new", "name": "fresh", "state": "open"})

    assert create_tenant("http://localhost:1234", "fresh", transport=httpx.MockTransport(handle)) == "t_new"
    assert [(r.method, r.url.path) for r in requests] == [("POST", "/api/admin/tenants")]
    assert json.loads(requests[0].content) == {"name": "fresh"}
    assert "x-blizzard-tenant" not in requests[0].headers


def test_post_hub_item_mints_in_the_project_of_the_tenant() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json={"source": "hub", "ref": "3", "title": "T", "chunk_id": "ch_1"})

    minted = post_hub_item(
        "http://localhost:1234", "t_2", "default", {"title": "T", "body": "B"}, transport=httpx.MockTransport(handle)
    )

    assert minted == MintedHubItem("3", "ch_1")
    [request] = requests
    assert (request.method, request.url.path) == ("POST", "/api/work-sources/hub/items")
    assert request.url.params["project"] == "default"
    assert request.headers["x-blizzard-tenant"] == "t_2"
    assert json.loads(request.content) == {"title": "T", "body": "B"}


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "http://elsewhere/unsafe"}),
        httpx.Response(422, json={"detail": "project_required"}),
        httpx.Response(201, json={"ref": 3, "chunk_id": "ch_1"}),
        httpx.Response(201, content=b"not json"),
    ],
)
def test_post_hub_item_refuses_a_redirect_a_failure_or_a_malformed_reply(response: httpx.Response) -> None:
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return response

    with pytest.raises(HubRefusal):
        post_hub_item("http://localhost:1234", "t_1", "default", {}, transport=httpx.MockTransport(handle))
    assert paths == ["/api/work-sources/hub/items"]


def test_create_tenant_refused_name_is_distinct_refusal() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "bad name"})

    with pytest.raises(TenantNameRefused, match="Bad Name"):
        create_tenant("http://localhost:1234", "Bad Name", transport=httpx.MockTransport(handle))


def test_graph_structure_reads_the_nodes_choices_and_edges_of_each_named_effective_graph() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-blizzard-tenant"] == "first"
        if request.url.path == "/api/graphs":
            return httpx.Response(
                200,
                json=[
                    {"name": "gated", "graph_id": "g_old", "effective": False},
                    {"name": "gated", "graph_id": "g_new", "effective": True},
                    {"name": "other", "graph_id": "g_other", "effective": True},
                ],
            )
        assert request.url.path == "/api/graphs/g_new"
        return httpx.Response(
            200,
            json={
                "entry_node_id": "n1",
                "definition_yaml": "name: gated\nentry: build\nnodes: {}\n",
                "nodes": [
                    {
                        "node_id": "n1",
                        "name": "build",
                        "executor": "runner",
                        "judged_by": "graph",
                        "choices": [{"choice_id": "c1", "name": "done"}],
                    },
                    {"node_id": "n2", "name": "signoff", "executor": "hub", "judged_by": "human"},
                ],
                "edges": [{"from_node_id": "n1", "choice_id": "c1", "to_node_name": "signoff"}],
            },
        )

    transport = HTTPObserver(httpx.MockTransport(handle))
    found = read_graph_structures("http://localhost:1234", "first", {"gated", "missing"}, transport=transport)

    assert transport.requests == [("GET", "/api/graphs"), ("GET", "/api/graphs/g_new")]
    graph = found["gated"]
    assert set(found) == {"gated"}
    assert (graph.graph_id, graph.entry_node_id) == ("g_new", "n1")
    assert [(node.node_id, node.name, node.executor, node.judged_by, node.action) for node in graph.nodes] == [
        ("n1", "build", "runner", "graph", None),
        ("n2", "signoff", "hub", "human", None),
    ]
    build = graph.node("build")
    assert build is not None
    assert build.choices == (("done", "c1"),)
    assert [(edge.from_node_id, edge.choice_id, edge.to_node_name) for edge in graph.edges_from("n1")] == [
        ("n1", "c1", "signoff")
    ]


def test_graph_structure_refuses_a_node_without_an_id() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/graphs":
            return httpx.Response(200, json=[{"name": "gated", "graph_id": "g", "effective": True}])
        return httpx.Response(200, json={"entry_node_id": "n1", "nodes": [{"name": "build"}], "edges": []})

    with pytest.raises(HubRefusal):
        read_graph_structures("http://localhost:1234", "first", {"gated"}, transport=httpx.MockTransport(handle))


_LANDING = """\
name: landing
entry: build
nodes:
  build:
    executor: runner
    judgement:
      choices:
        built: {to: deliver}
  deliver:
    executor: hub
    action: land
    bounce_cap: 3
    judgement:
      choices:
        landed: {to: done}
        conflict: {to: build}
  record:
    executor: hub
    action: record-findings
    judgement:
      choices:
        recorded: {to: done}
"""


def test_a_held_and_a_declared_graph_give_the_same_land_node_and_cap() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/graphs":
            return httpx.Response(200, json=[{"name": "landing", "graph_id": "g", "effective": True}])
        node = {"executor": "hub", "judged_by": "graph"}
        return httpx.Response(
            200,
            json={
                "entry_node_id": "n1",
                "definition_yaml": _LANDING,
                "nodes": [
                    {**node, "node_id": "n1", "name": "build", "executor": "runner", "judged_by": "worker"},
                    {**node, "node_id": "n2", "name": "deliver", "action": "land"},
                    {**node, "node_id": "n3", "name": "record", "action": "record-findings"},
                ],
                "edges": [],
            },
        )

    held = read_graph_structures("http://localhost:1234", "first", {"landing"}, transport=httpx.MockTransport(handle))
    declared = structure_of_definition(yaml.safe_load(_LANDING))
    assert declared is not None
    for graph in (held["landing"], declared):
        assert [(node.name, node.action, node.bounce_cap) for node in graph.nodes] == [
            ("build", None, None),
            ("deliver", LAND_ACTION, 3),
            ("record", "record-findings", None),
        ]
