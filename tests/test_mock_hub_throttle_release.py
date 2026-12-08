"""Throttled releases authorize and fence the observed route."""

from fastapi.testclient import TestClient

from blizzard_mock.mock_hub.app import create_app


def test_throttled_release_fences_holder_token_epoch_and_route() -> None:
    app = create_app()
    client = TestClient(app)
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    other = client.post("/api/runners", json={"name": "other"}).json()
    headers = {"Authorization": f"Bearer {owner['token']}"}
    foreign = {"Authorization": f"Bearer {other['token']}"}
    assert (
        client.post(
            "/api/fleet/runners",
            headers=headers,
            json={"workspace_id": "w", "capabilities": [{"harness_id": "claude_code", "default": True}]},
        ).status_code
        == 201
    )
    chunk = client.post("/_seed/chunk", json={"entry": "b", "nodes": {"b": {"executor": "runner"}}}).json()["chunk_id"]
    claim_body = {"chunk_id": chunk, "workspace_id": "w", "environment_ids": ["e1"]}
    first = client.post("/api/fleet/routes", headers=headers, json=claim_body).json()
    statuses = "/api/fleet/chunk-statuses"
    route = client.get(statuses, headers=headers, params={"chunk_id": chunk}).json()[0]
    body = {"epoch": 0, "route_id": route["route_id"], "route_token": first["route_token"]}
    path = f"/api/fleet/chunks/{chunk}/release-throttled"
    assert client.post(path, headers=foreign, json=body).status_code == 403
    assert client.post(path, headers=headers, json={**body, "route_token": "wrong"}).status_code == 403
    for changes in ({"epoch": 1}, {"route_id": "old"}):
        refused = client.post(path, headers=headers, json={**body, **changes})
        assert refused.status_code == 409 and refused.json()["reason"] == "stale"
    assert (
        client.post(path, headers=headers, json={k: v for k, v in body.items() if k != "route_token"}).status_code
        == 422
    )
    assert client.post(f"/api/fleet/chunks/{chunk}/pause", headers=headers).status_code == 202
    paused = client.post(path, headers=headers, json=body)
    assert paused.status_code == 409 and paused.json()["reason"] == "not-running"
    assert client.post(f"/api/fleet/chunks/{chunk}/resume", headers=headers).status_code == 202
    assert client.post(path, headers=headers, json=body).status_code == 200
    state = app.state.service.state.get_chunk(chunk)
    assert state is not None and state.releases[-1].reason == "throttled"
    second = client.post("/api/fleet/routes", headers=headers, json=claim_body).json()
    next_route = client.get(statuses, headers=headers, params={"chunk_id": chunk}).json()[0]
    stale = client.post(path, headers=headers, json={**body, "route_token": second["route_token"]})
    assert stale.status_code == 409 and stale.json()["reason"] == "stale"
    assert (
        client.post(
            path,
            headers=headers,
            json={**body, "route_id": next_route["route_id"], "route_token": second["route_token"]},
        ).status_code
        == 200
    )
