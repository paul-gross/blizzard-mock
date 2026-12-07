"""Recovery rekey is fenced to the observed route, including across replacement."""

from fastapi.testclient import TestClient

from blizzard_mock.mock_hub.app import create_app


def test_recovery_rekey_fences_replacement_and_preserves_its_token() -> None:
    client = TestClient(create_app())
    runner = client.post("/api/runners", json={"name": "r"}).json()
    headers = {"Authorization": f"Bearer {runner['token']}"}
    foreign = client.post("/api/runners", json={"name": "other"}).json()
    foreign_headers = {"Authorization": f"Bearer {foreign['token']}"}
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
    status_path = "/api/fleet/chunk-statuses"
    first_id = client.get(status_path, headers=headers, params={"chunk_id": chunk}).json()[0]["route_id"]
    path = f"/api/fleet/chunks/{chunk}/route-token/recovery"
    assert client.post(path, headers=headers).status_code == 422
    denied = client.post(path, headers=foreign_headers, params={"route_id": first_id})
    assert denied.status_code == 403
    assert denied.json()["type"] == "urn:blizzard:problem:route-not-held"
    rekey = client.post(path, headers=headers, params={"route_id": first_id})
    assert rekey.status_code == 200
    token = rekey.json()["route_token"]
    assert token != first["route_token"]
    release_path = f"/api/fleet/chunks/{chunk}/release-incomplete-binding"
    body = {
        "epoch": 0,
        "route_token": token,
        "route_id": first_id,
        "workspace_id": "w",
        "environment_ids": ["e1"],
        "local_environment_ids": [],
        "local_workspace_ids": [],
    }
    assert client.post(release_path, headers=headers, json=body).status_code == 200
    assert client.post(path, headers=headers, params={"route_id": first_id}).status_code == 404
    second = client.post("/api/fleet/routes", headers=headers, json=claim_body).json()
    second_id = client.get(status_path, headers=headers, params={"chunk_id": chunk}).json()[0]["route_id"]
    assert second_id != first_id
    stale = client.post(path, headers=headers, params={"route_id": first_id})
    assert stale.status_code == 403
    assert stale.json()["detail"] == f"chunk {chunk} is held by another runner"
    # The failed rekey did not rotate the replacement's token.
    assert (
        client.post(
            release_path, headers=headers, json={**body, "route_id": second_id, "route_token": second["route_token"]}
        ).status_code
        == 200
    )
