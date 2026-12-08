"""Demand is advertised, skipped before policy, and rechecked at claim."""

import pytest
from fastapi.testclient import TestClient

from blizzard_mock.mock_hub.app import create_app
from blizzard_mock.mock_hub.domain.models import MAX_ENVIRONMENTS_WANTED, ChunkState
from blizzard_mock.mock_runner.domain.service import MockRunnerService


@pytest.mark.parametrize(
    ("demand", "expected"),
    [(1, 201), (MAX_ENVIRONMENTS_WANTED, 201), (0, 422), (MAX_ENVIRONMENTS_WANTED + 1, 422), (True, 422), (1.0, 422)],
)
def test_seed_demand_bounds(demand: object, expected: int) -> None:
    client = TestClient(create_app())
    response = client.post(
        "/_seed/chunk",
        json={"entry": "b", "nodes": {"b": {"executor": "runner"}}, "environments_wanted": demand},
    )
    assert response.status_code == expected


def test_state_demand_enforces_the_same_bounds() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ChunkState(chunk_id="ch", graph_id="g", entry="b", nodes={}, environments_wanted=MAX_ENVIRONMENTS_WANTED + 1)


def test_demand_peek_and_refusals() -> None:
    client = TestClient(create_app())
    runner = client.post("/api/runners", json={"name": "r"}).json()
    headers = {"Authorization": f"Bearer {runner['token']}"}
    capabilities = [{"harness_id": "claude_code", "default": True}]
    assert (
        client.post(
            "/api/fleet/runners", headers=headers, json={"workspace_id": "w", "capabilities": capabilities}
        ).status_code
        == 201
    )

    def seed(demand: int) -> str:
        return client.post(
            "/_seed/chunk", json={"entry": "b", "nodes": {"b": {"executor": "runner"}}, "environments_wanted": demand}
        ).json()["chunk_id"]

    big, small = seed(2), seed(1)
    entries = client.get("/api/fleet/queue/peek", headers=headers).json()["entries"]
    assert [e["environments_wanted"] for e in entries] == [2, 1]
    for policy in ("hold", "pass-over"):
        result = client.post(
            "/api/fleet/queue/peek", headers=headers, json={"capabilities": capabilities, "policy": policy}
        )
        assert [e["chunk_id"] for e in result.json()["entries"]] == [small]
    for ids in (["a", "b"], [], ["a", "a"], [""]):
        response = client.post(
            "/api/fleet/routes", headers=headers, json={"chunk_id": big, "workspace_id": "w", "environment_ids": ids}
        )
        assert response.status_code == 409
        assert response.json()["reason"] == "environment"
    assert client.get(f"/api/fleet/chunks/{big}", headers=headers).json()["environments_wanted"] == 2


@pytest.mark.parametrize("strict", [True, False])
def test_runner_skips_oversized_even_when_strict(strict: bool) -> None:
    entries = [{"chunk_id": "big", "environments_wanted": 2}, {"chunk_id": "small"}]
    selected = MockRunnerService._select_next(entries, strict=strict, capacity=1)  # pyright: ignore[reportPrivateUsage]
    assert selected is not None and selected["chunk_id"] == "small"


def test_reported_limit_and_authoritative_route_occupancy() -> None:
    client = TestClient(create_app())
    host = client.post("/api/hosts", json={"name": "h"}).json()
    host_headers = {"Authorization": f"Bearer {host['token']}"}
    runner = client.post("/api/fleet/host/runners", headers=host_headers, json={"name": "r"}).json()
    headers = {"Authorization": f"Bearer {runner['token']}"}
    client.post(
        "/api/fleet/host",
        headers=host_headers,
        json={"name": "h", "workspaces": [{"workspace_id": "w", "claim_limit": 2}]},
    )
    capabilities = [{"harness_id": "claude_code", "default": True}]
    client.post(
        "/api/fleet/runners",
        headers=headers,
        json={
            "workspace_id": "w",
            "bindings": [{"project": "default", "workspace_id": "w"}],
            "capabilities": capabilities,
        },
    )
    chunk = client.post(
        "/_seed/chunk", json={"entry": "b", "nodes": {"b": {"executor": "runner"}}, "environments_wanted": 2}
    ).json()["chunk_id"]
    unclaimed = client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk})
    assert unclaimed.status_code == 200
    assert unclaimed.json()[0]["route_environment_ids"] is None
    assert unclaimed.json()[0]["route_workspace_id"] is None
    assert unclaimed.json()[0]["environments_wanted"] == 2
    for ids in ([], ["a"], ["a", "a"], ["a", ""]):
        refused = client.post(
            "/api/fleet/routes", headers=headers, json={"chunk_id": chunk, "workspace_id": "w", "environment_ids": ids}
        )
        assert refused.status_code == 409 and refused.json()["reason"] == "environment"
    claimed = client.post(
        "/api/fleet/routes",
        headers=headers,
        json={"chunk_id": chunk, "workspace_id": "w", "environment_ids": ["a", "b"]},
    )
    assert claimed.status_code == 201
    statuses = client.get("/api/fleet/chunk-statuses", headers=headers, params={"chunk_id": chunk})
    assert statuses.status_code == 200
    assert '"route_environment_ids":["a","b"]' in statuses.text
    assert '"route_workspace_id":"w"' in statuses.text
