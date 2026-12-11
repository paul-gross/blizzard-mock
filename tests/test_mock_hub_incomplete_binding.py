"""The recovery release is fenced by the observed route and token."""

import pytest
from fastapi.testclient import TestClient

from blizzard_mock.mock_hub.app import create_app
from blizzard_mock.mock_hub.domain.models import ChunkStatus


@pytest.mark.parametrize(
    ("changes", "code", "reason"),
    [
        ({"route_token": "wrong"}, 403, None),
        ({"epoch": 1}, 409, "stale"),
        ({"route_id": "old"}, 409, "stale"),
        ({"workspace_id": "other"}, 409, "stale"),
        ({"environment_ids": ["other"]}, 409, "stale"),
        ({"local_environment_ids": ["e1"], "local_workspace_ids": ["w"]}, 409, "stale"),
    ],
)
def test_recovery_is_fenced(changes: dict[str, object], code: int, reason: str | None) -> None:
    client = TestClient(create_app())
    runner = client.post("/api/runners", json={"name": "r"}).json()
    headers = {"Authorization": f"Bearer {runner['token']}"}
    client.post(
        "/api/fleet/runners",
        headers=headers,
        json={"workspace_id": "w", "capabilities": [{"harness_id": "claude_code", "default": True}]},
    )
    chunk = client.post("/_seed/chunk", json={"entry": "b", "nodes": {"b": {"executor": "runner"}}}).json()["chunk_id"]
    claim = client.post(
        "/api/fleet/routes", headers=headers, json={"chunk_id": chunk, "workspace_id": "w", "environment_ids": ["e1"]}
    ).json()
    status = client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk}).json()[0]
    body = {
        "epoch": 0,
        "route_token": claim["route_token"],
        "route_id": status["route_id"],
        "workspace_id": "w",
        "environment_ids": ["e1"],
        "local_environment_ids": [],
        "local_workspace_ids": [],
    }
    path = f"/api/fleet/chunks/{chunk}/release-incomplete-binding"
    refused = client.post(path, headers=headers, json={**body, **changes})
    assert refused.status_code == code
    if reason is not None:
        assert refused.json()["reason"] == reason
        assert "chunk_id" not in refused.json()
    assert (
        client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk}).json()[0]["route_id"]
        == status["route_id"]
    )
    accepted = client.post(path, headers=headers, json=body)
    assert accepted.status_code == 200
    after = client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk}).json()[0]
    assert after["route_id"] is None and after["route_environment_ids"] is None
    claim2 = client.post(
        "/api/fleet/routes", headers=headers, json={"chunk_id": chunk, "workspace_id": "w", "environment_ids": ["e1"]}
    )
    assert claim2.status_code == 201
    assert (
        client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk}).json()[0]["route_id"]
        != status["route_id"]
    )


def test_active_dormant_release_fences_route_and_needs_no_token() -> None:
    client = TestClient(create_app())
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    other = client.post("/api/runners", json={"name": "other"}).json()
    headers = {"Authorization": f"Bearer {owner['token']}"}
    foreign = {"Authorization": f"Bearer {other['token']}"}
    client.post(
        "/api/fleet/runners",
        headers=headers,
        json={"workspace_id": "w", "capabilities": [{"harness_id": "claude_code", "default": True}]},
    )
    chunk = client.post("/_seed/chunk", json={"entry": "b", "nodes": {"b": {"executor": "runner"}}}).json()["chunk_id"]
    claim_body = {"chunk_id": chunk, "workspace_id": "w", "environment_ids": ["e1"]}
    assert client.post("/api/fleet/routes", headers=headers, json=claim_body).status_code == 201
    statuses = "/api/fleet/chunk-statuses"
    route = client.get(statuses, headers=headers, params={"chunk_id": chunk}).json()[0]
    body = {
        "kind": "active-dormant",
        "epoch": 0,
        "route_id": route["route_id"],
        "workspace_id": "w",
        "environment_ids": ["e1"],
    }
    path = f"/api/fleet/chunks/{chunk}/release-incomplete-binding"
    assert client.post(path, headers=foreign, json=body).status_code == 403
    changes_list: list[dict[str, object]] = [
        {"epoch": 1},
        {"route_id": "old"},
        {"workspace_id": "other"},
        {"environment_ids": []},
    ]
    for changes in changes_list:
        refused = client.post(path, headers=headers, json={**body, **changes})
        assert refused.status_code == 409 and refused.json()["reason"] == "stale"
    assert client.post(path, headers=headers, json={**body, "kind": "incomplete-binding"}).status_code == 422
    assert client.post(f"/api/fleet/chunks/{chunk}/pause", headers=headers).status_code == 202
    refused = client.post(path, headers=headers, json=body)
    assert refused.status_code == 409 and refused.json()["reason"] == "not-running"
    assert client.post(f"/api/fleet/chunks/{chunk}/resume", headers=headers).status_code == 202
    assert client.post(path, headers=headers, json=body).status_code == 200
    assert client.post("/api/fleet/routes", headers=headers, json=claim_body).status_code == 201
    next_route = client.get(statuses, headers=headers, params={"chunk_id": chunk}).json()[0]
    assert next_route["route_id"] != route["route_id"]
    stale = client.post(path, headers=headers, json=body)
    assert stale.status_code == 409 and stale.json()["reason"] == "stale"
    assert client.post(path, headers=headers, json={**body, "route_id": next_route["route_id"]}).status_code == 200


def test_active_dormant_refuses_open_current_visit_decision_while_running() -> None:
    client = TestClient(create_app())
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    headers = {"Authorization": f"Bearer {owner['token']}"}
    client.post(
        "/api/fleet/runners",
        headers=headers,
        json={"workspace_id": "w", "capabilities": [{"harness_id": "claude_code", "default": True}]},
    )
    chunk = client.post(
        "/_seed/chunk",
        json={
            "entry": "b",
            "nodes": {"b": {"executor": "runner"}},
            "current_visit_open_decision": True,
        },
    ).json()["chunk_id"]
    claim = client.post(
        "/api/fleet/routes", headers=headers, json={"chunk_id": chunk, "workspace_id": "w", "environment_ids": ["e1"]}
    ).json()
    route = client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk}).json()[0]
    assert route["status"] == "running"
    path = f"/api/fleet/chunks/{chunk}/release-incomplete-binding"
    body = {
        "kind": "active-dormant",
        "epoch": 0,
        "route_id": route["route_id"],
        "workspace_id": "w",
        "environment_ids": ["e1"],
    }
    refused = client.post(path, headers=headers, json=body)
    assert refused.status_code == 409
    assert refused.json()["reason"] == "not-running"
    assert (
        client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk}).json()[0]["route_id"]
        == route["route_id"]
    )
    legacy = {
        **body,
        "kind": "incomplete-binding",
        "route_token": claim["route_token"],
        "local_environment_ids": [],
        "local_workspace_ids": [],
    }
    refused_legacy = client.post(path, headers=headers, json=legacy)
    assert refused_legacy.status_code == 409 and refused_legacy.json()["reason"] == "not-running"
    assert client.post(path, headers=headers, json={**legacy, "epoch": 1}).json()["reason"] == "stale"
    assert client.post(path, headers=headers, json={**legacy, "route_id": "old"}).json()["reason"] == "not-running"
    assert client.post(path, headers=headers, json={**legacy, "route_token": "wrong"}).status_code == 403


def test_legacy_recovery_preserves_needs_human_without_a_decision() -> None:
    app = create_app()
    client = TestClient(app)
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    headers = {"Authorization": f"Bearer {owner['token']}"}
    client.post(
        "/api/fleet/runners",
        headers=headers,
        json={"workspace_id": "w", "capabilities": [{"harness_id": "claude_code", "default": True}]},
    )
    chunk_id = client.post("/_seed/chunk", json={"entry": "b", "nodes": {"b": {"executor": "runner"}}}).json()[
        "chunk_id"
    ]
    token = client.post(
        "/api/fleet/routes",
        headers=headers,
        json={"chunk_id": chunk_id, "workspace_id": "w", "environment_ids": ["e1"]},
    ).json()["route_token"]
    chunk = app.state.service.state.get_chunk(chunk_id)
    assert chunk is not None
    chunk.status = ChunkStatus.NEEDS_HUMAN
    app.state.service.state.put_chunk(chunk)
    body = {
        "epoch": 0,
        "route_id": chunk.route_id,
        "route_token": token,
        "workspace_id": "w",
        "environment_ids": ["e1"],
        "local_environment_ids": [],
        "local_workspace_ids": [],
    }
    assert (
        client.post(f"/api/fleet/chunks/{chunk_id}/release-incomplete-binding", headers=headers, json=body).status_code
        == 200
    )
    assert app.state.service.state.get_chunk(chunk_id).status is ChunkStatus.NEEDS_HUMAN
