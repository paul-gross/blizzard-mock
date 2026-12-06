import httpx2 as httpx
import pytest

from blizzard_mock.mock_data.internal.fixture_hub import GraphSync, HubRefusal, read_hub, sync_graphs


def _identity() -> dict[str, object]:
    return {
        "hub_admin": True,
        "permissions": [],
        "tenants": [
            {"tenant_id": "first", "permissions": ["config:edit", "graph:edit", "chunk:control"]},
            {"tenant_id": "second", "permissions": []},
        ],
    }


def test_reads_ordered_tenant_and_actual_inventory() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        responses: dict[str, object] = {
            "/api/me": _identity(),
            "/api/config/export": {"version": 3, "credentials": [{"slug": "synthetic"}]},
            "/api/credentials": {"credentials": [{"slug": "stored"}]},
            "/api/secrets": [{"name": "token", "retired": False, "value": "never retain"}],
        }
        return httpx.Response(200, json=responses[request.url.path])

    result = read_hub("http://localhost:1234", transport=httpx.MockTransport(handle))
    assert result.tenant_id == "first"
    assert result.credentials == [{"slug": "stored"}]
    assert result.secrets == {"token": False}
    assert [r.method for r in requests] == ["GET"] * 4
    assert "x-blizzard-tenant" not in requests[0].headers
    assert all(r.headers["x-blizzard-tenant"] == "first" for r in requests[1:])
    assert requests[1].url.params["version"] == "3"
    assert all(r.url.params["include_retired"] == "true" for r in requests[2:])


_REFUSED_IDENTITIES: list[dict[str, object]] = [
    {"hub_admin": False, "tenants": []},
    {"hub_admin": True, "tenants": []},
    {
        "hub_admin": True,
        "permissions": ["config:edit", "graph:edit", "chunk:control"],
        "tenants": [{"tenant_id": "first", "permissions": []}],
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
        read_hub("http://localhost:1234", transport=httpx.MockTransport(handle))
    assert paths == ["/api/me"]


def test_redirect_is_not_followed() -> None:
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(302, headers={"location": "http://elsewhere/unsafe"})

    with pytest.raises(HubRefusal, match="HTTP 302"):
        read_hub("http://localhost:1234", transport=httpx.MockTransport(handle))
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
