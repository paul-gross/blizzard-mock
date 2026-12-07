"""The recovery release is fenced by the observed route and token."""

import pytest
from fastapi.testclient import TestClient

from blizzard_mock.mock_hub.app import create_app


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
