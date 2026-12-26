"""Unit + component coverage for the mock hub (``blizzard-mock:unit-test``).

Drives the hub-mirror surface over a ``TestClient`` (in-process, no network): the happy
path — seed → peek → claim → fence → complete → a hub node derives ``done`` — plus **each
of the ten levers**, asserting the named edge state a runner-under-test would then have
to survive, and the full ``/events`` fact vocabulary. No ``blizzard``
import: the mock stands alone.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypedDict, cast

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from blizzard_mock.clock import FixedClock
from blizzard_mock.mock_hub.app import create_app
from blizzard_mock.mock_hub.domain.models import (
    DEFAULT_PROJECT_NAME,
    DEFAULT_PROJECT_SLUG,
    FIRST_PROJECT_ID,
    ChunkState,
    ChunkStatus,
    ClaimConflict,
    ClaimDeniedNotReady,
    ClaimDeniedTerminal,
    EscalationState,
    Executor,
    NoCurrentNode,
    NodeSpec,
    QuestionState,
    RekeyDeniedTerminal,
    ships_from_lease_holder,
)
from blizzard_mock.mock_hub.domain.service import (
    TRANSCRIPT_RECORD_MAX_BYTES,
    MockHubService,
)
from blizzard_mock.mock_hub.domain.state import (
    FIRST_TENANT_ID,
    FIRST_TENANT_NAME,
    ClaimDeniedPaused,
    ClaimDeniedUnregistered,
    DeclaredSubscription,
    RunnerCapability,
    RunnerRow,
    refuse_braked_runner,
)
from tests.fleet_client import FleetClient, register_runner, runner_token

_SPEC = {
    "entry": "build",
    "nodes": {
        "build": {
            "executor": "runner",
            "prompt": "b",
            "judgement_prompt": "j",
            "choices": [{"name": "pass", "description": "p", "to": "review"}],
        },
        "review": {
            "executor": "runner",
            "prompt": "r",
            "judgement_prompt": "j",
            "choices": [{"name": "pass", "description": "p", "to": "deliver"}],
        },
        "deliver": {"executor": "hub"},
    },
    "work_refs": [{"source": "o-r", "ref": "1"}],
}


#: The project fields a chunk-owned view carries for a chunk seeded naming no project.
_DEFAULT_PROJECT_FIELDS = {
    "project_id": FIRST_PROJECT_ID,
    "project_slug": DEFAULT_PROJECT_SLUG,
    "project_name": DEFAULT_PROJECT_NAME,
}


class _SeedResponse(TypedDict):
    chunk_id: str


class _RunnerAdded(TypedDict):
    runner_id: str
    runner_name: str
    token: str


class _QueueEntry(TypedDict):
    chunk_id: str
    position: int
    blocked: object
    blocked_elsewhere: bool


class _Queue(TypedDict):
    entries: list[_QueueEntry]


class _Node(TypedDict):
    node_name: str


class _Envelope(TypedDict):
    node: _Node


class _ClaimResponse(TypedDict):
    envelope: _Envelope


class _RouteTokenResponse(TypedDict):
    chunk_id: str
    route_token: str


class _EpochResponse(TypedDict):
    epoch: int


class _FailureResponse(TypedDict):
    outcome: str
    detail: str


class _FactAck(TypedDict):
    applied: list[int]
    rejected: list[int]
    already_applied: list[int]
    high_water: int


class _RoutedChunk(TypedDict):
    route: dict[str, object]


class _ChunkQuestions(TypedDict):
    questions: list[dict[str, object]]


class _ChunkEscalation(TypedDict):
    escalation: dict[str, object]


class _TranscriptAck(TypedDict):
    applied: list[int]
    already_applied: list[int]
    capped: list[int]
    high_water: int


class _LeaseTranscript(TypedDict):
    chunk_id: str
    node_id: str
    epoch: int
    turns: list[dict[str, object]]
    truncated: bool


class _FlexibleEnvelope(TypedDict):
    node: dict[str, object]
    graph_artifacts: list[dict[str, object]]


class _FlexibleClaim(TypedDict):
    envelope: _FlexibleEnvelope


class _FlexibleCompletion(TypedDict):
    next_envelope: _FlexibleEnvelope


class _CompletionResponse(TypedDict):
    outcome: str
    next_envelope: _Envelope


class _ChunkStatusResponse(TypedDict):
    chunk_id: str
    route_runner_id: str | None
    cost: dict[str, int | float | bool | None]


class _Declining(TypedDict):
    lever: str
    lever_kind: str
    subscription: str | None
    until: str | None


class _RunnerView(TypedDict):
    gates: list[str]
    declining: list[_Declining]
    capabilities: list[dict[str, object]]
    subscriptions: list[dict[str, object]]


class _Subscription(TypedDict):
    slug: str
    name: str
    sampled_at: str | None
    windows: list[dict[str, object]]
    condition: str | None


class _UsageView(TypedDict):
    subscriptions: list[_Subscription]


class _ProposalPage(TypedDict):
    proposals: list[dict[str, object]]
    next_cursor: str | None


class _CapturedRequest(TypedDict):
    method: str
    path: str
    headers: dict[str, str]
    body: object


class _CapturedResponse(TypedDict):
    requests: list[_CapturedRequest]


@pytest.fixture
def client() -> TestClient:
    return FleetClient(create_app(clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC))))


def _service(client: TestClient) -> MockHubService:
    assert isinstance(client.app, FastAPI)
    service: MockHubService = client.app.state.service
    return service


def _seed(client: TestClient) -> str:
    resp = client.post("/_seed/chunk", json=_SPEC)
    assert resp.status_code == 201, resp.text
    body: _SeedResponse = resp.json()
    return body["chunk_id"]


def _claim(client: TestClient, body: dict[str, object]) -> httpx.Response:
    """Claim as a live runner does: registered first, since the hub refuses an unregistered
    claimant. Registers through the service rather than the wire, so a capability snapshot a
    test registered stays put and no extra request lands in ``/_captured``."""
    assert isinstance(client, FleetClient)
    runner_id = body["runner_id"]
    assert isinstance(runner_id, str)
    register_runner(client.service, runner_id)
    return client.post("/api/fleet/routes", json={"environment_ids": ["e1"], **body})


def _claim_and_fence(client: TestClient, chunk_id: str, *, epoch: int = 1) -> None:
    """Claim then report the lease.minted fence, mirroring a real runner's FILL+PULL."""
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": epoch, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": epoch}}],
        },
    )
    assert ack.status_code == 200
    body: _FactAck = ack.json()
    assert epoch in body["applied"]


def test_rekey_refuses_foreign_runner_without_rotating(client: TestClient) -> None:
    chunk_id = _seed(client)
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201
    client.post("/_seed/runners", json={"name": "r2", "runner_id": "r2", "token": runner_token("r2")})
    foreign = runner_token("r2")
    path = f"/api/fleet/chunks/{chunk_id}/route-token"
    headers = {"Authorization": f"Bearer {foreign}"}
    denial = client.post(path, headers=headers)
    assert denial.status_code == 403
    assert denial.headers["content-type"] == "application/problem+json"
    assert denial.json()["type"] == "urn:blizzard:problem:route-not-held"
    assert denial.json()["instance"] == path
    client.post("/_levers/legacy_rekey_refusals", json={"remaining": 1})
    legacy = client.post(path, headers=headers)
    assert legacy.status_code == 403
    assert legacy.json() == {"detail": denial.json()["detail"]}
    assert client.post(path, headers=headers).headers["content-type"] == "application/problem+json"
    owner = runner_token("r1")
    rekey = client.post(path, headers={"Authorization": f"Bearer {owner}"})
    assert rekey.status_code == 200
    assert rekey.json()["route_token"].endswith("-rekey1")


# --- happy path -------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "flag", "expected"),
    [
        ("x" * 1999 + " ", True, "x" * 1999 + " "),
        ("x" * 1999 + " ", None, "x" * 1999),
        ("  raw reason  ", True, "raw reason"),
    ],
)
def test_completion_reason_on_fresh_apply_and_replay(
    client: TestClient, reason: str, flag: bool | None, expected: str
) -> None:
    chunk_id = _seed(client)
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201
    path = f"/api/fleet/chunks/{chunk_id}/completions"
    payload: dict[str, object] = {"choice": "pass", "epoch": 1, "from_node_id": "build", "reason": reason}
    if flag is not None:
        payload["reason_truncated"] = flag
    assert client.post(path, json=payload).json()["outcome"] == "next"
    payload["reason"] = "different on replay"
    assert client.post(path, json=payload).json()["outcome"] == "next"
    history = client.get(f"/api/fleet/chunks/{chunk_id}").json()["history"]
    assert len(history) == 1
    assert history[0]["reason"] == expected


def test_happy_path_ingest_to_done(client: TestClient) -> None:
    chunk_id = _seed(client)
    queue: _Queue = client.get("/api/fleet/queue/peek").json()
    assert [e["chunk_id"] for e in queue["entries"]] == [chunk_id]

    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1", "environment_ids": ["e1"]})
    assert claim.status_code == 201
    claimed: _ClaimResponse = claim.json()
    assert claimed["envelope"]["node"]["node_name"] == "build"
    # claimed chunks leave the ready queue.
    claimed_queue: _Queue = client.get("/api/fleet/queue/peek").json()
    assert claimed_queue["entries"] == []

    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": 1}}],
        },
    )
    step1 = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )
    first: _CompletionResponse = step1.json()
    assert first["outcome"] == "next"
    assert first["next_envelope"]["node"]["node_name"] == "review"

    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 2, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": 2}}],
        },
    )
    step2 = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 2, "runner_id": "r1", "from_node_id": "review"},
    )
    second: dict[str, object] = step2.json()
    assert second["outcome"] == "hub_node_taken"  # the deliver hub node took over
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["status"] == "done"


def test_second_claim_conflicts(client: TestClient) -> None:
    chunk_id = _seed(client)
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201
    conflict = _claim(client, {"chunk_id": chunk_id, "runner_id": "r2"})
    assert conflict.status_code == 409
    body: dict[str, object] = conflict.json()
    assert body["type"] == "urn:blizzard:problem:claim-conflict"
    assert "held_by_runner_id" not in body


def test_chunk_statuses_batches_reads_deduping_and_omitting_unknown_ids(client: TestClient) -> None:
    """The slim batch projection — de-dupes preserving order, silently
    omits an unknown id, never a 404."""
    claimed_id = _seed(client)
    assert _claim(client, {"chunk_id": claimed_id, "runner_id": "r1"}).status_code == 201
    unclaimed_id = _seed(client)

    resp = client.get(
        "/api/fleet/chunk-statuses",
        params=[
            ("chunk_id", claimed_id),
            ("chunk_id", "no-such-chunk"),
            ("chunk_id", unclaimed_id),
            ("chunk_id", claimed_id),
        ],
    )
    assert resp.status_code == 200
    statuses: list[_ChunkStatusResponse] = resp.json()
    assert [s["chunk_id"] for s in statuses] == [claimed_id, unclaimed_id]  # deduped, unknown omitted, order preserved
    assert statuses[0]["route_runner_id"] == "r1"
    assert statuses[1]["route_runner_id"] is None


def test_chunk_statuses_serve_the_zero_cost_total_when_none_was_seeded(client: TestClient) -> None:
    chunk_id = _seed(client)
    statuses: list[_ChunkStatusResponse] = client.get("/api/fleet/chunk-statuses", params={"chunk_id": chunk_id}).json()
    (status,) = statuses
    assert status["cost"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_create_tokens": 0,
        "cost_usd": 0.0,
        "cost_partial": False,
        "estimated_cost_usd": None,
        "billed_partial": False,
    }


def test_chunk_statuses_serve_the_seeded_cost_total(client: TestClient) -> None:
    cost = {"cost_usd": 0.0, "estimated_cost_usd": 7.5, "billed_partial": True, "output_tokens": 900}
    resp = client.post("/_seed/chunk", json={**_SPEC, "cost": cost})
    assert resp.status_code == 201
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]
    statuses: list[_ChunkStatusResponse] = client.get("/api/fleet/chunk-statuses", params={"chunk_id": chunk_id}).json()
    (status,) = statuses
    assert status["cost"]["estimated_cost_usd"] == 7.5
    assert status["cost"]["cost_usd"] == 0.0
    assert status["cost"]["billed_partial"] is True
    assert status["cost"]["output_tokens"] == 900
    assert status["cost"]["cost_partial"] is False


def test_chunk_statuses_conflicting_fact_reports_a_foreign_holder(client: TestClient) -> None:
    """The runner tick now reads routes only through this endpoint, so the
    ``conflicting_fact`` lever must drive its detach/abandon path here too, exactly as it
    already does through ``GET /chunks/{id}``."""
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    # armed single-shot (remaining=1): the conflicting fact surfaces once, then self-expires.
    client.post(
        "/_levers/conflicting_fact",
        json={"chunk_id": chunk_id, "remaining": 1, "payload": {"runner_id": "ghost-runner"}},
    )
    first: list[_ChunkStatusResponse] = client.get("/api/fleet/chunk-statuses", params=[("chunk_id", chunk_id)]).json()
    assert first[0]["route_runner_id"] == "ghost-runner"
    second: list[_ChunkStatusResponse] = client.get("/api/fleet/chunk-statuses", params=[("chunk_id", chunk_id)]).json()
    assert second[0]["route_runner_id"] == "r1"


def test_rekey_route_token_returns_a_different_deterministic_token_than_the_claim(client: TestClient) -> None:
    chunk_id = _seed(client)
    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    claimed: _RouteTokenResponse = claim.json()
    claimed_token = claimed["route_token"]

    rekey = client.post(f"/api/fleet/chunks/{chunk_id}/route-token")
    assert rekey.status_code == 200
    body: _RouteTokenResponse = rekey.json()
    assert body["chunk_id"] == chunk_id
    assert body["route_token"] != claimed_token
    assert body["route_token"].startswith("mock-route-token-")

    # Deterministic, and a second rekey differs from the first.
    rekey_again: _RouteTokenResponse = client.post(f"/api/fleet/chunks/{chunk_id}/route-token").json()
    assert rekey_again["route_token"] != body["route_token"]


def _release(client: TestClient, chunk_id: str, *, epoch: int = 1, runner_id: str = "r1") -> httpx.Response:
    return client.post(
        f"/api/fleet/chunks/{chunk_id}/release",
        json={"epoch": epoch, "reason": "throttled", "route_token": "t", "runner_id": runner_id},
    )


def test_a_release_frees_the_claim_at_the_current_node_and_records_the_write(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    advanced = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )
    assert advanced.status_code == 200
    advance_body: _CompletionResponse = advanced.json()
    assert advance_body["next_envelope"]["node"]["node_name"] == "review"
    before: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    node_before = before["current_node_id"]
    assert node_before == "review"

    released = _release(client, chunk_id)

    assert released.status_code == 200, released.text
    release_body: dict[str, object] = released.json()
    assert release_body == {"chunk_id": chunk_id, "released_id": 1}
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert (detail["status"], detail["route"], detail["current_node_id"]) == ("ready", None, node_before)
    reclaimed = _claim(client, {"chunk_id": chunk_id, "runner_id": "r2"})
    assert reclaimed.status_code == 201
    reclaimed_body: _ClaimResponse = reclaimed.json()
    assert reclaimed_body["envelope"]["node"]["node_name"] == "review"
    after: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert after["current_node_id"] == node_before
    service = _service(client)
    chunk = service.state.get_chunk(chunk_id)
    assert chunk is not None
    assert [(r.runner_id, r.epoch, r.reason) for r in chunk.releases] == [("r1", 1, "throttled")]


@pytest.mark.parametrize("epoch", [1, 3])
def test_a_release_at_a_different_epoch_answers_409_stale(client: TestClient, epoch: int) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id, epoch=2)
    service = _service(client)
    chunk = service.state.get_chunk(chunk_id)
    assert chunk is not None
    before = chunk.model_dump()
    path = f"/api/fleet/chunks/{chunk_id}/release"

    refused = _release(client, chunk_id, epoch=epoch)

    assert refused.status_code == 409
    assert refused.headers["content-type"] == "application/problem+json"
    assert refused.json() == {
        "type": "urn:blizzard:problem:release-refusal",
        "title": "Release refused",
        "detail": f"chunk {chunk_id}: release refused: stale",
        "instance": path,
        "status": 409,
        "reason": "stale",
    }
    assert chunk.model_dump() == before
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = _release(client, chunk_id, epoch=epoch)
    assert legacy.status_code == 409
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"chunk_id": chunk_id, "reason": "stale", "detail": refused.json()["detail"]}
    assert chunk.model_dump() == before
    assert _release(client, chunk_id, epoch=2).status_code == 200


@pytest.mark.parametrize("status", [ChunkStatus.DONE, ChunkStatus.STOPPED])
@pytest.mark.parametrize("epoch", [1, 99])
def test_a_terminal_route_is_not_held_for_release(client: TestClient, status: ChunkStatus, epoch: int) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    service = _service(client)
    chunk = service.state.get_chunk(chunk_id)
    assert chunk is not None
    chunk.status = status
    assert chunk.claimed and chunk.route_runner_id == "r1"
    before = chunk.model_dump()
    path = f"/api/fleet/chunks/{chunk_id}/release"
    detail = f"chunk {chunk_id}: release refused: not-holder"

    refused = _release(client, chunk_id, epoch=epoch)
    assert refused.status_code == 403
    assert refused.headers["content-type"] == "application/problem+json"
    assert refused.json() == {
        "type": "urn:blizzard:problem:route-not-held",
        "title": "Route not held",
        "detail": detail,
        "instance": path,
        "status": 403,
    }
    assert chunk.model_dump() == before
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = _release(client, chunk_id, epoch=epoch)
    assert legacy.status_code == 403
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"detail": detail}
    assert chunk.model_dump() == before


def test_a_release_of_a_paused_chunk_answers_not_running(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    service = _service(client)
    chunk = service.state.get_chunk(chunk_id)
    assert chunk is not None
    chunk.status = ChunkStatus.PAUSED
    before = chunk.model_dump()
    path = f"/api/fleet/chunks/{chunk_id}/release"

    refused = _release(client, chunk_id)
    assert refused.status_code == 409
    assert refused.headers["content-type"] == "application/problem+json"
    assert refused.json() == {
        "type": "urn:blizzard:problem:release-refusal",
        "title": "Release refused",
        "detail": f"chunk {chunk_id}: release refused: not-running",
        "instance": path,
        "status": 409,
        "reason": "not-running",
    }
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = _release(client, chunk_id)
    assert legacy.status_code == 409
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"chunk_id": chunk_id, "reason": "not-running", "detail": refused.json()["detail"]}
    assert chunk.model_dump() == before


def test_a_release_by_a_runner_not_holding_the_route_answers_403(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    service = _service(client)
    register_runner(service, "r2")

    assert _release(client, chunk_id, runner_id="r2").status_code == 403


def test_a_release_of_an_unknown_chunk_answers_404(client: TestClient) -> None:
    service = _service(client)
    register_runner(service, "r1")

    assert _release(client, "ch_nope").status_code == 404


def test_rekey_route_token_404s_on_an_unclaimed_chunk(client: TestClient) -> None:
    chunk_id = _seed(client)
    path = f"/api/fleet/chunks/{chunk_id}/route-token"
    response = client.post(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "urn:blizzard:problem:route-not-found",
        "title": "Route not found",
        "detail": f"chunk {chunk_id} has no live route",
        "instance": path,
        "status": 404,
    }


def test_registry_register_and_pause_readback(client: TestClient) -> None:
    reg = client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    assert reg.status_code == 201
    registration: dict[str, object] = reg.json()
    assert registration["first_registration"] is True
    again: dict[str, object] = client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"}).json()
    assert again["first_registration"] is False
    readback: dict[str, object] = client.get("/api/fleet/runners/r1").json()
    assert readback["hub_paused"] is False
    assert readback["locally_paused"] is False


def test_registration_accepts_optional_federation_identity(client: TestClient) -> None:
    """``url``/``redirect_uris`` — a wire-shape extension the mock hub round
    -trips, mirroring the real hub's own optional registration fields."""
    reg = client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-fed",
            "workspace_id": "ws",
            "url": "https://r-fed.example",
            "redirect_uris": ["https://r-fed.example/api/auth/callback"],
        },
    )
    assert reg.status_code == 201, reg.text


def _registered_capabilities(client: TestClient, runner_id: str) -> tuple[RunnerCapability, ...]:
    """A registered runner's stored capability snapshot, read from the composition root's
    own service directly — the domain-core dataclass shape, not the wire view."""
    service = _service(client)
    row = service.state.get_runner(runner_id)
    assert row is not None
    return row.capabilities


def test_registration_accepts_and_stores_capabilities(client: TestClient) -> None:
    """The runner's capability snapshot round-trips into the stored
    registry row, mirroring the real hub's own registration write."""
    reg = client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-cap",
            "workspace_id": "ws",
            "capabilities": [
                {"harness_id": "claude_code", "version": "1.2.3", "tiers": ["blizzard:frontier"], "default": True}
            ],
        },
    )
    assert reg.status_code == 201, reg.text

    capabilities = _registered_capabilities(client, "r-cap")
    assert len(capabilities) == 1
    capability = capabilities[0]
    assert capability.harness_id == "claude_code"
    assert capability.version == "1.2.3"
    assert capability.tiers == ("blizzard:frontier",)
    assert capability.default is True


def test_registration_stores_gates_and_the_runner_view_echoes_them(client: TestClient) -> None:
    """The node names a runner gates round-trip through registration into its view,
    replaced whole on re-registration, and empty when omitted."""
    body = {"runner_id": "r-gates", "workspace_id": "ws", "gates": ["build", "review"]}
    assert client.post("/api/fleet/runners", json=body).status_code == 201
    first: _RunnerView = client.get("/api/fleet/runners/r-gates").json()
    assert first["gates"] == ["build", "review"]

    assert client.post("/api/fleet/runners", json={"runner_id": "r-gates", "workspace_id": "ws"}).status_code == 201
    second: _RunnerView = client.get("/api/fleet/runners/r-gates").json()
    assert second["gates"] == []


def test_registration_stores_declining_and_the_runner_view_serves_it_superseded_whole(client: TestClient) -> None:
    """The throttles a runner reports saying no round-trip into its view with their instants, each registration
    replacing the last whole, and an absent or empty report reading as none."""
    floor = {"lever": "floor", "detail": "exhausted", "subscription": "anthropic", "until": "2026-10-22T14:00:00Z"}
    pace = {"lever": "pace", "detail": "7d 86% spent"}
    body = {"runner_id": "r-declining", "workspace_id": "ws"}
    assert client.post("/api/fleet/runners", json={**body, "declining": [floor, pace]}).status_code == 201

    first: _RunnerView = client.get("/api/fleet/runners/r-declining").json()
    view = first["declining"]
    assert [(d["lever_kind"], d["subscription"], d["until"]) for d in view] == [
        ("floor", "anthropic", "2026-10-22T14:00:00+00:00"),
        ("pace", None, None),
    ]

    assert client.post("/api/fleet/runners", json={**body, "declining": [pace]}).status_code == 201
    second: _RunnerView = client.get("/api/fleet/runners/r-declining").json()
    assert all("lever" not in d for d in view + second["declining"])
    assert [d["lever_kind"] for d in second["declining"]] == ["pace"]

    assert client.post("/api/fleet/runners", json=body).status_code == 201
    third: _RunnerView = client.get("/api/fleet/runners/r-declining").json()
    assert third["declining"] == []


def test_runner_view_carries_the_registered_capability_snapshot(client: TestClient) -> None:
    """``RunnerView`` mirrors the real hub's ``capabilities`` field, so the
    board can read it back the same way it reads liveness or the pause brakes."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-cap-view",
            "workspace_id": "ws",
            "capabilities": [
                {"harness_id": "claude_code", "version": "1.2.3", "tiers": ["blizzard:frontier"], "default": True}
            ],
        },
    )

    resp = client.get("/api/fleet/runners/r-cap-view")
    assert resp.status_code == 200, resp.text
    view: _RunnerView = resp.json()
    assert view["capabilities"] == [
        {
            "harness_id": "claude_code",
            "version": "1.2.3",
            "tiers": ["blizzard:frontier"],
            "supported_models": [],
            "default": True,
            "available": True,
        }
    ]


def test_runner_view_has_no_capabilities_when_none_were_registered(client: TestClient) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r-no-cap-view", "workspace_id": "ws"})
    resp = client.get("/api/fleet/runners/r-no-cap-view")
    assert resp.status_code == 200, resp.text
    view: _RunnerView = resp.json()
    assert view["capabilities"] == []


def test_registration_without_capabilities_leaves_it_empty(client: TestClient) -> None:
    """A registration request with no ``capabilities`` field parses unchanged — the empty-default convention
    every earlier optional registration field already uses."""
    assert client.post("/api/fleet/runners", json={"runner_id": "r-no-cap", "workspace_id": "ws"}).status_code == 201
    assert _registered_capabilities(client, "r-no-cap") == ()


def test_reregistration_replaces_the_capability_snapshot_whole(client: TestClient) -> None:
    """Unconditional overwrite, like ``redirect_uris``: a re-registration
    dropping a binding leaves no trace of it."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-cap-2",
            "workspace_id": "ws",
            "capabilities": [{"harness_id": "claude_code", "tiers": ["blizzard:basic"], "default": True}],
        },
    )
    assert len(_registered_capabilities(client, "r-cap-2")) == 1

    client.post("/api/fleet/runners", json={"runner_id": "r-cap-2", "workspace_id": "ws"})
    assert _registered_capabilities(client, "r-cap-2") == ()


# --- declared subscription roster ---------------------------------------------


def _declared_subscriptions(client: TestClient, runner_id: str) -> tuple[DeclaredSubscription, ...] | None:
    """A registered runner's stored declared roster, read from the composition root's own
    service directly — mirrors ``_registered_capabilities``."""
    service = _service(client)
    row = service.state.get_runner(runner_id)
    assert row is not None
    return row.declared_subscriptions


def test_registration_without_a_roster_stores_none(client: TestClient) -> None:
    """A registration carrying no ``subscriptions`` key stores ``None`` — the rosterless
    fallback, kept distinct from a declared-but-empty roster."""
    assert client.post("/api/fleet/runners", json={"runner_id": "r-no-roster", "workspace_id": "ws"}).status_code == 201
    assert _declared_subscriptions(client, "r-no-roster") is None


def test_registration_with_an_empty_roster_stores_empty_not_none(client: TestClient) -> None:
    """A declared-but-empty roster (``subscriptions: []``) is kept distinct from an absent
    one — both round-trip through the store rather than collapsing together."""
    reg = client.post(
        "/api/fleet/runners", json={"runner_id": "r-empty-roster", "workspace_id": "ws", "subscriptions": []}
    )
    assert reg.status_code == 201, reg.text
    assert _declared_subscriptions(client, "r-empty-roster") == ()


def test_registration_accepts_and_stores_a_subscription_roster(client: TestClient) -> None:
    """The runner's declared roster round-trips into the stored registry row, mirroring
    the real hub's own registration write."""
    reg = client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-roster",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}],
        },
    )
    assert reg.status_code == 201, reg.text
    roster = _declared_subscriptions(client, "r-roster")
    assert roster is not None
    assert len(roster) == 1
    assert roster[0].slug == "anthropic"
    assert roster[0].name == "Anthropic"
    assert roster[0].provider == "anthropic"


def test_reregistration_replaces_the_roster_whole_including_dropping_to_empty(client: TestClient) -> None:
    """Unconditional overwrite, like ``capabilities``: a re-registration dropping a
    slug leaves no trace of it, and one omitting the field entirely reverts to the
    rosterless ``None``."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-roster-2",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}],
        },
    )
    first_roster = _declared_subscriptions(client, "r-roster-2")
    assert first_roster is not None
    assert len(first_roster) == 1

    client.post("/api/fleet/runners", json={"runner_id": "r-roster-2", "workspace_id": "ws", "subscriptions": []})
    assert _declared_subscriptions(client, "r-roster-2") == ()

    client.post("/api/fleet/runners", json={"runner_id": "r-roster-2", "workspace_id": "ws"})
    assert _declared_subscriptions(client, "r-roster-2") is None


def test_runner_view_lists_a_never_sampled_declared_slug_as_a_member(client: TestClient) -> None:
    """A declared slug is a member whatever the age of its sample, including one that
    has never sampled or missed at all."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-never",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "probe", "name": "Probe", "provider": "none-such"}],
        },
    )
    view: _RunnerView = client.get("/api/fleet/runners/r-never").json()
    assert view["subscriptions"] == [
        {
            "slug": "probe",
            "name": "Probe",
            "sampled_at": None,
            "windows": [],
            "condition": None,
            "miss_reason": None,
            "missed_at": None,
            "fingerprint": None,
        }
    ]


def test_runner_view_drops_a_slug_no_longer_declared_while_its_sample_persists(client: TestClient) -> None:
    """A slug removed from the roster is no longer a member, even though its sampled
    report persists and resumes the moment it is redeclared."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-drop",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}],
        },
    )
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r-drop",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "anthropic",
                        "name": "Anthropic",
                        "sampled_at": "2026-08-01T12:00:00+00:00",
                        "windows": [],
                    },
                }
            ],
        },
    )
    before: _RunnerView = client.get("/api/fleet/runners/r-drop").json()
    assert len(before["subscriptions"]) == 1

    client.post("/api/fleet/runners", json={"runner_id": "r-drop", "workspace_id": "ws", "subscriptions": []})
    removed: _RunnerView = client.get("/api/fleet/runners/r-drop").json()
    assert removed["subscriptions"] == []

    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-drop",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}],
        },
    )
    after: _RunnerView = client.get("/api/fleet/runners/r-drop").json()
    redeclared = after["subscriptions"]
    assert len(redeclared) == 1
    assert redeclared[0]["sampled_at"] == "2026-08-01T12:00:00+00:00"


@pytest.mark.parametrize("roster", [False, True])
@pytest.mark.parametrize(
    ("fingerprint", "expected"),
    [("0f" * 32, "0f" * 32), (None, None), ("fp-abc123", None), ("0F" * 32, None), (123, None)],
)
def test_runner_view_reads_back_a_well_formed_fingerprint_else_null(
    client: TestClient, roster: bool, fingerprint: object, expected: str | None
) -> None:
    """A sampled fact's well-formed ``fingerprint`` reads back, with or without a
    declared roster; an omitted or malformed one is null."""
    payload: dict[str, object] = {
        "slug": "anthropic",
        "name": "Anthropic",
        "sampled_at": "2026-08-01T12:00:00+00:00",
        "windows": [],
    }
    if fingerprint is not None:
        payload["fingerprint"] = fingerprint
    registration: dict[str, object] = {"runner_id": "r-fp", "workspace_id": "ws"}
    if roster:
        registration["subscriptions"] = [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}]
    client.post("/api/fleet/runners", json=registration)
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r-fp",
            "facts": [{"seq": 1, "kind": "external_subscription_usage.sampled", "payload": payload}],
        },
    )
    view = client.get("/api/fleet/runners/r-fp").json()
    assert [row["fingerprint"] for row in view["subscriptions"]] == [expected]


def test_runner_view_a_reported_slug_never_declared_is_absent_with_a_roster(client: TestClient) -> None:
    """With a roster declared, a reported slug outside it is simply absent, unlike the
    rosterless union path."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-undeclared",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}],
        },
    )
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r-undeclared",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "sampled_at": "2026-08-01T12:00:00+00:00",
                        "windows": [],
                    },
                }
            ],
        },
    )
    body: _RunnerView = client.get("/api/fleet/runners/r-undeclared").json()
    view = body["subscriptions"]
    assert [s["slug"] for s in view] == ["anthropic"]


def test_runner_view_a_duplicate_declared_slug_collapses_first_wins(client: TestClient) -> None:
    """A duplicate declared slug collapses to one member, the first one wins."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-dup",
            "workspace_id": "ws",
            "subscriptions": [
                {"slug": "anthropic", "name": "First", "provider": "anthropic"},
                {"slug": "anthropic", "name": "Second", "provider": "anthropic"},
            ],
        },
    )
    body: _RunnerView = client.get("/api/fleet/runners/r-dup").json()
    view = body["subscriptions"]
    assert [s["name"] for s in view] == ["First"]


def test_runner_view_a_declared_lapsed_miss_has_no_age_gate(client: TestClient) -> None:
    """On the roster path, a lapsed miss outranks an absent sample with no staleness
    gate on either operand."""
    client.post(
        "/api/fleet/runners",
        json={
            "runner_id": "r-roster-lapsed",
            "workspace_id": "ws",
            "subscriptions": [{"slug": "anthropic", "name": "Anthropic", "provider": "anthropic"}],
        },
    )
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r-roster-lapsed",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "anthropic",
                        "name": "Anthropic",
                        "missed_at": "2026-08-01T12:00:00+00:00",
                        "reason": "credential_lapsed",
                    },
                }
            ],
        },
    )
    body: _RunnerView = client.get("/api/fleet/runners/r-roster-lapsed").json()
    view = body["subscriptions"]
    assert view == [
        {
            "slug": "anthropic",
            "name": "Anthropic",
            "sampled_at": None,
            "windows": [],
            "condition": "credential_lapsed",
            "miss_reason": "credential_lapsed",
            "missed_at": "2026-08-01T12:00:00+00:00",
            "fingerprint": None,
        }
    ]


# --- matched fleet peek -------------------------------


def _seed_harness_chunk(client: TestClient, harness_id: str) -> str:
    """A one-node chunk whose entry demands ``harness_id`` alone — ineligible for any
    capability snapshot that does not advertise it."""
    resp = client.post(
        "/_seed/chunk",
        json={
            "entry": "build",
            "nodes": {
                "build": {
                    "executor": "runner",
                    "prompt": "b",
                    "judgement_prompt": "j",
                    "session_harnesses": [harness_id],
                    "choices": [{"name": "pass", "description": "p", "to": "done"}],
                }
            },
        },
    )
    assert resp.status_code == 201, resp.text
    body: _SeedResponse = resp.json()
    return body["chunk_id"]


def _register(client: TestClient, runner_id: str = "r1") -> None:
    assert client.post("/api/fleet/runners", json={"runner_id": runner_id, "workspace_id": "ws"}).status_code == 201


_DEFAULT_CAPABILITY = [{"harness_id": "claude_code", "default": True}]


def test_matched_peek_pass_over_skips_an_ineligible_head_and_returns_the_first_workable_entry(
    client: TestClient,
) -> None:
    ineligible = _seed_harness_chunk(client, "special_harness")
    workable = _seed(client)
    _register(client)

    resp = client.post("/api/fleet/queue/peek", params={"runner_id": "r1"}, json={"capabilities": _DEFAULT_CAPABILITY})
    assert resp.status_code == 200, resp.text
    body: _Queue = resp.json()
    entries = body["entries"]
    assert [e["chunk_id"] for e in entries] == [workable]
    assert entries[0]["position"] == 1  # the skipped head keeps its own position
    assert entries[0]["blocked"] is None
    assert entries[0]["blocked_elsewhere"] is False

    # neither chunk moved — the order itself is never reshaped.
    unfiltered: _Queue = client.get("/api/fleet/queue/peek").json()
    assert [e["chunk_id"] for e in unfiltered["entries"]] == [ineligible, workable]


@pytest.mark.parametrize(
    ("model", "tiers", "expected"),
    [
        (["blizzard:frontier"], [], False),
        (["blizzard:frontier"], ["blizzard:frontier"], True),
        (["native-model"], [], True),
    ],
    ids=["missing-tier", "matching-tier", "native-singleton-fallback"],
)
def test_matched_peek_single_harness_model_policy(
    client: TestClient, model: list[str], tiers: list[str], expected: bool
) -> None:
    seed = client.post(
        "/_seed/chunk",
        json={
            "entry": "build",
            "default_harnesses": ["h1"],
            "default_model": model,
            "nodes": {"build": {"executor": "runner"}},
        },
    )
    assert seed.status_code == 201, seed.text
    _register(client)
    response = client.post(
        "/api/fleet/queue/peek",
        params={"runner_id": "r1"},
        json={"capabilities": [{"harness_id": "h1", "tiers": tiers}]},
    )
    assert response.status_code == 200, response.text
    assert bool(response.json()["entries"]) is expected


def test_matched_peek_hold_yields_nothing_when_the_head_is_unusable(client: TestClient) -> None:
    _seed_harness_chunk(client, "special_harness")
    _seed(client)
    _register(client)

    resp = client.post(
        "/api/fleet/queue/peek",
        params={"runner_id": "r1"},
        json={"capabilities": _DEFAULT_CAPABILITY, "policy": "hold"},
    )
    assert resp.status_code == 200, resp.text
    body: _Queue = resp.json()
    assert body["entries"] == []


def test_matched_peek_hold_returns_a_usable_head_normally(client: TestClient) -> None:
    workable = _seed(client)
    _register(client)

    resp = client.post(
        "/api/fleet/queue/peek",
        params={"runner_id": "r1"},
        json={"capabilities": _DEFAULT_CAPABILITY, "policy": "hold"},
    )
    assert resp.status_code == 200, resp.text
    body: _Queue = resp.json()
    entries = body["entries"]
    assert [e["chunk_id"] for e in entries] == [workable]
    assert entries[0]["position"] == 0


def test_matched_peek_no_capabilities_asserted_matches_no_entry(client: TestClient) -> None:
    """An empty ``capabilities`` list is eligible for nothing — no entry is returned, even
    for a chunk that names no harness."""
    _seed(client)
    _seed_harness_chunk(client, "special_harness")
    _register(client)

    resp = client.post("/api/fleet/queue/peek", params={"runner_id": "r1"}, json={})
    assert resp.status_code == 200, resp.text
    body: _Queue = resp.json()
    assert body["entries"] == []


def test_matched_peek_an_unrecognized_policy_value_round_trips_as_pass_over(client: TestClient) -> None:
    _seed_harness_chunk(client, "special_harness")  # the head, skipped rather than absent
    workable = _seed(client)
    _register(client)

    resp = client.post(
        "/api/fleet/queue/peek",
        params={"runner_id": "r1"},
        json={"capabilities": _DEFAULT_CAPABILITY, "policy": "not-a-real-policy"},
    )
    assert resp.status_code == 200, resp.text
    body: _Queue = resp.json()
    assert [e["chunk_id"] for e in body["entries"]] == [workable]


def test_matched_peek_the_blocked_dimension_takes_the_same_policy_as_the_capability_one(client: TestClient) -> None:
    blocked = _seed(client)
    workable = _seed(client)
    _register_with_capabilities(client, _DEFAULT_CAPABILITY)
    client.post("/_levers/dependency_unmet", json={"chunk_id": blocked, "payload": {"prerequisite_chunk_id": "ch_x"}})

    pass_over = client.post(
        "/api/fleet/queue/peek", params={"runner_id": "r1"}, json={"capabilities": _DEFAULT_CAPABILITY}
    )
    passed: _Queue = pass_over.json()
    assert [e["chunk_id"] for e in passed["entries"]] == [workable]

    hold = client.post(
        "/api/fleet/queue/peek",
        params={"runner_id": "r1"},
        json={"capabilities": _DEFAULT_CAPABILITY, "policy": "hold"},
    )
    held: _Queue = hold.json()
    assert held["entries"] == []

    # the peek's own read never consumes the lever (mirrors GET /queue/peek).
    still_blocked = client.post(
        "/api/fleet/queue/peek",
        params={"runner_id": "r1"},
        json={"capabilities": _DEFAULT_CAPABILITY, "policy": "hold"},
    )
    blocked_body: _Queue = still_blocked.json()
    assert blocked_body["entries"] == []


def test_matched_peek_refuses_401_without_a_token(client: TestClient) -> None:
    _seed(client)
    resp = TestClient(client.app).post("/api/fleet/queue/peek", json={})
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "missing or malformed Authorization header"
    assert resp.json()["type"] == "urn:blizzard:problem:authentication-required"


def test_matched_peek_refuses_401_for_a_token_the_hub_never_issued(client: TestClient) -> None:
    _seed(client)
    resp = client.post("/api/fleet/queue/peek", headers={"Authorization": "Bearer ghost"}, json={})
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "bearer token does not resolve to a known runner"
    assert resp.json()["type"] == "urn:blizzard:problem:authentication-unresolved"


def test_matched_peek_answers_an_added_runner_that_has_never_registered(client: TestClient) -> None:
    """Like the real verb, the peek needs only a resolved principal — no registration."""
    chunk_id = _seed(client)
    resp = client.post("/api/fleet/queue/peek", params={"runner_id": "fresh"}, json={"capabilities": []})
    assert resp.status_code == 200, resp.text
    body: _Queue = resp.json()
    assert [e["chunk_id"] for e in body["entries"]] in ([], [chunk_id])


def test_matched_peek_leaves_the_legacy_verb_unfiltered(client: TestClient) -> None:
    """The legacy ``GET`` keeps returning the full, unfiltered order regardless of the
    matched verb's own filtering — no shared state between the two beyond the queue
    itself."""
    ineligible = _seed_harness_chunk(client, "special_harness")
    workable = _seed(client)
    _register(client)
    client.post("/api/fleet/queue/peek", params={"runner_id": "r1"}, json={"capabilities": _DEFAULT_CAPABILITY})

    body: _Queue = client.get("/api/fleet/queue/peek").json()
    legacy = body["entries"]
    assert [e["chunk_id"] for e in legacy] == [ineligible, workable]


# --- claim revalidation -------------------------------


def _register_with_capabilities(
    client: TestClient, capabilities: Sequence[Mapping[str, object]], *, runner_id: str = "r1"
) -> None:
    resp = client.post(
        "/api/fleet/runners", json={"runner_id": runner_id, "workspace_id": "ws", "capabilities": capabilities}
    )
    assert resp.status_code == 201, resp.text


def test_claim_denied_when_stored_capabilities_no_longer_satisfy_the_chunk(client: TestClient) -> None:
    """A claim is refused with a 409 distinct from ``ClaimConflict`` and
    ``DependencyUnmet`` when the runner's *stored* registration cannot run the chunk's
    reachable lineage — the route is never minted."""
    chunk_id = _seed_harness_chunk(client, "special_harness")
    _register_with_capabilities(client, _DEFAULT_CAPABILITY)  # advertises "claude_code", not "special_harness"

    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 409, denied.text
    body: dict[str, object] = denied.json()
    assert body["type"] == "urn:blizzard:problem:claim-incompatible"
    assert "held_by_runner_id" not in body
    assert "prerequisite_chunk_id" not in body
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["route"] is None


def test_claim_allowed_when_stored_capabilities_satisfy_the_chunk(client: TestClient) -> None:
    chunk_id = _seed(client)  # no declared harness preference — a default capability satisfies it
    _register_with_capabilities(client, _DEFAULT_CAPABILITY)

    claimed = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert claimed.status_code == 201, claimed.text
    detail: _RoutedChunk = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["route"]["runner_id"] == "r1"


def test_claim_with_no_registered_capabilities_is_refused(client: TestClient) -> None:
    """A registration reporting no capabilities at all is eligible for nothing — the
    previous-minor / never-re-registered runner is refused like any incompatible one."""
    chunk_id = _seed(client)
    _register(client)  # no capabilities field at all

    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 409, denied.text
    body: dict[str, object] = denied.json()
    assert body["type"] == "urn:blizzard:problem:claim-incompatible"


def test_claim_denied_once_capabilities_regress_between_registration_and_claim(client: TestClient) -> None:
    """The peek-then-claim skew window: the claim re-reads the stored registration fresh
    rather than trusting a once-true snapshot."""
    chunk_id = _seed_harness_chunk(client, "special_harness")
    _register_with_capabilities(client, [{"harness_id": "special_harness", "default": True}])

    _register_with_capabilities(client, _DEFAULT_CAPABILITY)  # capability change lands before the claim
    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 409, denied.text
    body: dict[str, object] = denied.json()
    assert body["type"] == "urn:blizzard:problem:claim-incompatible"


# --- levers -----------------------------------------------------------------


def test_lever_catalog_lists_all_levers(client: TestClient) -> None:
    body: dict[str, dict[str, object]] = client.get("/_levers").json()
    catalog = body["catalog"]
    assert set(catalog) == {
        "delay",
        "artifact_refusal",
        "delay_transcripts",
        "drop_ack",
        "conflicting_fact",
        "unreachable",
        "unreachable_transcripts",
        "replay",
        "stale_envelope",
        "chunk_unknown",
        "dependency_unmet",
        "host_plane_absent",
        "fleet_flags",
        "idp_offered",
        "sign_in_answer",
        "version_refused",
        "legacy_claim_refusals",
        "legacy_identity_refusals",
        "legacy_version_refusals",
        "legacy_rekey_refusals",
        "legacy_read_refusals",
        "legacy_host_runner_refusals",
        "legacy_auth_refusals",
        "claim_runner_retired",
        "claim_runner_version_refused",
        "pinned_graph_missing",
        "enforce_release_route_token",
        "runner_read_missing",
        "host_add_runner_lifecycle_conflict",
        "host_retire_lifecycle_conflict",
    }


def test_lever_unreachable_heals_mid_lease(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    assert client.post("/_levers/unreachable", json={"remaining": 2}).status_code == 200
    assert client.get(f"/api/fleet/chunks/{chunk_id}/envelope").status_code == 503
    assert client.get(f"/api/fleet/chunks/{chunk_id}/envelope").status_code == 503
    assert client.get(f"/api/fleet/chunks/{chunk_id}/envelope").status_code == 200  # healed after 2


def test_lever_unreachable_transcripts_is_scoped_to_its_own_route(client: TestClient) -> None:
    """A wedged transcript flush never blocks the fact lane — the lever fails
    ``/transcripts`` alone, and ``/events`` (and everything else) stays healthy."""
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    assert client.post("/_levers/unreachable_transcripts", json={}).status_code == 200

    failed = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": []})
    assert failed.status_code == 503

    healthy = client.post("/api/fleet/events", json={"runner_id": "r1", "facts": []})
    assert healthy.status_code == 200
    assert client.get(f"/api/fleet/chunks/{chunk_id}/envelope").status_code == 200


def test_lever_delay_transcripts_is_scoped_to_its_own_route(client: TestClient) -> None:
    """The lane-independence claim above is "a wedged OR SLOW transcript flush
    never blocks the fact lane" — ``unreachable_transcripts`` above only ever proves the
    hard-down half. This lever proves the slow half: ``/transcripts`` alone sleeps,
    ``/events`` (and everything else) stays fast."""
    import time

    delay_ms = 1000
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    # Global, not chunk-scoped (matching `unreachable_transcripts` above): the transcripts
    # route's path carries no `chunks/{id}` segment at all (`chunk_id` lives in each
    # record's own JSON body), so a per-chunk-scoped lever could never match it.
    client.post("/_levers/delay_transcripts", json={"payload": {"ms": delay_ms}})

    started = time.monotonic()
    slow = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": []})
    assert time.monotonic() - started >= delay_ms / 1000 * 0.9
    assert slow.status_code == 200  # delayed, not failed

    started = time.monotonic()
    fast = client.post("/api/fleet/events", json={"runner_id": "r1", "facts": []})
    # Bounded by half the delay, not an absolute figure: the delay is wide enough that
    # a loaded runner's scheduling jitter cannot reach the bound, yet a sleep leaking onto
    # this route would still exceed it.
    assert time.monotonic() - started < delay_ms / 1000 / 2
    assert fast.status_code == 200


@pytest.mark.asyncio
async def test_lever_delay_transcripts_does_not_block_concurrent_requests() -> None:
    """A synchronous sleep in the middleware would hold the whole event loop —
    a concurrent, undelayed request would then wait out the delay too, not just the one
    lever-targeted route."""
    import asyncio
    import time

    from httpx2 import ASGITransport, AsyncClient

    app = create_app(clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC)))
    token = runner_token("r1")
    app.state.service.add_runner(name="r1", runner_id="r1", token=token)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as ac:
        await ac.post("/_levers/delay_transcripts", json={"payload": {"ms": 300}})
        started = time.monotonic()
        fast_finished_at = None

        async def fast_call():
            nonlocal fast_finished_at
            resp = await ac.post("/api/fleet/events", json={"runner_id": "r1", "facts": []})
            fast_finished_at = time.monotonic() - started
            return resp

        slow, fast = await asyncio.gather(
            ac.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": []}), fast_call()
        )

    assert slow.status_code == 200
    assert fast.status_code == 200
    assert fast_finished_at is not None
    # A blocking sleep would freeze the whole loop, so this undelayed request could not
    # complete until the delay elapsed too.
    assert fast_finished_at < 0.15


def test_lever_stale_envelope_fences_out_the_completion(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post("/_levers/stale_envelope", json={"chunk_id": chunk_id})
    env: _EpochResponse = client.get(f"/api/fleet/chunks/{chunk_id}/envelope").json()
    assert env["epoch"] == 0  # stale: latest_epoch (1) - 1
    rejected = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": env["epoch"], "runner_id": "r1", "from_node_id": "build"},
    )
    body: _FailureResponse = rejected.json()
    assert body["outcome"] == "failure"
    assert "stale" in body["detail"]


# --- request capture ------------------------------------------------------


def test_captured_records_the_authorization_header_on_an_api_call(client: TestClient) -> None:
    service = _service(client)
    service.add_runner(name="r1", runner_id="r1", token="tok-123")
    resp = client.post(
        "/api/fleet/runners",
        json={"workspace_id": "ws"},
        headers={"Authorization": "Bearer tok-123"},
    )
    assert resp.status_code == 201

    body: _CapturedResponse = client.get("/_captured").json()
    captured = body["requests"]
    assert len(captured) == 1
    entry = captured[0]
    assert entry["method"] == "POST"
    assert entry["path"] == "/api/fleet/runners"
    assert entry["headers"]["authorization"] == "Bearer tok-123"


def test_captured_records_a_json_body_parsed(client: TestClient) -> None:
    client.post("/api/fleet/runners", json={"workspace_id": "ws"})
    body: _CapturedResponse = client.get("/_captured").json()
    assert body["requests"][0]["body"] == {"workspace_id": "ws"}


def test_captured_records_a_non_json_or_empty_body_as_null(client: TestClient) -> None:
    client.post("/api/fleet/runners", content=b"not json", headers={"Content-Type": "text/plain"})
    client.get("/api/fleet/queue/peek")
    body: _CapturedResponse = client.get("/_captured").json()
    assert [r["body"] for r in body["requests"]] == [None, None]


def test_captured_omits_a_request_with_no_authorization_header(client: TestClient) -> None:
    TestClient(client.app).get("/api/fleet/queue/peek")
    body: _CapturedResponse = client.get("/_captured").json()
    entry = body["requests"][0]
    assert "authorization" not in entry["headers"]


def test_captured_ignores_control_plane_calls(client: TestClient) -> None:
    _seed(client)  # POST /_seed/chunk
    client.get("/_levers")
    body: _CapturedResponse = client.get("/_captured").json()
    assert body["requests"] == []


def test_captured_reset_clears_the_log(client: TestClient) -> None:
    client.get("/api/fleet/queue/peek")
    before: _CapturedResponse = client.get("/_captured").json()
    assert len(before["requests"]) == 1
    assert client.post("/_captured/reset").status_code == 200
    after: _CapturedResponse = client.get("/_captured").json()
    assert after["requests"] == []


def test_captured_is_readable_even_while_unreachable_is_armed(client: TestClient) -> None:
    assert client.post("/_levers/unreachable", json={}).status_code == 200
    assert client.get("/api/fleet/queue/peek").status_code == 503
    # The control plane (incl. /_captured itself) stays exempt from `unreachable`, and the
    # 503'd call it recorded on the way in is still readable.
    captured = client.get("/_captured")
    assert captured.status_code == 200
    body: _CapturedResponse = captured.json()
    assert body["requests"][0]["path"] == "/api/fleet/queue/peek"


def test_lever_drop_ack_advances_but_502s_and_reapply_is_idempotent(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post("/_levers/drop_ack", json={"chunk_id": chunk_id, "remaining": 1})
    dropped = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )
    assert dropped.status_code == 503  # the ack is dropped
    after_drop: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert after_drop["current_node_id"] == "review"  # the write landed
    reflush = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )
    assert reflush.status_code == 200
    replay: dict[str, object] = reflush.json()
    assert replay["outcome"] == "next"
    after_reflush: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert after_reflush["current_node_id"] == "review"


def test_lever_replay_re_emits_the_previous_response(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    first = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )
    first_body: dict[str, object] = first.json()
    assert first_body["outcome"] == "next"
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    node_after_first = detail["current_node_id"]
    client.post("/_levers/replay", json={"chunk_id": chunk_id})
    replayed = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "review"},
    )
    replay_body: dict[str, object] = replayed.json()
    assert replay_body["outcome"] == "next"
    after: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert after["current_node_id"] == node_after_first


def test_lever_conflicting_fact_reports_a_foreign_holder(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    # armed single-shot (remaining=1): the conflicting fact surfaces once, then self-expires.
    client.post(
        "/_levers/conflicting_fact",
        json={"chunk_id": chunk_id, "remaining": 1, "payload": {"runner_id": "ghost-runner"}},
    )
    first: _RoutedChunk = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert first["route"]["runner_id"] == "ghost-runner"
    second: _RoutedChunk = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert second["route"]["runner_id"] == "r1"


def test_lever_delay_slows_the_response(client: TestClient) -> None:
    import time

    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post("/_levers/delay", json={"chunk_id": chunk_id, "payload": {"ms": 200}})
    started = time.monotonic()
    client.get(f"/api/fleet/chunks/{chunk_id}")
    assert time.monotonic() - started >= 0.18


def test_lever_chunk_unknown_404s_mid_lease_then_self_expires(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    assert client.post("/_levers/chunk_unknown", json={"chunk_id": chunk_id, "remaining": 2}).status_code == 200
    assert client.get(f"/api/fleet/chunks/{chunk_id}").status_code == 404
    assert client.get(f"/api/fleet/chunks/{chunk_id}/envelope").status_code == 404
    # healed after 2 affected calls — the chunk's actual state was never deleted.
    healed = client.get(f"/api/fleet/chunks/{chunk_id}")
    assert healed.status_code == 200
    body: _SeedResponse = healed.json()
    assert body["chunk_id"] == chunk_id


def test_lever_dependency_unmet_denies_the_claim_naming_the_prerequisite(client: TestClient) -> None:
    """An unmet prerequisite denies the claim without exposing its identity."""
    chunk_id = _seed(client)
    client.post(
        "/_levers/dependency_unmet",
        json={"chunk_id": chunk_id, "payload": {"prerequisite_chunk_id": "ch_prereq"}},
    )

    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 409, denied.text
    body: dict[str, object] = denied.json()
    assert body["type"] == "urn:blizzard:problem:claim-dependency"
    assert "prerequisite_chunk_id" not in body
    assert "held_by_runner_id" not in body
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["route"] is None


def test_lever_dependency_unmet_is_sticky_until_cleared(client: TestClient) -> None:
    """Unlike a one-shot fact, an unmet dependency stands until the operator clears it —
    the lever stays armed with no ``remaining`` set, so it denies every claim attempt."""
    chunk_id = _seed(client)
    client.post(
        "/_levers/dependency_unmet",
        json={"chunk_id": chunk_id, "payload": {"prerequisite_chunk_id": "ch_prereq"}},
    )

    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 409
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 409

    client.delete("/_levers/dependency_unmet", params={"chunk_id": chunk_id})
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201


# --- new fleet routes --------------------------------------


def test_get_question_returns_the_question_view(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 10,
                    "kind": "question.asked",
                    "payload": {
                        "question_id": "q1",
                        "chunk_id": chunk_id,
                        "epoch": 1,
                        "question": "merge now?",
                        "options": ["yes", "no"],
                        "asked_at": "2026-07-13T00:00:00+00:00",
                    },
                }
            ],
        },
    )
    view = client.get("/api/fleet/questions/q1")
    assert view.status_code == 200
    body: dict[str, object] = view.json()
    assert body["question_id"] == "q1"
    assert body["chunk_id"] == chunk_id
    assert body["runner_id"] == "r1"
    assert body["question"] == "merge now?"
    assert body["options"] == ["yes", "no"]
    assert body["answered"] is False
    # ... and it shows up on the chunk's own detail read too.
    detail: _ChunkQuestions = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    detail_questions = detail["questions"]
    assert [q["question_id"] for q in detail_questions] == ["q1"]


def test_get_question_404s_on_unknown_question(client: TestClient) -> None:
    assert client.get("/api/fleet/questions/unknown").status_code == 404


@pytest.mark.parametrize("report", ["leases", "escalations"])
def test_the_direct_lease_and_escalation_report_routes_are_retired(client: TestClient, report: str) -> None:
    """``lease.minted`` and ``escalation.recorded`` reach the hub through ``POST /events`` alone."""
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)

    resp = client.post(f"/api/fleet/chunks/{chunk_id}/{report}", json={"epoch": 1, "runner_id": "r1"})

    assert resp.status_code == 404


def test_events_escalation_recorded_carries_an_unrecognized_cause_verbatim(client: TestClient) -> None:
    batched = _seed(client)
    _claim_and_fence(client, batched)
    _push_fact(
        client,
        "escalation.recorded",
        {"chunk_id": batched, "epoch": 1, "cause": "some-future-cause", "detail": "kept verbatim"},
        seq=2,
    )
    detail: _ChunkEscalation = client.get(f"/api/fleet/chunks/{batched}").json()
    escalation = detail["escalation"]
    assert (escalation["cause"], escalation["detail"]) == ("some-future-cause", "kept verbatim")


def test_hub_advance_completes_a_chunk_parked_at_the_entry_hub_node(client: TestClient) -> None:
    resp = client.post("/_seed/chunk", json={"entry": "deliver", "nodes": {"deliver": {"executor": "hub"}}})
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]
    _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    before: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert before["status"] == "running"

    advance = client.post(f"/api/fleet/chunks/{chunk_id}/hub-advance")
    assert advance.status_code == 200
    result: dict[str, object] = advance.json()
    assert result == {
        "chunk_id": chunk_id,
        "status": "done",
        "ran": True,
        "outcome_choice": None,
        "to_node_name": None,
        "detail": "hub node advanced to done",
    }
    after: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert after["status"] == "done"


def test_hub_advance_is_a_noop_when_not_parked_at_a_hub_node(client: TestClient) -> None:
    chunk_id = _seed(client)  # entry node "build" is executor: runner
    _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    advance = client.post(f"/api/fleet/chunks/{chunk_id}/hub-advance")
    assert advance.status_code == 200
    body: dict[str, object] = advance.json()
    assert body["ran"] is False
    assert body["detail"] == "not parked at a hub command node"


def test_hub_advance_404s_on_unknown_chunk(client: TestClient) -> None:
    assert client.post("/api/fleet/chunks/unknown/hub-advance").status_code == 404


def _push_fact(client: TestClient, kind: str, payload: dict[str, object], *, seq: int) -> dict[str, object]:
    resp = client.post(
        "/api/fleet/events", json={"runner_id": "r1", "facts": [{"seq": seq, "kind": kind, "payload": payload}]}
    )
    assert resp.status_code == 200
    body: dict[str, object] = resp.json()
    return body


def test_a_stale_escalation_and_question_are_fenced_out(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id, epoch=2)
    escalated = _push_fact(
        client, "escalation.recorded", {"chunk_id": chunk_id, "epoch": 1, "takeover_command": "x"}, seq=3
    )
    assert escalated["rejected"] == [3]
    asked = _push_fact(
        client, "question.asked", {"chunk_id": chunk_id, "question_id": "q_1", "epoch": 1, "question": "?"}, seq=4
    )
    assert asked["rejected"] == [4]
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["escalation"] is None
    assert client.get("/api/fleet/questions/q_1").status_code == 404


def test_a_stopped_chunk_refuses_escalations_and_questions(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    assert client.post("/_seed/stop", json={"chunk_id": chunk_id}).status_code < 300
    escalated = _push_fact(
        client, "escalation.recorded", {"chunk_id": chunk_id, "epoch": 1, "takeover_command": "x"}, seq=2
    )
    assert escalated["rejected"] == [2]
    asked = _push_fact(
        client, "question.asked", {"chunk_id": chunk_id, "question_id": "q_1", "epoch": 1, "question": "?"}, seq=3
    )
    assert asked["rejected"] == [3]


# --- /events full fact vocabulary + ack partitioning -------------------------


def test_rejected_resume_preserves_the_default_pause_attribution(client: TestClient) -> None:
    _register(client)
    assert _push_fact(client, "runner.locally_paused", {"reason": None, "future": 42}, seq=1)["applied"] == [1]
    ack = _push_fact(client, "runner.locally_resumed", {"by": 17}, seq=2)
    assert ack["rejected"] == [2]
    assert ack["high_water"] == 1
    view = client.get("/api/fleet/runners/r1").json()
    assert view["locally_paused"] is True
    assert view["locally_paused_by"] == "operator"
    assert view["locally_paused_reason"] is None


def test_invalid_pause_attribution_does_not_block_a_resume(client: TestClient) -> None:
    facts = [
        {"seq": 1, "kind": "runner.locally_paused", "payload": {"by": 17}},
        {"seq": 2, "kind": "runner.locally_resumed", "payload": {"future": True}},
    ]
    response = client.post("/api/fleet/events", json={"runner_id": "r1", "facts": facts})
    assert response.status_code == 200
    ack = response.json()
    assert ack["rejected"] == [1]
    assert ack["applied"] == [2]
    assert ack["high_water"] == 2


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("lease.minted", {"chunk_id": "c", "epoch": 1, "route_token": False}),
        ("escalation.recorded", {"chunk_id": "c", "epoch": 1, "takeover_command": None}),
        ("question.asked", {"chunk_id": "c", "epoch": 1, "question_id": "q", "question": "?", "session_id": 7}),
        ("event.recorded", {"kind": "command-failed", "severity": "warning", "message": []}),
        ("runner.locally_resumed", {"by": None}),
        ("runner.locally_paused", {"reason": 1}),
        ("external_subscription_usage.sampled", {"slug": "plan", "name": False}),
        ("external_subscription_usage.missed", {"slug": "plan", "reason": "timeout", "name": 3}),
        (
            "usage.recorded",
            {
                "chunk_id": "c",
                "node_id": "n",
                "epoch": 1,
                "kind": "worker",
                "model": "m",
                "input_tokens": 1,
                "output_tokens": 2,
                "cache_read_tokens": 0,
                "cache_create_tokens": 0,
                "cost_usd": "NaN",
            },
        ),
    ],
)
def test_invalid_optional_fields_are_rejected(client: TestClient, kind: str, payload: dict[str, object]) -> None:
    ack = _push_fact(client, kind, payload, seq=1)
    assert ack["rejected"] == [1]
    assert ack["high_water"] == 0


def test_events_malformed_payloads_do_not_advance_the_fence_or_abort_the_batch(client: TestClient) -> None:
    chunk = _seed(client)
    facts = [
        ("lease.minted", {"chunk_id": chunk, "epoch": "9"}),
        ("question.asked", {"chunk_id": chunk, "epoch": 1, "question_id": "q"}),
        ("event.recorded", {"kind": "spawn.failed", "severity": 1}),
        ("usage.recorded", {"chunk_id": chunk, "epoch": 1}),
        ("external_subscription_usage.missed", {"slug": "plan", "reason": " "}),
        ("escalation.recorded", {"chunk_id": chunk, "epoch": 1, "extra": True}),
        ("lease.minted", {"chunk_id": chunk, "epoch": True}),
        ("runner.locally_paused", None),
    ]
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {"seq": seq, "kind": kind, "payload": payload} for seq, (kind, payload) in enumerate(facts, start=1)
            ],
        },
    ).json()
    assert ack["rejected"] == [1, 2, 3, 4, 5, 7, 8]
    assert ack["applied"] == [6]
    assert ack["high_water"] == 6
    assert client.get("/api/fleet/questions/q").status_code == 404


def test_events_escalation_recorded_sets_chunk_detail_escalation(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "escalation.recorded",
                    "payload": {
                        "chunk_id": chunk_id,
                        "epoch": 1,
                        "takeover_command": "take it over",
                        "wrapped_takeover_command": f"blizzard runner takeover {chunk_id} --dir /runner",
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [2]
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["escalation"] == {
        "epoch": 1,
        "takeover_command": "take it over",
        "wrapped_takeover_command": f"blizzard runner takeover {chunk_id} --dir /runner",
        "cause": None,
        "detail": None,
    }


def test_events_answer_delivered_marks_the_answered_question_delivered(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "question.asked",
                    "payload": {
                        "question_id": "q1",
                        "chunk_id": chunk_id,
                        "epoch": 1,
                        "question": "?",
                        "asked_at": "2026-07-13T00:00:00+00:00",
                    },
                }
            ],
        },
    )
    client.post("/_seed/answer", json={"question_id": "q1", "answer": "yes"})
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 3, "kind": "answer.delivered", "payload": {"question_id": "q1", "chunk_id": chunk_id}}],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [3]
    polled: dict[str, object] = client.get("/api/fleet/questions/q1").json()
    assert polled["answered"] is True
    # The delivery is readable in its own right, not folded into
    # `answered` — the real hub's view carries the same pair off `answer_deliveries`.
    assert polled["delivered"] is True
    assert polled["delivered_at"] is not None


def test_events_runner_locally_paused_and_resumed_are_runner_scoped(client: TestClient) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    paused = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "runner.locally_paused", "payload": {"by": "op", "reason": "maintenance"}}],
        },
    )
    paused_body: _FactAck = paused.json()
    assert paused_body["applied"] == [1]
    view: dict[str, object] = client.get("/api/fleet/runners/r1").json()
    assert view["locally_paused"] is True
    assert view["locally_paused_by"] == "op"
    assert view["locally_paused_reason"] == "maintenance"

    resumed = client.post(
        "/api/fleet/events",
        json={"runner_id": "r1", "facts": [{"seq": 2, "kind": "runner.locally_resumed", "payload": {}}]},
    )
    resumed_body: _FactAck = resumed.json()
    assert resumed_body["applied"] == [2]
    view = client.get("/api/fleet/runners/r1").json()
    assert view["locally_paused"] is False
    assert view["locally_paused_by"] is None


def test_out_of_range_usage_does_not_block_later_facts(client: TestClient) -> None:
    payload: dict[str, object] = {
        "chunk_id": "x",
        "node_id": "x",
        "kind": "x",
        "model": "x",
        "epoch": 1,
        "input_tokens": 10**30,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_create_tokens": 0,
    }
    facts: list[dict[str, object]] = [
        {"seq": 1, "kind": "usage.recorded", "payload": payload},
        {"seq": 2, "kind": "runner.locally_resumed", "payload": {}},
    ]
    body = {"runner_id": "r1", "facts": facts}
    response = client.post("/api/fleet/events", json=body)
    assert response.status_code == 200, response.text
    ack = response.json()
    assert ack["rejected"] == [1]
    assert ack["applied"] == [2]
    assert ack["high_water"] == 2
    replay = client.post("/api/fleet/events", json=body).json()
    assert replay["already_applied"] == [1, 2]
    assert replay["applied"] == replay["rejected"] == []
    assert replay["high_water"] == 2

    facts[0] = {"seq": 3, "kind": "usage.recorded", "payload": {**payload, "input_tokens": 2**31 - 1}}
    facts[1] = {"seq": 2**31, "kind": "runner.locally_paused", "payload": {}}
    boundary = client.post("/api/fleet/events", json=body).json()
    assert boundary["applied"] == [3]
    assert boundary["rejected"] == [2**31]
    assert boundary["high_water"] == 3


def test_requeue_note_requires_the_current_route_holder(client: TestClient) -> None:
    chunk = _seed(client)
    payload: dict[str, object] = {"chunk_id": chunk, "note": "retry", "at": "2026-07-17T13:00:00+00:00", "future": True}
    assert _push_fact(client, "requeue.noted", payload, seq=1)["rejected"] == [1]
    _claim_and_fence(client, chunk)
    assert _push_fact(client, "requeue.noted", {"note": "missing chunk"}, seq=2)["rejected"] == [2]
    assert _push_fact(client, "requeue.noted", payload, seq=3)["applied"] == [3]
    assert _push_fact(client, "requeue.noted", payload, seq=3)["already_applied"] == [3]
    assert _push_fact(client, "requeue.noted", {"chunk_id": chunk}, seq=4)["applied"] == [4]


def test_events_usage_recorded_is_accepted(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "usage.recorded",
                    "payload": {
                        "chunk_id": chunk_id,
                        "node_id": "build",
                        "epoch": 1,
                        "kind": "worker",
                        "model": "claude-opus-4-8",
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_read_tokens": 0,
                        "cache_create_tokens": 0,
                    },
                }
            ],
        },
    )
    body: dict[str, object] = ack.json()
    assert body["applied"] == [2]
    assert body["rejected"] == []


def test_a_report_that_outruns_its_registration_is_readable_once_it_lands(client: TestClient) -> None:
    """The outbound buffer replays an outage in FIFO order, so a self-report can legitimately
    reach the hub before the registration that follows it. The real hub persists both kinds
    without a known runner; acking and discarding would make that ordering untestable."""
    reports: tuple[tuple[int, str, dict[str, object]], ...] = (
        (1, "runner.locally_paused", {"by": "op", "reason": "maintenance"}),
        (
            2,
            "external_subscription_usage.sampled",
            {"slug": "anthropic", "sampled_at": "2026-08-01T12:00:00+00:00", "windows": []},
        ),
    )
    for seq, kind, payload in reports:
        ack = client.post(
            "/api/fleet/events",
            json={"runner_id": "late", "facts": [{"seq": seq, "kind": kind, "payload": payload}]},
        )
        body: _FactAck = ack.json()
        assert body["applied"] == [seq]

    client.post("/api/fleet/runners", json={"runner_id": "late", "workspace_id": "ws"})

    view: dict[str, object] = client.get("/api/fleet/runners/late").json()
    assert view["locally_paused"] is True
    assert view["locally_paused_by"] == "op"
    assert view["subscriptions"] == [
        {
            "slug": "anthropic",
            "name": "anthropic",
            "sampled_at": "2026-08-01T12:00:00+00:00",
            "windows": [],
            "condition": None,
            "miss_reason": None,
            "missed_at": None,
            "fingerprint": None,
        }
    ]


def test_malformed_usage_windows_are_omitted_and_a_later_valid_empty_sample_renders(client: TestClient) -> None:
    """The mock drops invalid windows while accepting the advisory sample, like the real hub."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    valid_window = {
        "window": "5h",
        "utilization_pct": 42.5,
        "resets_at": "2026-08-01T17:00:00+00:00",
        "window_seconds": 18000,
    }
    malformed = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "anthropic",
                        "name": "Anthropic",
                        "sampled_at": "2026-08-01T12:00:00+00:00",
                        "windows": [
                            valid_window,
                            {"window": "7d", "utilization_pct": 10.0},
                            {
                                "window": "1h",
                                "utilization_pct": "not-a-number",
                                "resets_at": "2026-08-01T13:00:00+00:00",
                                "window_seconds": 3600,
                            },
                            {
                                "window": "daily",
                                "utilization_pct": 20.0,
                                "resets_at": "not-an-instant",
                                "window_seconds": 86400,
                            },
                            {
                                "window": "zero",
                                "utilization_pct": 20.0,
                                "resets_at": "2026-08-01T12:00:00+00:00",
                                "window_seconds": 0,
                            },
                        ],
                    },
                }
            ],
        },
    )
    malformed_body: _FactAck = malformed.json()
    assert malformed_body["applied"] == [1]

    first_read = client.get("/api/fleet/runners/r1")
    assert first_read.status_code == 200
    first_body: _UsageView = first_read.json()
    assert first_body["subscriptions"][0]["windows"] == [valid_window]

    healthy = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "anthropic",
                        "name": "Anthropic",
                        "sampled_at": "2026-08-01T12:01:00+00:00",
                        "windows": [],
                    },
                }
            ],
        },
    )
    healthy_body: _FactAck = healthy.json()
    assert healthy_body["applied"] == [2]

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == [
        {
            "slug": "anthropic",
            "name": "Anthropic",
            "sampled_at": "2026-08-01T12:01:00+00:00",
            "windows": [],
            "condition": None,
            "miss_reason": None,
            "missed_at": None,
            "fingerprint": None,
        }
    ]


@pytest.mark.parametrize(
    ("sampled_at", "expected"),
    [
        ("not-an-instant", "2026-07-13T00:00:00+00:00"),
        ("2026-08-01T12:00:00", "2026-08-01T12:00:00+00:00"),
        ("2026-08-01T14:00:00+02:00", "2026-08-01T12:00:00+00:00"),
    ],
)
def test_sampled_at_matches_the_real_hubs_utc_and_fallback_semantics(
    client: TestClient, sampled_at: str, expected: str
) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    response = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {"slug": "anthropic", "sampled_at": sampled_at, "windows": []},
                }
            ],
        },
    )

    body: _FactAck = response.json()
    assert body["applied"] == [1]
    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"][0]["sampled_at"] == expected


@pytest.mark.parametrize(
    "invalid_pct",
    [float("nan"), float("inf"), float("-inf"), -0.1, 100.1],
    ids=["nan", "inf", "-inf", "below", "above"],
)
def test_non_finite_or_out_of_range_utilization_windows_are_omitted_at_ingest(
    client: TestClient, invalid_pct: float
) -> None:
    service = _service(client)
    valid_window = {
        "window": "5h",
        "utilization_pct": 42.5,
        "resets_at": "2026-08-01T17:00:00+00:00",
        "window_seconds": 18_000,
    }

    ack = service.ingest_facts(
        "r1",
        [
            {
                "seq": 1,
                "kind": "external_subscription_usage.sampled",
                "payload": {
                    "slug": "anthropic",
                    "sampled_at": "2026-08-01T12:00:00+00:00",
                    "windows": [
                        valid_window,
                        {
                            "window": "7d",
                            "utilization_pct": invalid_pct,
                            "resets_at": "2026-08-08T12:00:00+00:00",
                            "window_seconds": 604_800,
                        },
                    ],
                },
            }
        ],
    )

    assert ack.applied == [1]
    assert client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"}).status_code == 201
    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    windows = view["subscriptions"][0]["windows"]
    assert windows == [valid_window]
    json.dumps(windows, allow_nan=False)


def test_events_event_recorded_is_accepted(client: TestClient) -> None:
    """An operational event is never token-gated and needs no chunk — it
    lands off a runner-scoped batch with no claim in play."""
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "event.recorded",
                    "payload": {"severity": "error", "kind": "spawn.failed", "message": "no environment free"},
                }
            ],
        },
    )
    body: dict[str, object] = ack.json()
    assert body["applied"] == [1]
    assert body["rejected"] == []


def test_events_newest_external_usage_sample_wins_on_its_subscription(client: TestClient) -> None:
    """The newest sample overwrites the earlier sample for its slug."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    for seq, pct in ((1, 42.0), (2, 71.5)):
        ack = client.post(
            "/api/fleet/events",
            json={
                "runner_id": "r1",
                "facts": [
                    {
                        "seq": seq,
                        "kind": "external_subscription_usage.sampled",
                        "payload": {
                            "slug": "anthropic",
                            "sampled_at": f"2026-08-01T1{seq}:00:00+00:00",
                            "windows": [
                                {
                                    "window": "5h",
                                    "utilization_pct": pct,
                                    "resets_at": "2026-08-01T17:00:00+00:00",
                                    "window_seconds": 18000,
                                }
                            ],
                        },
                    }
                ],
            },
        )
        body: _FactAck = ack.json()
        assert body["applied"] == [seq]
    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    subscription = view["subscriptions"][0]
    assert subscription["sampled_at"] == "2026-08-01T12:00:00+00:00"
    assert subscription["windows"][0]["utilization_pct"] == 71.5


def test_registration_round_trips_env_capacity_onto_the_runner_view(client: TestClient) -> None:
    """``env_capacity`` is reported at registration and overwritten on every re-register,
    exactly like ``workspace_id``."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws", "env_capacity": 4})
    first: dict[str, object] = client.get("/api/fleet/runners/r1").json()
    assert first["env_capacity"] == 4
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws", "env_capacity": 2})
    second: dict[str, object] = client.get("/api/fleet/runners/r1").json()
    assert second["env_capacity"] == 2


def test_events_external_subscription_usage_sampled_is_accepted(client: TestClient) -> None:
    """A sampled external-subscription-usage snapshot is runner-scoped and
    advisory-only: applied for a runner the registry has never seen. That it survives to be
    read is pinned by ``test_a_report_that_outruns_its_registration_is_readable_once_it_lands``."""
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "anthropic",
                        "sampled_at": "2026-08-01T12:00:00+00:00",
                        "windows": [
                            {
                                "window": "5h",
                                "utilization_pct": 42.0,
                                "resets_at": "2026-08-01T17:00:00+00:00",
                                "window_seconds": 18000,
                            }
                        ],
                    },
                }
            ],
        },
    )
    body: dict[str, object] = ack.json()
    assert body["applied"] == [1]
    assert body["rejected"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"sampled_at": "2026-08-01T12:00:00+00:00", "windows": []},
        {"slug": "", "sampled_at": "2026-08-01T12:00:00+00:00", "windows": []},
        {"slug": 123, "sampled_at": "2026-08-01T12:00:00+00:00", "windows": []},
    ],
    ids=["missing-slug", "empty-slug", "non-string-slug"],
)
def test_events_invalid_external_usage_sample_is_rejected_without_a_subscription(
    client: TestClient, payload: dict[str, object]
) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})

    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": payload,
                }
            ],
        },
    )

    body: _FactAck = ack.json()
    assert body["rejected"] == [1]
    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == []


# The `missed` fact and its `condition` derivation.
# --------------------------------------------------------------------------- #


def test_events_external_subscription_usage_missed_is_accepted(client: TestClient) -> None:
    """A missed-fact report is runner-scoped and advisory-only, mirroring
    its sampled sibling — applied for a runner the registry has never seen."""
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "missed_at": "2026-08-01T12:00:00+00:00",
                        "reason": "credential_lapsed",
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [1]
    assert body["rejected"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"missed_at": "2026-08-01T12:00:00+00:00", "reason": "credential_lapsed"},
        {"slug": "", "missed_at": "2026-08-01T12:00:00+00:00", "reason": "credential_lapsed"},
        {"slug": 123, "missed_at": "2026-08-01T12:00:00+00:00", "reason": "credential_lapsed"},
    ],
    ids=["missing-slug", "empty-slug", "non-string-slug"],
)
def test_events_invalid_external_usage_miss_is_rejected_without_a_subscription(
    client: TestClient, payload: dict[str, object]
) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})

    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "external_subscription_usage.missed", "payload": payload}],
        },
    )

    body: _FactAck = ack.json()
    assert body["rejected"] == [1]
    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == []


def test_a_miss_with_no_prior_sample_renders_a_miss_only_lapsed_row(client: TestClient) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "missed_at": "2026-08-01T12:00:00+00:00",
                        "reason": "credential_lapsed",
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [1]

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == [
        {
            "slug": "openai",
            "name": "OpenAI",
            "sampled_at": None,
            "windows": [],
            "condition": "credential_lapsed",
            "miss_reason": "credential_lapsed",
            "missed_at": "2026-08-01T12:00:00+00:00",
            "fingerprint": None,
        }
    ]


def test_a_miss_newer_than_the_sample_sets_lapsed_over_the_surviving_sample(client: TestClient) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "sampled_at": "2026-08-01T12:00:00+00:00",
                        "windows": [],
                    },
                }
            ],
        },
    )
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "missed_at": "2026-08-01T12:05:00+00:00",
                        "reason": "credential_lapsed",
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [2]

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == [
        {
            "slug": "openai",
            "name": "OpenAI",
            "sampled_at": "2026-08-01T12:00:00+00:00",
            "windows": [],
            "condition": "credential_lapsed",
            "miss_reason": "credential_lapsed",
            "missed_at": "2026-08-01T12:05:00+00:00",
            "fingerprint": None,
        }
    ]


def test_a_sample_newer_than_the_miss_clears_the_condition(client: TestClient) -> None:
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "missed_at": "2026-08-01T12:00:00+00:00",
                        "reason": "credential_lapsed",
                    },
                }
            ],
        },
    )
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "sampled_at": "2026-08-01T12:05:00+00:00",
                        "windows": [],
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [2]

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == [
        {
            "slug": "openai",
            "name": "OpenAI",
            "sampled_at": "2026-08-01T12:05:00+00:00",
            "windows": [],
            "condition": None,
            "miss_reason": "credential_lapsed",
            "missed_at": "2026-08-01T12:00:00+00:00",
            "fingerprint": None,
        }
    ]


def test_a_non_lapsed_miss_reason_never_surfaces_as_a_condition(client: TestClient) -> None:
    """Only `credential_lapsed` ever surfaces as `condition` — every other reason is
    silent, whether or not a sample exists for the same slug."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "missed_at": "2026-08-01T12:00:00+00:00",
                        "reason": "endpoint_unreachable",
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [1]

    # Never sampled, and only a non-lapsed miss on record — simply absent.
    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert view["subscriptions"] == []


def test_a_miss_never_overwrites_the_sample_row_it_supersedes_in_the_view(client: TestClient) -> None:
    """The sample and miss are sibling records — a later sample after a miss reads
    back the sample's own report, not a value carried over from the miss."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.missed",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "missed_at": "2026-08-01T12:00:00+00:00",
                        "reason": "credential_lapsed",
                    },
                },
                {
                    "seq": 2,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {
                        "slug": "openai",
                        "name": "OpenAI",
                        "sampled_at": "2026-08-01T12:05:00+00:00",
                        "windows": [
                            {
                                "window": "5h",
                                "utilization_pct": 12.0,
                                "resets_at": "2026-08-01T17:00:00+00:00",
                                "window_seconds": 18000,
                            }
                        ],
                    },
                },
            ],
        },
    )

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    subscriptions = view["subscriptions"]
    assert len(subscriptions) == 1
    assert subscriptions[0]["condition"] is None
    assert subscriptions[0]["windows"][0]["utilization_pct"] == 12.0


def test_two_distinct_subscriptions_render_separately_on_the_subscriptions_collection(client: TestClient) -> None:
    """A runner declaring more than one subscription — each slug's
    sample lands and renders as its own entry in ``subscriptions``, distinct by slug and name."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    for seq, slug, name, pct in ((1, "anthropic", "Anthropic", 42.0), (2, "openai", "OpenAI", 17.0)):
        ack = client.post(
            "/api/fleet/events",
            json={
                "runner_id": "r1",
                "facts": [
                    {
                        "seq": seq,
                        "kind": "external_subscription_usage.sampled",
                        "payload": {
                            "slug": slug,
                            "name": name,
                            "sampled_at": "2026-08-01T12:00:00+00:00",
                            "windows": [
                                {
                                    "window": "5h",
                                    "utilization_pct": pct,
                                    "resets_at": "2026-08-01T17:00:00+00:00",
                                    "window_seconds": 18000,
                                }
                            ],
                        },
                    }
                ],
            },
        )
        body: _FactAck = ack.json()
        assert body["applied"] == [seq]

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    subscriptions = {s["slug"]: s for s in view["subscriptions"]}
    assert set(subscriptions) == {"anthropic", "openai"}
    assert subscriptions["anthropic"]["name"] == "Anthropic"
    assert subscriptions["openai"]["name"] == "OpenAI"
    assert subscriptions["anthropic"]["windows"][0]["utilization_pct"] == 42.0
    assert subscriptions["openai"]["windows"][0]["utilization_pct"] == 17.0


def test_each_subscription_advances_on_its_own_cadence_independently(client: TestClient) -> None:
    """A later sample for one slug must not touch a sibling slug's stored view (independent
    cadence) — each upsert is keyed on its own slug."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {"slug": "anthropic", "sampled_at": "2026-08-01T12:00:00+00:00", "windows": []},
                },
                {
                    "seq": 2,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {"slug": "openai", "sampled_at": "2026-08-01T12:05:00+00:00", "windows": []},
                },
            ],
        },
    )

    # Only `openai` samples again — `anthropic`'s stored `sampled_at` must not move.
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 3,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {"slug": "openai", "sampled_at": "2026-08-01T12:10:00+00:00", "windows": []},
                }
            ],
        },
    )

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    subscriptions = {s["slug"]: s for s in view["subscriptions"]}
    assert subscriptions["anthropic"]["sampled_at"] == "2026-08-01T12:00:00+00:00"
    assert subscriptions["openai"]["sampled_at"] == "2026-08-01T12:10:00+00:00"


def test_a_subscription_with_no_reported_sample_has_no_entry(client: TestClient) -> None:
    """``subscriptions`` holds one entry per slug that has actually reported a sample; a
    declared-but-unreported slug is simply absent, not a blank entry. The stale-sibling
    claim needs a staleness gate the mock applies none of — proven at the real hub instead."""
    client.post("/api/fleet/runners", json={"runner_id": "r1", "workspace_id": "ws"})
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 1,
                    "kind": "external_subscription_usage.sampled",
                    "payload": {"slug": "anthropic", "sampled_at": "2026-08-01T12:00:00+00:00", "windows": []},
                }
            ],
        },
    )

    view: _UsageView = client.get("/api/fleet/runners/r1").json()
    assert [s["slug"] for s in view["subscriptions"]] == ["anthropic"]


def test_events_known_kind_on_an_unknown_chunk_is_still_applied(client: TestClient) -> None:
    """The batched ``_apply`` carries no chunk-existence check on the real hub — a known
    kind naming a chunk the mock doesn't hold still lands as applied and the mark
    advances; the mutation is just a no-op."""
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": "unknown", "epoch": 1}},
            ],
        },
    )
    body: _FactAck = ack.json()
    assert body["applied"] == [1]
    assert body["rejected"] == []
    assert body["high_water"] == 1


def test_events_unknown_kind_lands_in_rejected(client: TestClient) -> None:
    ack = client.post(
        "/api/fleet/events", json={"runner_id": "r1", "facts": [{"seq": 1, "kind": "made.up", "payload": {}}]}
    )
    assert ack.status_code == 200
    body: _FactAck = ack.json()
    assert body["applied"] == []
    assert body["rejected"] == [1]
    assert body["already_applied"] == []
    assert body["high_water"] == 0  # the mark does not advance past a rejected seq


def test_events_already_applied_idempotency_on_a_replayed_seq(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    first = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": 1}}],
        },
    )
    first_body: _FactAck = first.json()
    assert first_body["applied"] == [1]
    replayed = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": 99}}],
        },
    )
    replay_body: _FactAck = replayed.json()
    assert replay_body["already_applied"] == [1]
    assert replay_body["applied"] == []
    # the replayed epoch is discarded, not re-applied — the fence stays at 1.
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["latest_epoch"] == 1


# --- transcript segments ---------------------------------------


def _transcript_record(
    chunk_id: str, *, seq: int, turn_range_start: int = 0, turn_range_end: int = 0, **overrides: object
) -> dict[str, object]:
    record: dict[str, object] = {
        "seq": seq,
        "segment_id": "sg_1",
        "chunk_id": chunk_id,
        "node_id": "build",
        "epoch": 1,
        "spawn_generation": 1,
        "turn_range_start": turn_range_start,
        "turn_range_end": turn_range_end,
        "final": False,
        "normalizer_version": "v1",
        "harness_version": "claude-code-1.0",
        "turns": [
            {
                "index": turn_range_start,
                "kind": "asst",
                "timestamp": None,
                "text": "hi",
                "tool": None,
                "thinking_redacted": False,
                "sidechain": None,
                "truncated": False,
            }
        ],
    }
    record.update(overrides)
    return record


def _turn_with_text(text: str, *, index: int = 0) -> dict[str, object]:
    """A full, validation-passing turn (every field is now required)
    carrying just the given oversized ``text``, for cap tests that don't care about
    turn shape."""
    return {
        "index": index,
        "kind": "asst",
        "timestamp": None,
        "text": text,
        "tool": None,
        "thinking_redacted": False,
        "sidechain": None,
        "truncated": False,
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_retired_current_token_fleet_gate_and_claim(legacy: bool) -> None:
    app = create_app()
    client = TestClient(app)
    runner = client.post("/api/runners", json={"name": "owner"}).json()
    runner_id = runner["runner_id"]
    headers = {"Authorization": f"Bearer {runner['token']}"}
    chunk = client.post("/_seed/chunk", json=_SPEC).json()["chunk_id"]
    path = f"/api/fleet/chunks/{chunk}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    record = _transcript_record(chunk, seq=1)
    assert client.post("/api/fleet/transcripts", headers=headers, json={"records": [record]}).json()["applied"] == [1]
    before = client.get(path, headers=headers, params=params).json()
    row = app.state.service._state.get_runner(runner_id)
    assert row is not None
    row.retired_at = datetime.now(UTC)
    assert app.state.service._state.runner_for_token(runner["token"]) is row

    calls: list[tuple[str, str, dict[str, Any]]] = [
        ("GET", path, {"params": params}),
        ("POST", "/api/fleet/transcripts", {"json": {"records": [_transcript_record(chunk, seq=2)]}}),
        ("GET", "/api/fleet/queue/peek", {}),
    ]
    for method, url, kwargs in calls:
        if legacy:
            assert client.post("/_levers/legacy_auth_refusals", json={"remaining": 1}).status_code == 200
        response = client.request(method, url, headers=headers, **kwargs)
        assert response.status_code == 403
        assert response.json()["detail"] == f"runner {runner_id} is retired — fleet call refused; `reinstate` it first"
        if not legacy:
            assert response.json()["type"] == "urn:blizzard:problem:runner-retired"
        else:
            assert set(response.json()) == {"detail"}

    missing = client.post("/api/fleet/routes", headers=headers, json={"chunk_id": "missing"})
    assert missing.status_code == 404
    assert missing.json()["type"] == "urn:blizzard:problem:chunk-not-found"
    assert client.post("/_levers/pinned_graph_missing", json={"chunk_id": chunk, "remaining": 1}).status_code == 200
    graph_missing = client.post("/api/fleet/routes", headers=headers, json={"chunk_id": chunk})
    assert graph_missing.status_code == 500
    assert graph_missing.json()["type"] == "urn:blizzard:problem:pinned-graph-missing"

    if legacy:
        assert client.post("/_levers/legacy_claim_refusals", json={"remaining": 1}).status_code == 200
    claim = client.post("/api/fleet/routes", headers=headers, json={"chunk_id": chunk})
    assert claim.status_code == 403
    if legacy:
        assert claim.json()["runner_id"] == runner_id
    if not legacy:
        assert claim.json()["type"] == "urn:blizzard:problem:claim-runner-retired"
    else:
        assert "type" not in claim.json()
    row.retired_at = None
    assert client.get(path, headers=headers, params=params).json() == before
    assert client.post(
        "/api/fleet/transcripts", headers=headers, json={"records": [_transcript_record(chunk, seq=2)]}
    ).json()["applied"] == [2]


def test_normal_retirement_revokes_token_before_fleet_gate() -> None:
    client = TestClient(create_app())
    runner = client.post("/api/runners", json={"name": "owner"}).json()
    headers = {"Authorization": f"Bearer {runner['token']}"}
    assert client.post(f"/_seed/runners/{runner['runner_id']}/retire", json={}).status_code == 200
    calls: list[tuple[str, str, dict[str, Any]]] = [
        ("GET", "/api/fleet/queue/peek", {}),
        ("POST", "/api/fleet/transcripts", {"json": {"records": []}}),
        ("POST", "/api/fleet/routes", {"json": {"chunk_id": "missing"}}),
    ]
    for method, path, kwargs in calls:
        response = client.request(method, path, headers=headers, **kwargs)
        assert response.status_code == 401
        assert response.json()["type"] == "urn:blizzard:problem:authentication-revoked"
    assert client.get("/api/fleet/identity", headers=headers).json()["reason"] == "retired"


def test_transcripts_are_isolated_by_tenant_for_reads_fences_and_natural_keys() -> None:
    client = TestClient(create_app())
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    peer = client.post("/api/runners", json={"name": "peer"}).json()
    tenant = client.post("/_seed/tenants", json={"name": "other"}).json()["tenant_id"]
    foreign = client.post("/api/runners", headers={"X-Blizzard-Tenant": tenant}, json={"name": "foreign"}).json()

    def headers(runner: dict[str, str]) -> dict[str, str]:
        return {"Authorization": f"Bearer {runner['token']}"}

    chunk = client.post("/_seed/chunk", json=_SPEC).json()["chunk_id"]
    path = f"/api/fleet/chunks/{chunk}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    fact = {"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": chunk, "epoch": 1}}
    assert client.post("/api/fleet/events", headers=headers(owner), json={"facts": [fact]}).json()["applied"] == [1]
    record = _transcript_record(chunk, seq=1, turns=[_turn_with_text("owner")])
    assert client.post("/api/fleet/transcripts", headers=headers(owner), json={"records": [record]}).json()[
        "applied"
    ] == [1]
    before = client.get(path, headers=headers(owner), params=params).json()
    assert before["turns"][0]["text"] == "owner"
    assert client.get(path, headers=headers(peer), params=params).status_code == 403
    empty = client.get(path, headers=headers(foreign), params=params)
    assert empty.status_code == 200
    assert empty.json()["turns"] == []
    assert empty.json()["truncated"] is False

    # The other tenant's same natural key and lease coordinates are independent, including the fence.
    other_record = _transcript_record(chunk, seq=1, turns=[_turn_with_text("foreign")])
    ack = client.post("/api/fleet/transcripts", headers=headers(foreign), json={"records": [other_record]}).json()
    assert ack["applied"] == [1] and ack["refused"] == []
    assert client.get(path, headers=headers(foreign), params=params).json()["turns"][0]["text"] == "foreign"
    assert client.get(path, headers=headers(owner), params=params).json() == before
    assert client.post("/api/fleet/transcripts", headers=headers(foreign), json={"records": [other_record]}).json()[
        "already_applied"
    ] == [1]


def test_transcript_capped_key_does_not_cross_tenants() -> None:
    client = TestClient(create_app())
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    tenant = client.post("/_seed/tenants", json={"name": "other"}).json()["tenant_id"]
    foreign = client.post("/api/runners", headers={"X-Blizzard-Tenant": tenant}, json={"name": "foreign"}).json()
    owner_headers = {"Authorization": f"Bearer {owner['token']}"}
    foreign_headers = {"Authorization": f"Bearer {foreign['token']}"}
    record = _transcript_record("shared", seq=1, turns=[_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1))])
    assert client.post("/api/fleet/transcripts", headers=owner_headers, json={"records": [record]}).json()[
        "capped"
    ] == [1]
    path = "/api/fleet/chunks/shared/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    assert client.get(path, headers=owner_headers, params=params).json()["truncated"] is True
    assert client.get(path, headers=foreign_headers, params=params).json()["truncated"] is False
    record["turns"] = [_turn_with_text("small")]
    assert client.post("/api/fleet/transcripts", headers=foreign_headers, json={"records": [record]}).json()[
        "applied"
    ] == [1]
    assert client.get(path, headers=foreign_headers, params=params).json()["turns"][0]["text"] == "small"
    assert client.get(path, headers=owner_headers, params=params).json()["truncated"] is True


def test_transcript_chunk_budget_is_per_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from blizzard_mock.mock_hub.domain import service

    client = TestClient(create_app())
    owner = client.post("/api/runners", json={"name": "owner"}).json()
    tenant = client.post("/_seed/tenants", json={"name": "other"}).json()["tenant_id"]
    foreign = client.post("/api/runners", headers={"X-Blizzard-Tenant": tenant}, json={"name": "foreign"}).json()
    owner_headers = {"Authorization": f"Bearer {owner['token']}"}
    foreign_headers = {"Authorization": f"Bearer {foreign['token']}"}
    turns = [_turn_with_text("hello")]
    monkeypatch.setattr(service, "_TRANSCRIPT_CHUNK_BUDGET_MAX_BYTES", len(json.dumps(turns).encode()) + 1)
    first = _transcript_record("shared", seq=1, turns=turns)
    second = _transcript_record("shared", seq=2, segment_id="sg_2", turns=turns)
    assert client.post("/api/fleet/transcripts", headers=owner_headers, json={"records": [first]}).json()[
        "applied"
    ] == [1]
    assert client.post("/api/fleet/transcripts", headers=owner_headers, json={"records": [second]}).json()[
        "capped"
    ] == [2]
    assert client.post("/api/fleet/transcripts", headers=foreign_headers, json={"records": [first]}).json()[
        "applied"
    ] == [1]


def test_transcripts_rejects_a_turn_with_an_unrecognized_shape(client: TestClient) -> None:
    """``turns`` used to be a freeform ``list[dict]`` here — a real field
    rename on the wire (e.g. a turn's ``text`` renamed) would have shipped green through
    every `service-test` scenario, since nothing driving the mock ever validated turn
    shape. Now typed field-for-field against ``winter_fleet.wire.transcript_segment
    .TurnSegmentView`` (``bzh:wire-change-extends-mock``), an unrecognized required field
    (``input_shape`` missing from a ``tool``) 422s instead of silently passing through."""
    chunk_id = _seed(client)
    turn: dict[str, object] = {"index": 0, "kind": "tool", "tool": {"name": "Bash", "input": {}}}
    bad_record = _transcript_record(chunk_id, seq=1, turns=[turn])

    resp = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": [bad_record]})

    assert resp.status_code == 422


def test_transcripts_accepts_a_tool_call_missing_input_truncated(client: TestClient) -> None:
    """``input_truncated`` is the one deliberate default in
    ``ToolCallSegmentBody`` — mirroring the real hub's own ``ToolCallSegmentView``
    default. A record whose tool
    call omits it entirely must still 200, not 422 like a genuine field rename would."""
    chunk_id = _seed(client)
    turn: dict[str, object] = {
        "index": 0,
        "kind": "tool",
        "timestamp": None,
        "text": "",
        "tool": {
            "name": "Bash",
            "input": {},
            "input_unparsed": None,
            "input_shape": "object",
            "tool_use_id": "tool_1",
            "output": None,
            "output_truncated": False,
            # "input_truncated" deliberately omitted
        },
        "thinking_redacted": False,
        "sidechain": None,
        "truncated": False,
    }
    record = _transcript_record(chunk_id, seq=1, turns=[turn])

    resp = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": [record]})

    assert resp.status_code == 200, resp.text
    body: dict[str, object] = resp.json()
    assert body["applied"] == [1]


def test_transcripts_rejects_a_turn_renamed_at_the_top_level(client: TestClient) -> None:
    """The nested-``tool`` case above is caught by ``ToolCallSegmentBody``'s
    genuinely-required fields alone — every ``TurnSegmentBody`` field used to default,
    so a top-level rename (e.g. ``text``) validated here while the real hub 422s. Now
    every field mirrors ``TurnSegmentView``'s own required-ness."""
    chunk_id = _seed(client)
    renamed_turn = {
        "index": 0,
        "kind": "asst",
        "timestamp": None,
        "content": "hi",  # "text" renamed to "content" — every other required field present
        "tool": None,
        "thinking_redacted": False,
        "sidechain": None,
        "truncated": False,
    }
    bad_record = _transcript_record(chunk_id, seq=1, turns=[renamed_turn])

    resp = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": [bad_record]})

    assert resp.status_code == 422


def test_transcripts_rejects_a_record_field_renamed_around_the_turns(client: TestClient) -> None:
    """Tightening only the turn bodies leaves
    ``TranscriptSegmentRecordBody``'s own ``final``/``normalizer_version``/
    ``harness_version``/``turns`` defaulted, so a rename of one of THOSE still validates
    here while the real hub 422s — the same silent-drift hole one frame out."""
    chunk_id = _seed(client)
    bad_record = _transcript_record(chunk_id, seq=1)
    bad_record["normalizer_name"] = bad_record.pop("normalizer_version")  # renamed on the wire

    resp = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": [bad_record]})

    assert resp.status_code == 422


def test_transcripts_lands_records_on_its_own_lane(client: TestClient) -> None:
    """The transcript lane's high-water is independent of the fact lane's: a
    transcript push does not disturb a fact-lane seq already applied, and vice versa."""
    chunk_id = _seed(client)
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": 1}}],
        },
    )

    ack = client.post(
        "/api/fleet/transcripts", json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1)]}
    )
    assert ack.status_code == 200, ack.text
    body: _TranscriptAck = ack.json()
    assert body["applied"] == [1]
    assert body["high_water"] == 1
    assert body["capped"] == []


def test_transcripts_already_applied_idempotency_on_a_replayed_seq(client: TestClient) -> None:
    chunk_id = _seed(client)
    payload = {"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1)]}

    first = client.post("/api/fleet/transcripts", json=payload)
    first_body: _TranscriptAck = first.json()
    assert first_body["applied"] == [1]

    replayed = client.post("/api/fleet/transcripts", json=payload)
    replay_body: _TranscriptAck = replayed.json()
    assert replay_body["already_applied"] == [1]
    assert replay_body["applied"] == []


def test_transcripts_over_cap_record_is_capped_but_acked_and_the_mark_still_advances_past_it(
    client: TestClient,
) -> None:
    """Mirrors the real hub's ``TranscriptIngestService._apply``
    — an over-cap record is capped (never applied, never stored), but the
    high-water mark still advances past it, unlike an unseen seq. Without this, no mock
    or fake ever populates a transcript ack's ``capped`` list, so no tier can catch a
    regression in the runner drain's own cap-handling."""
    chunk_id = _seed(client)
    huge_turns = [_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1000))]

    first = client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1, turns=huge_turns)]},
    )
    first_body: _TranscriptAck = first.json()
    assert first_body["capped"] == [1]
    assert first_body["high_water"] == 1  # advances past a capped record too

    # A replay of the same now-behind-the-mark seq still reports its cap outcome, mirroring
    # the real hub's natural-key lookup on the already-applied path: a runner that
    # crashed in its own after-submit.before-ack window must still learn the record was
    # capped, or the segment-field/warning marking is permanently skipped on retry.
    replay = client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1, turns=huge_turns)]},
    )
    replay_body: _TranscriptAck = replay.json()
    assert replay_body["capped"] == [1]
    assert replay_body["already_applied"] == []

    # A LATER, in-cap record in the same batch as a cap still applies.
    ack = client.post(
        "/api/fleet/transcripts",
        json={
            "runner_id": "r1",
            "records": [
                _transcript_record(chunk_id, seq=2, turn_range_start=1, turn_range_end=1, turns=huge_turns),
                _transcript_record(chunk_id, seq=3, turn_range_start=2, turn_range_end=2),
            ],
        },
    )
    body: _TranscriptAck = ack.json()
    assert body["capped"] == [2]
    assert body["applied"] == [3]
    assert body["high_water"] == 3

    # An ordinary, never-capped seq replays as plain idempotency — the cap outcome above
    # is keyed on the record, not blanket-applied to everything behind the mark.
    clean_replay = client.post(
        "/api/fleet/transcripts",
        json={
            "runner_id": "r1",
            "records": [_transcript_record(chunk_id, seq=3, turn_range_start=2, turn_range_end=2)],
        },
    )
    clean_body: _TranscriptAck = clean_replay.json()
    assert clean_body["already_applied"] == [3]
    assert clean_body["capped"] == []


def test_transcripts_chunk_budget_cap_rejects_independently_of_the_record_cap(client: TestClient) -> None:
    """The chunk-budget cap is the second, independent cap: bytes accumulate per chunk, and a record that
    is well within the per-record cap can still be capped once the chunk's own 64 MB budget
    is spent — mirrors the real hub's ``_reject_reason`` checking both caps. Loops until the
    budget actually tips rather than hardcoding a record count against JSON-overhead math."""
    chunk_id = _seed(client)
    big_turns = [_turn_with_text("x" * (2 * 1024 * 1024))]  # under the per-record cap alone
    seq = 0
    capped_seq: int | None = None
    while capped_seq is None:
        seq += 1
        ack = client.post(
            "/api/fleet/transcripts",
            json={
                "runner_id": "r1",
                "records": [
                    _transcript_record(
                        chunk_id, seq=seq, turn_range_start=seq - 1, turn_range_end=seq - 1, turns=big_turns
                    )
                ],
            },
        )
        body: _TranscriptAck = ack.json()
        assert body["high_water"] == seq  # every record advances the mark, applied or capped
        if body["capped"]:
            capped_seq = seq
        else:
            assert body["applied"] == [seq]
    assert capped_seq <= 40  # sanity: the budget must actually bind within a handful of 2 MB records


def test_transcripts_a_capped_key_re_offered_and_accepted_stops_reporting_capped(client: TestClient) -> None:
    """The real hub's `update_to_accepted` clears a natural key's
    `rejected` state when it is re-offered and accepted — the mock's own decision tracking
    must not be add-only. A key capped once, then later re-offered under a fresh seq and
    accepted, must stop reporting `capped` on a later replay of the ORIGINAL seq too, not
    report it forever."""
    chunk_id = _seed(client)
    huge_turns = [_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1000))]

    first = client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1, turns=huge_turns)]},
    )
    first_body: _TranscriptAck = first.json()
    assert first_body["capped"] == [1]

    # The SAME natural key (segment_id="sg_1", turn_range_start=0), re-offered under a
    # fresh seq, now in-cap and accepted.
    reoffer = client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=2)]},
    )
    reoffer_body: _TranscriptAck = reoffer.json()
    assert reoffer_body["applied"] == [2]
    assert reoffer_body["capped"] == []

    # A lost-ack replay of the ORIGINAL (now behind-the-mark) seq must no longer report
    # `capped` — the key's own decision moved to accepted, not stuck at its first outcome.
    replay = client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1, turns=huge_turns)]},
    )
    replay_body: _TranscriptAck = replay.json()
    assert replay_body["capped"] == []
    assert replay_body["already_applied"] == [1]


def _turns_of_size(target_bytes: int) -> list[dict[str, object]]:
    """A single turn whose ``turns`` JSON encodes to exactly ``target_bytes`` — the exact
    quantity the mock's own chunk-budget accounting sums (``len(json.dumps(record.get(
    "turns", [])).encode("utf-8"))``)."""
    overhead = len(json.dumps([_turn_with_text("")]).encode("utf-8"))
    return [_turn_with_text("x" * (target_bytes - overhead))]


def test_transcripts_reapplying_an_accepted_key_under_a_fresh_seq_does_not_recredit_the_chunk_budget(
    client: TestClient,
) -> None:
    """The real hub's ``TranscriptIngestService._apply`` returns early,
    with no re-crediting, once a natural key is already ``"accepted"`` — a re-offer under a
    fresh seq must not double-count its bytes against the chunk budget. 31 records at
    exactly 2 MiB each leave exactly 2 MiB of the 64 MiB budget free; re-offering an
    already-accepted key under a new seq must not consume that headroom, or the following
    genuinely new 2 MiB record — which fits exactly — gets wrongly capped."""
    chunk_id = _seed(client)
    two_mib = 2 * 1024 * 1024
    seq = 0
    for turn_range_start in range(31):
        seq += 1
        ack = client.post(
            "/api/fleet/transcripts",
            json={
                "runner_id": "r1",
                "records": [
                    _transcript_record(
                        chunk_id,
                        seq=seq,
                        turn_range_start=turn_range_start,
                        turn_range_end=turn_range_start,
                        turns=_turns_of_size(two_mib),
                    )
                ],
            },
        )
        body: _TranscriptAck = ack.json()
        assert body["applied"] == [seq], ack.text

    # Re-offer the FIRST accepted key (turn_range_start=0) under a fresh seq — must apply
    # with no re-adjudication and no re-crediting.
    seq += 1
    replay = client.post(
        "/api/fleet/transcripts",
        json={
            "runner_id": "r1",
            "records": [
                _transcript_record(
                    chunk_id, seq=seq, turn_range_start=0, turn_range_end=0, turns=_turns_of_size(two_mib)
                )
            ],
        },
    )
    replay_body: _TranscriptAck = replay.json()
    assert replay_body["applied"] == [seq]

    # The remaining 2 MiB of headroom is still free — a genuinely new key fits exactly,
    # which it would not if the replay above had re-credited its own 2 MiB a second time.
    seq += 1
    fresh = client.post(
        "/api/fleet/transcripts",
        json={
            "runner_id": "r1",
            "records": [
                _transcript_record(
                    chunk_id, seq=seq, turn_range_start=31, turn_range_end=31, turns=_turns_of_size(two_mib)
                )
            ],
        },
    )
    fresh_body: _TranscriptAck = fresh.json()
    assert fresh_body["applied"] == [seq]
    assert fresh_body["capped"] == []


# --- lease-transcript read --------------------------------------


def test_capped_transcript_establishes_read_ownership(client: TestClient) -> None:
    chunk_id = _seed(client)
    record = _transcript_record(chunk_id, seq=1, turns=[_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1))])
    assert client.post("/api/fleet/transcripts", json={"records": [record]}).json()["capped"] == [1]
    other = _bearer(_add(client)["token"])
    path = f"/api/fleet/chunks/{chunk_id}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    own = client.get(path, params=params)
    assert own.status_code == 200
    assert own.json()["turns"] == []
    assert own.json()["truncated"] is True
    modern = client.get(path, params=params, headers=other)
    assert modern.status_code == 403
    assert modern.headers["content-type"] == "application/problem+json"
    assert modern.json()["type"] == "urn:blizzard:problem:lease-ownership"
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = client.get(path, params=params, headers=other)
    assert legacy.status_code == 403
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"detail": modern.json()["detail"]}
    empty = client.get(path, params={"node_id": "other", "epoch": 1}, headers=other)
    assert empty.status_code == 200
    assert empty.json()["turns"] == []
    assert empty.json()["truncated"] is False


@pytest.mark.parametrize("accepted", [False, True])
def test_re_adjudicated_transcript_moves_record_ownership(client: TestClient, accepted: bool) -> None:
    chunk_id = _seed(client)
    huge = [_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1))]
    original = _transcript_record(chunk_id, seq=1, turns=huge)
    assert client.post("/api/fleet/transcripts", json={"records": [original]}).json()["capped"] == [1]
    # A separate record keeps the original lease owned when the first key moves.
    second = _transcript_record(chunk_id, seq=2, segment_id="sg_2", turns=huge)
    assert client.post("/api/fleet/transcripts", json={"records": [second]}).json()["capped"] == [2]
    moved = _transcript_record(chunk_id, seq=3, node_id="review", turns=None if accepted else huge)
    if accepted:
        moved["turns"] = [_turn_with_text("moved")]
    ack = client.post("/api/fleet/transcripts", json={"records": [moved]}).json()
    assert ack["applied" if accepted else "capped"] == [3]
    other = _bearer(_add(client)["token"])
    path = f"/api/fleet/chunks/{chunk_id}/transcript-segments"
    assert client.get(path, params={"node_id": "build", "epoch": 1}).json()["truncated"] is True
    assert client.get(path, params={"node_id": "review", "epoch": 1}).json()["truncated"] is (not accepted)
    for node in ("build", "review"):
        assert client.get(path, params={"node_id": node, "epoch": 1}, headers=other).status_code == 403
    # Moving the remaining key removes ownership of the old lease.
    second["seq"] = 4
    second["node_id"] = "review"
    assert client.post("/api/fleet/transcripts", json={"records": [second]}).json()["capped"] == [4]
    assert client.get(path, params={"node_id": "build", "epoch": 1}, headers=other).status_code == 200
    assert client.get(path, params={"node_id": "build", "epoch": 1}).json()["truncated"] is False
    assert client.get(path, params={"node_id": "review", "epoch": 1}).json()["truncated"] is True


def test_lease_transcript_truncation_re_adjudication_and_supersession(client: TestClient) -> None:
    chunk_id = _seed(client)
    path = f"/api/fleet/chunks/{chunk_id}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    huge = [_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1))]

    def read() -> dict[str, object]:
        return cast(dict[str, object], client.get(path, params=params).json())

    def push(record: dict[str, object]) -> dict[str, object]:
        return cast(dict[str, object], client.post("/api/fleet/transcripts", json={"records": [record]}).json())

    assert push(_transcript_record(chunk_id, seq=1, turns=huge))["capped"] == [1]
    assert read()["truncated"] is True
    assert push(_transcript_record(chunk_id, seq=2, record_truncated=True))["applied"] == [2]
    assert read()["truncated"] is True
    # Accepted keys do not re-adjudicate even when re-offered without the declaration.
    assert push(_transcript_record(chunk_id, seq=3))["applied"] == [3]
    assert read()["truncated"] is True
    assert push(_transcript_record(chunk_id, seq=4, segment_id="sg_2", supersedes="sg_1"))["applied"] == [4]
    assert read()["truncated"] is False
    assert [turn["text"] for turn in cast(list[dict[str, object]], read()["turns"])] == ["hi"]


def test_lease_transcript_accepted_reoffer_clears_capped_truncation(client: TestClient) -> None:
    chunk_id = _seed(client)
    path = f"/api/fleet/chunks/{chunk_id}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    huge = [_turn_with_text("x" * (TRANSCRIPT_RECORD_MAX_BYTES + 1))]
    assert client.post(
        "/api/fleet/transcripts", json={"records": [_transcript_record(chunk_id, seq=1, turns=huge)]}
    ).json()["capped"] == [1]
    assert client.get(path, params=params).json()["truncated"] is True
    assert client.post("/api/fleet/transcripts", json={"records": [_transcript_record(chunk_id, seq=2)]}).json()[
        "applied"
    ] == [2]
    view = client.get(path, params=params).json()
    assert view["truncated"] is False
    assert [turn["text"] for turn in view["turns"]] == ["hi"]


def test_lease_transcript_foreign_reader_modern_and_legacy(client: TestClient) -> None:
    chunk_id = _seed(client)
    pushed = client.post(
        "/api/fleet/transcripts",
        json={"records": [_transcript_record(chunk_id, seq=1, turn_range_start=0, turn_range_end=0)]},
    )
    assert pushed.json()["applied"] == [1]
    other = _add(client)
    headers = _bearer(other["token"])
    path = f"/api/fleet/chunks/{chunk_id}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    before = client.get(path, params=params)
    assert before.status_code == 200
    assert before.json()["turns"][0]["text"] == "hi"
    modern = client.get(path, params=params, headers=headers)
    assert modern.status_code == 403
    assert modern.headers["content-type"] == "application/problem+json"
    assert modern.json() == {
        "type": "urn:blizzard:problem:lease-ownership",
        "title": "Lease ownership refused",
        "detail": "lease segments belong to another runner",
        "instance": path,
        "status": 403,
    }
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = client.get(path, params=params, headers=headers)
    assert legacy.status_code == 403
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"detail": modern.json()["detail"]}
    assert client.get(path, params={"node_id": "other", "epoch": 1}, headers=headers).status_code == 200
    assert client.get(path, params=params, headers=headers).json() == modern.json()
    assert client.get(path, params=params).json() == before.json()


def test_lease_transcript_anonymous_refusal_modern_and_legacy(client: TestClient) -> None:
    chunk_id = _seed(client)
    path = f"/api/fleet/chunks/{chunk_id}/transcript-segments"
    params = {"node_id": "build", "epoch": 1}
    anonymous = TestClient(client.app)
    modern = anonymous.get(path, params=params)
    assert modern.status_code == 401
    assert modern.headers["content-type"] == "application/problem+json"
    assert modern.json()["type"] == "urn:blizzard:problem:authentication-required"
    assert modern.json()["instance"] == path
    client.post("/_levers/legacy_auth_refusals", json={"remaining": 1})
    legacy = anonymous.get(path, params=params)
    assert legacy.status_code == 401
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"detail": modern.json()["detail"]}
    assert anonymous.get(path, params=params).json() == modern.json()


def test_lease_transcript_read_serves_a_leases_retained_segments(client: TestClient) -> None:
    chunk_id = _seed(client)
    ack = client.post(
        "/api/fleet/transcripts",
        json={
            "runner_id": "r1",
            "records": [_transcript_record(chunk_id, seq=1, turn_range_start=0, turn_range_end=0)],
        },
    )
    assert ack.status_code == 200, ack.text

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert body["chunk_id"] == chunk_id
    assert body["node_id"] == "build"
    assert body["epoch"] == 1
    assert [t["text"] for t in body["turns"]] == ["hi"]


def test_lease_transcript_read_spans_every_ingested_record_in_seq_order(client: TestClient) -> None:
    """Submitted **reversed** relative to seq, so a pass actually pins 'sorts by seq'
    rather than merely 'preserves arrival order' (indistinguishable on an already-sorted
    input)."""
    chunk_id = _seed(client)
    first = _transcript_record(chunk_id, seq=1, turn_range_start=0, turn_range_end=0)
    second = _transcript_record(chunk_id, seq=2, turn_range_start=1, turn_range_end=1)
    second["turns"] = [_turn_with_text("second", index=1)]
    second["final"] = True
    ack = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": [second, first]})
    assert ack.status_code == 200, ack.text

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert [t["text"] for t in body["turns"]] == ["hi", "second"]
    # Renumbered across the whole read, like the real route: a segment's own index is
    # generation-local, so a lease's concatenation would otherwise restart it mid-list.
    assert [t["index"] for t in body["turns"]] == [0, 1]
    assert body["truncated"] is False


def test_lease_transcript_read_does_not_cross_node_ids(client: TestClient) -> None:
    """An epoch-crossing case already existed; a node_id-crossing one didn't."""
    chunk_id = _seed(client)
    client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1, node_id="build")]},
    )

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "review", "epoch": 1})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert body["turns"] == []


def test_lease_transcript_read_does_not_cross_chunk_ids(client: TestClient) -> None:
    """Nor a chunk_id-crossing one."""
    chunk_id = _seed(client)
    other_chunk_id = _seed(client)
    client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1)]},
    )

    resp = client.get(
        f"/api/fleet/chunks/{other_chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1}
    )

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert body["turns"] == []


def test_a_record_re_offered_under_a_fresh_seq_replaces_not_duplicates(client: TestClient) -> None:
    """The real hub dedupes on the natural key ``(segment_id, turn_range_start)``
    regardless of the offered ``seq`` — a re-offer (e.g. after an ack the runner
    missed) must not double the retained turns."""
    chunk_id = _seed(client)
    client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1, turn_range_start=0)]},
    )
    client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=99, turn_range_start=0)]},
    )

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert [t["text"] for t in body["turns"]] == ["hi"]


def test_lease_transcript_read_orders_by_spawn_generation_segment_id_turn_range_not_arrival(
    client: TestClient,
) -> None:
    """The real store's ``records_for_lease`` orders by ``(spawn_generation, segment_id,
    turn_range_start)`` — not by ingest/seq order, which a fixture whose seq happens to
    rise alongside its natural key cannot distinguish from a plain-arrival-order
    read-back. Two segments arrive in an order where seq and segment_id diverge: ``sg_b``
    first (lower seq), ``sg_a`` second (higher seq) — the read-back must still put
    ``sg_a`` first, matching the real store's key, not the arrival order."""
    chunk_id = _seed(client)
    client.post(
        "/api/fleet/transcripts",
        json={
            "runner_id": "r1",
            "records": [_transcript_record(chunk_id, seq=1, segment_id="sg_b", turn_range_start=0)],
        },
    )
    second = _transcript_record(chunk_id, seq=2, segment_id="sg_a", turn_range_start=0)
    second["turns"] = [_turn_with_text("from-sg-a")]
    ack = client.post("/api/fleet/transcripts", json={"runner_id": "r1", "records": [second]})
    assert ack.status_code == 200, ack.text

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert [t["text"] for t in body["turns"]] == ["from-sg-a", "hi"]


def test_lease_transcript_read_is_empty_for_a_lease_with_no_retained_segments(client: TestClient) -> None:
    chunk_id = _seed(client)

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert body["turns"] == []


def test_lease_transcript_read_does_not_cross_epochs(client: TestClient) -> None:
    chunk_id = _seed(client)
    client.post(
        "/api/fleet/transcripts",
        json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1)]},
    )

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 2})

    assert resp.status_code == 200, resp.text
    body: _LeaseTranscript = resp.json()
    assert body["turns"] == []


# --- test-control answer route ------------------------------------------------


def test_seed_answer_makes_the_question_poll_return_answered(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": 2,
                    "kind": "question.asked",
                    "payload": {
                        "question_id": "q1",
                        "chunk_id": chunk_id,
                        "epoch": 1,
                        "question": "merge?",
                        "asked_at": "2026-07-13T00:00:00+00:00",
                    },
                }
            ],
        },
    )
    resp = client.post("/_seed/answer", json={"question_id": "q1", "answer": "yes", "answered_by": "ops"})
    assert resp.status_code == 200
    answer: dict[str, object] = resp.json()
    assert answer == {"answered": True, "question_id": "q1"}

    polled: dict[str, object] = client.get("/api/fleet/questions/q1").json()
    assert polled["answered"] is True
    assert polled["answer"] == "yes"
    assert polled["answered_by"] == "ops"
    assert polled["answered_at"] is not None


def test_seed_answer_404s_on_unknown_question(client: TestClient) -> None:
    resp = client.post("/_seed/answer", json={"question_id": "unknown", "answer": "yes"})
    assert resp.status_code == 404


# --- test-control stop route ---------------------------------------------------


def test_seed_stop_reports_stopped_with_no_route_and_the_graph_still_readable(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)

    resp = client.post("/_seed/stop", json={"chunk_id": chunk_id})
    assert resp.status_code == 200
    stopped: dict[str, object] = resp.json()
    assert stopped == {"stopped": True, "chunk_id": chunk_id}

    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["status"] == "stopped"
    assert detail["route"] is None
    assert detail["current_node_id"] == "build"
    assert detail["work_refs"] == [{"source": "o-r", "ref": "1"}]


def test_seed_stop_404s_on_unknown_chunk(client: TestClient) -> None:
    resp = client.post("/_seed/stop", json={"chunk_id": "unknown"})
    assert resp.status_code == 404


def test_seed_stop_leaves_levers_unchanged(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    before: dict[str, object] = client.get("/_levers").json()

    client.post("/_seed/stop", json={"chunk_id": chunk_id})

    after: dict[str, object] = client.get("/_levers").json()
    assert after == before


# --- the session declaration on the envelope -------------
#
# `bzh:wire-change-extends-mock`: the mock's `NodeConfig` mirrors the real hub's, so a
# real runner deserializes its replies unchanged. It never picked up `session_source`
# when #115 landed, so it could not drive a targeted-resume envelope at all — cleared
# here alongside #144's declaration fields.


_SESSION_SPEC = {
    "entry": "build",
    "nodes": {
        "build": {
            "executor": "runner",
            "prompt": "b",
            "judgement_prompt": "j",
            "session": "fresh",
            "session_source": "code",
            "session_name": "code",
            "session_model": ["blizzard:basic", "gpt-5.3-codex"],
            "session_effort": "medium",
            "session_harnesses": ["claude", "codex"],
            "session_compaction_window": "100000",
            "session_rotate": {"max_context_tokens": 120000, "max_invocations": 30},
            "choices": [{"name": "pass", "description": "p", "to": "review"}],
        },
        "review": {
            "executor": "runner",
            "prompt": "r",
            "judgement_prompt": "j",
            "session": "resume",
            "session_source": "code",
            "session_name": "code",
            "session_model": ["blizzard:basic"],
            "choices": [{"name": "pass", "description": "p", "to": "done"}],
        },
    },
    "work_refs": [{"source": "o-r", "ref": "1"}],
}


def test_a_seeded_session_declaration_rides_the_claim_envelope(client: TestClient) -> None:
    resp = client.post("/_seed/chunk", json=_SESSION_SPEC)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]

    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert claim.status_code == 201, claim.text
    claimed: _FlexibleClaim = claim.json()
    node = claimed["envelope"]["node"]
    assert node["session"] == "fresh"
    assert node["session_source"] == "code"
    assert node["session_name"] == "code"
    assert node["session_model"] == ["blizzard:basic", "gpt-5.3-codex"]
    assert node["session_effort"] == "medium"
    assert node["session_harnesses"] == ["claude", "codex"]
    assert node["session_compaction_window"] == "100000"
    assert node["session_rotate"] == {
        "max_context_tokens": 120000,
        "max_transcript_bytes": None,
        "max_invocations": 30,
    }


def test_the_declaration_rides_the_next_envelope_and_the_idempotent_re_read(client: TestClient) -> None:
    resp = client.post("/_seed/chunk", json=_SESSION_SPEC)
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]
    _claim_and_fence(client, chunk_id)

    step = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )

    stepped: _FlexibleCompletion = step.json()
    node = stepped["next_envelope"]["node"]
    assert (node["node_name"], node["session"], node["session_name"]) == ("review", "resume", "code")
    assert node["session_rotate"] is None  # `review` declares no bounds

    re_read: _FlexibleEnvelope = client.get(f"/api/fleet/chunks/{chunk_id}/envelope").json()
    assert re_read["node"]["session_name"] == "code"


@pytest.mark.parametrize(
    ("build", "review", "defaults", "expected_build", "expected_review"),
    [
        (["codex", "claude"], [], ["claude"], ["codex", "claude"], ["claude"]),
        ([], ["claude"], ["claude", "codex"], ["claude", "codex"], ["claude"]),
        ([], ["claude"], [], [], ["claude"]),
    ],
)
def test_effective_harnesses_ride_each_envelope(
    client: TestClient,
    build: list[str],
    review: list[str],
    defaults: list[str],
    expected_build: list[str],
    expected_review: list[str],
) -> None:
    spec = {
        "entry": "build",
        "default_harnesses": defaults,
        "nodes": {
            "build": {
                "executor": "runner",
                "session_harnesses": build,
                "choices": [{"name": "pass", "to": "review"}],
            },
            "review": {"executor": "runner", "session_harnesses": review},
        },
    }
    seed = client.post("/_seed/chunk", json=spec)
    assert seed.status_code == 201, seed.text
    seeded: _SeedResponse = seed.json()
    chunk_id = seeded["chunk_id"]
    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert claim.status_code == 201, claim.text
    claimed: _FlexibleClaim = claim.json()
    assert claimed["envelope"]["node"]["session_harnesses"] == expected_build

    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 1, "kind": "lease.minted", "payload": {"chunk_id": chunk_id, "epoch": 1}}],
        },
    )
    assert ack.status_code == 200
    step = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"choice": "pass", "epoch": 1, "runner_id": "r1", "from_node_id": "build"},
    )
    assert step.status_code == 200, step.text
    stepped: _FlexibleCompletion = step.json()
    assert stepped["next_envelope"]["node"]["session_harnesses"] == expected_review
    re_read: _FlexibleEnvelope = client.get(f"/api/fleet/chunks/{chunk_id}/envelope").json()
    assert re_read["node"]["session_harnesses"] == expected_review
    chunk = _service(client).state.get_chunk(chunk_id)
    assert chunk is not None
    assert chunk.nodes["build"].session_harnesses == build
    assert chunk.nodes["review"].session_harnesses == review
    assert chunk.default_harnesses == defaults


@pytest.mark.parametrize(
    ("explicit", "expected"),
    [([], ["blizzard:frontier"]), (["native-model"], ["native-model"])],
    ids=["chunk-default", "node-precedence"],
)
def test_effective_model_rides_envelope_with_inherited_harnesses(
    client: TestClient, explicit: list[str], expected: list[str]
) -> None:
    seed = client.post(
        "/_seed/chunk",
        json={
            "entry": "build",
            "default_harnesses": ["h1", "h2"],
            "default_model": ["blizzard:frontier"],
            "nodes": {"build": {"executor": "runner", "session_model": explicit}},
        },
    )
    assert seed.status_code == 201, seed.text
    chunk_id = seed.json()["chunk_id"]
    _register_with_capabilities(
        client, [{"harness_id": "h2", "tiers": ["blizzard:frontier"], "supported_models": ["native-model"]}]
    )
    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert claim.status_code == 201, claim.text
    node = claim.json()["envelope"]["node"]
    assert node["session_harnesses"] == ["h1", "h2"]
    assert node["session_model"] == expected
    assert client.get(f"/api/fleet/chunks/{chunk_id}/envelope").json()["node"]["session_model"] == expected


def test_a_seeded_time_limit_rides_the_claim_envelope(client: TestClient) -> None:
    spec: dict[str, Any] = json.loads(json.dumps(_SESSION_SPEC))
    spec["nodes"]["build"]["time_limit_seconds"] = 1800
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()

    claim = _claim(client, {"chunk_id": seeded["chunk_id"], "runner_id": "r1"})

    assert claim.status_code == 201, claim.text
    assert claim.json()["envelope"]["node"]["time_limit_seconds"] == 1800


def test_a_seeded_node_that_acts_on_the_hub_says_so_in_the_claim_envelope(client: TestClient) -> None:
    spec: dict[str, Any] = json.loads(json.dumps(_SESSION_SPEC))
    spec["nodes"]["build"]["acts_on_hub"] = True
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()

    claim = _claim(client, {"chunk_id": seeded["chunk_id"], "runner_id": "r1"})

    assert claim.status_code == 201, claim.text
    assert claim.json()["envelope"]["node"]["acts_on_hub"] is True


def test_a_node_declaring_no_session_carries_the_pre_144_shape(client: TestClient) -> None:
    # Every scenario written before #144 — no pool, no preference, nothing bounded.
    chunk_id = _seed(client)

    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    claimed: _FlexibleClaim = claim.json()
    node = claimed["envelope"]["node"]
    assert node["session_source"] is None
    assert node["session_name"] is None
    assert node["session_model"] == []
    assert node["session_effort"] is None
    assert node["session_harnesses"] == []
    assert node["session_compaction_window"] is None
    assert node["session_rotate"] is None
    assert node["time_limit_seconds"] is None
    assert node["acts_on_hub"] is False


# --- graph-scoped artifacts --------------------------------------------------


def test_seeded_graph_artifacts_ride_the_claim_envelope(client: TestClient) -> None:
    spec = dict(_SPEC)
    spec["graph_artifacts"] = [
        {"name": "runbook", "kind": "asset", "content": "how to ship it"},
        {"name": "docket", "content": "the work item text"},
    ]
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]

    claim = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    # Authored order, so a silent sort flips these; "runbook" seeds its kind explicitly
    # while "docket" leans on the default, so both spellings have to reach the envelope.
    claimed: _FlexibleClaim = claim.json()
    assert claimed["envelope"]["graph_artifacts"] == [
        {"name": "runbook", "kind": "asset", "content": "how to ship it"},
        {"name": "docket", "kind": "asset", "content": "the work item text"},
    ]


# --- system artifacts (ArtifactScope.SYSTEM, global) -------------------------


def test_system_artifacts_start_empty(client: TestClient) -> None:
    resp = client.get("/api/fleet/system-artifacts")
    assert resp.status_code == 200, resp.text
    body: list[dict[str, object]] = resp.json()
    assert body == []


def test_seeded_system_artifact_is_readable_by_list_and_by_name(client: TestClient) -> None:
    seeded = client.post("/_seed/system-artifacts", json={"name": "garden/finding-format", "content": "the format"})
    assert seeded.status_code == 201, seeded.text
    seed_body: dict[str, object] = seeded.json()
    assert seed_body == {"name": "garden/finding-format"}

    listed = client.get("/api/fleet/system-artifacts")
    assert listed.status_code == 200, listed.text
    list_body: list[dict[str, object]] = listed.json()
    assert list_body == [{"name": "garden/finding-format", "content": "the format"}]

    fetched = client.get("/api/fleet/system-artifacts/garden/finding-format")
    assert fetched.status_code == 200, fetched.text
    fetched_body: dict[str, object] = fetched.json()
    assert fetched_body == {"name": "garden/finding-format", "content": "the format"}


def test_get_system_artifact_404s_for_an_unpublished_name(client: TestClient) -> None:
    resp = client.get("/api/fleet/system-artifacts/garden/ghost")
    assert resp.status_code == 404
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json() == {
        "type": "urn:blizzard:problem:system-artifact-not-found",
        "title": "System artifact not found",
        "detail": "no system artifact 'garden/ghost'",
        "instance": "/api/fleet/system-artifacts/garden/ghost",
        "status": 404,
    }


def test_read_refusal_legacy_lever_expires_only_on_refusal(client: TestClient) -> None:
    chunk = _seed(client)
    client.post("/_levers/legacy_read_refusals", json={"remaining": 2})
    assert client.get("/api/fleet/scopes", params={"chunk_id": chunk}).status_code == 200
    assert client.get("/api/fleet/system-artifacts").status_code == 200
    for path, params, detail in [
        ("/api/fleet/scopes", {"chunk_id": "missing"}, "unknown chunk missing"),
        ("/api/fleet/system-artifacts/a/b", {}, "no system artifact 'a/b'"),
    ]:
        response = client.get(path, params=params)
        assert response.status_code == 404
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"detail": detail}
    assert client.get("/api/fleet/system-artifacts/a/b").headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize("suffix", ["", "/work-items"])
def test_chunk_read_refusals_support_modern_and_legacy_bodies(client: TestClient, suffix: str) -> None:
    path = f"/api/fleet/chunks/missing{suffix}"
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "urn:blizzard:problem:chunk-not-found",
        "title": "Chunk not found",
        "detail": "unknown chunk missing",
        "instance": path,
        "status": 404,
    }
    client.post("/_levers/legacy_read_refusals", json={"remaining": 1})
    response = client.get(path)
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": "unknown chunk missing"}


def test_seeding_the_same_name_twice_replaces_it(client: TestClient) -> None:
    client.post("/_seed/system-artifacts", json={"name": "docket", "content": "first"})
    client.post("/_seed/system-artifacts", json={"name": "docket", "content": "second"})

    resp = client.get("/api/fleet/system-artifacts/docket")
    body: dict[str, object] = resp.json()
    assert body["content"] == "second"


def test_reset_clears_seeded_system_artifacts(client: TestClient) -> None:
    client.post("/_seed/system-artifacts", json={"name": "docket", "content": "text"})
    assert client.post("/_seed/reset").status_code == 200

    resp = client.get("/api/fleet/system-artifacts")
    body: list[dict[str, object]] = resp.json()
    assert body == []


# --- scopes (global vocabulary) ------------------------------


def test_scopes_start_empty(client: TestClient) -> None:
    resp = client.get("/api/fleet/scopes")
    assert resp.status_code == 200, resp.text
    body: list[dict[str, object]] = resp.json()
    assert body == []


def test_scopes_unknown_chunk_problem(client: TestClient) -> None:
    resp = client.get("/api/fleet/scopes", params={"chunk_id": "missing"})
    assert resp.status_code == 404
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json() == {
        "type": "urn:blizzard:problem:chunk-not-found",
        "title": "Chunk not found",
        "detail": "unknown chunk missing",
        "instance": "/api/fleet/scopes",
        "status": 404,
    }


def test_seeded_scope_is_readable_by_the_fleet_route(client: TestClient) -> None:
    seeded = client.post("/_seed/scopes", json={"slug": "blizzard", "description": "the platform"})
    assert seeded.status_code == 201, seeded.text
    seed_body: dict[str, object] = seeded.json()
    assert seed_body == {"slug": "blizzard"}

    listed = client.get("/api/fleet/scopes")
    assert listed.status_code == 200, listed.text
    list_body: list[dict[str, object]] = listed.json()
    assert len(list_body) == 1
    row = list_body[0]
    assert row["slug"] == "blizzard"
    assert row["description"] == "the platform"
    assert row["retired"] is False


def test_a_retired_scope_is_seedable_directly(client: TestClient) -> None:
    client.post("/_seed/scopes", json={"slug": "gone", "retired": True})

    resp = client.get("/api/fleet/scopes")
    body: list[dict[str, object]] = resp.json()
    assert body[0]["retired"] is True


def test_seeding_the_same_slug_twice_replaces_it(client: TestClient) -> None:
    client.post("/_seed/scopes", json={"slug": "blizzard", "description": "first"})
    client.post("/_seed/scopes", json={"slug": "blizzard", "description": "second"})

    resp = client.get("/api/fleet/scopes")
    body: list[dict[str, object]] = resp.json()
    assert len(body) == 1
    assert body[0]["description"] == "second"


def test_reset_clears_seeded_scopes(client: TestClient) -> None:
    client.post("/_seed/scopes", json={"slug": "blizzard"})
    assert client.post("/_seed/reset").status_code == 200

    resp = client.get("/api/fleet/scopes")
    body: list[dict[str, object]] = resp.json()
    assert body == []


# --- garden findings (worker-scoped bucket read) ------------------------------


def _garden_spec(
    *, garden_run: dict[str, object] | None, garden_findings: list[dict[str, object]] | None = None
) -> dict[str, object]:
    spec: dict[str, object] = dict(_SPEC)
    if garden_run is not None:
        spec["garden_run"] = garden_run
    if garden_findings is not None:
        spec["garden_findings"] = garden_findings
    return spec


def test_garden_findings_reads_the_seeded_live_bucket(client: TestClient) -> None:
    spec = _garden_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_findings=[
            {"finding_id": "fin_1", "class": "stale-docstring", "locus": "a.py:1", "summary": "s"},
        ],
    )
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]

    findings = client.get(f"/api/fleet/chunks/{chunk_id}/garden/findings")
    assert findings.status_code == 200, findings.text
    body: list[dict[str, object]] = findings.json()
    assert body == [
        {
            "finding_id": "fin_1",
            "routine_name": "nightly",
            "scope_slug": "blizzard",
            "class": "stale-docstring",
            "locus": "a.py:1",
            "summary": "s",
            "introduced": None,
            "introduced_at": None,
            "first_observed_at": None,
            "live": True,
            "state": "live",
            "note": None,
            "last_seen_at": None,
            "observed_count": 0,
            "source": "routine",
            "severity": None,
            "raised_by_chunk_id": None,
            "exit": None,
            **_DEFAULT_PROJECT_FIELDS,
        }
    ]


def test_garden_findings_excludes_a_seeded_non_live_finding(client: TestClient) -> None:
    spec = _garden_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_findings=[
            {"finding_id": "fin_1", "class": "c", "locus": "a.py:1", "summary": "s"},
            {
                "finding_id": "fin_2",
                "class": "c",
                "locus": "a.py:2",
                "summary": "s",
                "live": False,
                "state": "resolved",
            },
        ],
    )
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    findings = client.get(f"/api/fleet/chunks/{chunk_id}/garden/findings")
    body: list[dict[str, object]] = findings.json()
    assert [row["finding_id"] for row in body] == ["fin_1"]


def test_garden_findings_404s_on_a_chunk_with_no_run_context(client: TestClient) -> None:
    chunk_id = _seed(client)  # the plain `_SPEC` chunk seeds no `garden_run` at all

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/garden/findings")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "no run context" in body["detail"]


def test_garden_findings_404s_on_an_unknown_chunk(client: TestClient) -> None:
    resp = client.get("/api/fleet/chunks/ch_ghost/garden/findings")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "ch_ghost" in body["detail"]


# --- garden proposals (worker-scoped open-bucket read) ------------------------


def _proposal_spec(
    *, garden_run: dict[str, object] | None, garden_proposals: Sequence[Mapping[str, object]] | None = None
) -> dict[str, object]:
    spec: dict[str, object] = dict(_SPEC)
    if garden_run is not None:
        spec["garden_run"] = garden_run
    if garden_proposals is not None:
        spec["garden_proposals"] = garden_proposals
    return spec


def test_garden_proposals_reads_the_seeded_open_bucket(client: TestClient) -> None:
    spec = _proposal_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_proposals=[
            {"proposal_id": "prop_1", "class": "mechanize", "title": "t", "body": "b", "findings": ["fin_1"]},
        ],
    )
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]

    proposals = client.get(f"/api/fleet/chunks/{chunk_id}/garden/proposals")
    assert proposals.status_code == 200, proposals.text
    body: list[dict[str, object]] = proposals.json()
    assert body == [
        {
            "proposal_id": "prop_1",
            "origin": "routine-run",
            "routine_name": "nightly",
            "created_by": None,
            "class": "mechanize",
            "title": "t",
            "body": "b",
            "findings": ["fin_1"],
            "created_at": "2026-07-13T00:00:00+00:00",
            "closure": None,
            **_DEFAULT_PROJECT_FIELDS,
        }
    ]


def test_garden_proposals_accepts_a_proposal_citing_no_findings(client: TestClient) -> None:
    """``GardenProposalSpec.findings`` defaults to ``[]`` with no minimum — pins that the
    mock hub already accepts the relaxed shape the real hub will later adopt."""
    spec = _proposal_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_proposals=[{"proposal_id": "prop_1", "class": "mechanize", "title": "t", "body": "b"}],
    )
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]

    proposals = client.get(f"/api/fleet/chunks/{chunk_id}/garden/proposals")
    assert proposals.status_code == 200, proposals.text
    body: list[dict[str, object]] = proposals.json()
    assert body[0]["findings"] == []


def test_garden_proposals_state_closed_returns_only_closed_ones_with_their_closure(client: TestClient) -> None:
    spec = _proposal_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_proposals=[
            {"proposal_id": "prop_open", "class": "mechanize", "title": "t", "body": "b", "findings": ["fin_1"]},
            {
                "proposal_id": "prop_closed",
                "class": "mechanize",
                "title": "t",
                "body": "b",
                "findings": ["fin_1"],
                "closure": {"closure": "passed", "reason": "not worth it"},
            },
        ],
    )
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    proposals = client.get(f"/api/fleet/chunks/{chunk_id}/garden/proposals", params={"state": "closed"})
    assert proposals.status_code == 200, proposals.text
    body: list[dict[str, object]] = proposals.json()
    assert [row["proposal_id"] for row in body] == ["prop_closed"]
    assert body[0]["closure"] == {
        "closure": "passed",
        "reason": "not worth it",
        "closed_by": "u_1",
        "closed_at": "2026-07-13T00:00:00+00:00",
        "item_outcome": None,
        "source": None,
        "ref": None,
    }


def test_garden_proposals_state_all_returns_open_and_closed(client: TestClient) -> None:
    spec = _proposal_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_proposals=[
            {"proposal_id": "prop_open", "class": "mechanize", "title": "t", "body": "b", "findings": ["fin_1"]},
            {
                "proposal_id": "prop_closed",
                "class": "mechanize",
                "title": "t",
                "body": "b",
                "findings": ["fin_1"],
                "closure": {"closure": "passed", "reason": "not worth it"},
            },
        ],
    )
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    proposals = client.get(f"/api/fleet/chunks/{chunk_id}/garden/proposals", params={"state": "all"})
    assert proposals.status_code == 200, proposals.text
    body: list[dict[str, object]] = proposals.json()
    assert [row["proposal_id"] for row in body] == ["prop_open", "prop_closed"]


def _paged_proposal_spec() -> dict[str, object]:
    return _proposal_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"},
        garden_proposals=[
            {"proposal_id": f"prop_{n}", "class": "mechanize", "title": "t", "body": "b", "findings": ["fin_1"]}
            | ({"closure": {"closure": "passed", "reason": "no"}} if n % 2 else {})
            for n in range(5)
        ],
    )


@pytest.mark.parametrize("state", ["open", "closed", "all"])
def test_garden_proposals_page_follows_next_cursor_to_the_unpaged_docket(client: TestClient, state: str) -> None:
    seeded: _SeedResponse = client.post("/_seed/chunk", json=_paged_proposal_spec()).json()
    chunk_id = seeded["chunk_id"]
    whole: list[dict[str, object]] = client.get(
        f"/api/fleet/chunks/{chunk_id}/garden/proposals", params={"state": state}
    ).json()

    collected: list[dict[str, object]] = []
    params: dict[str, str | int] = {"state": state, "limit": 2}
    while True:
        page = client.get(f"/api/fleet/chunks/{chunk_id}/garden/proposals/page", params=params)
        assert page.status_code == 200, page.text
        body: _ProposalPage = page.json()
        assert len(body["proposals"]) <= 2
        collected += body["proposals"]
        if body["next_cursor"] is None:
            break
        params = {**params, "cursor": body["next_cursor"]}

    assert collected == whole


def test_garden_proposals_page_refuses_a_malformed_cursor_and_an_out_of_range_limit(client: TestClient) -> None:
    seeded: _SeedResponse = client.post("/_seed/chunk", json=_paged_proposal_spec()).json()
    chunk_id = seeded["chunk_id"]
    url = f"/api/fleet/chunks/{chunk_id}/garden/proposals/page"

    assert client.get(url, params={"cursor": "junk"}).status_code == 422
    assert client.get(url, params={"limit": 0}).status_code == 422
    assert client.get(url, params={"limit": 1001}).status_code == 422


def test_garden_proposals_page_404s_on_no_run_context_and_an_unknown_chunk(client: TestClient) -> None:
    assert client.get(f"/api/fleet/chunks/{_seed(client)}/garden/proposals/page").status_code == 404
    assert client.get("/api/fleet/chunks/ch_ghost/garden/proposals/page").status_code == 404


@pytest.mark.parametrize(
    "suffix",
    [
        "garden/findings",
        "garden/proposals",
        "garden/proposals/page",
        "analytics/counts/files",
        "analytics/counts/skills",
        "analytics/counts/agent-types",
        "analytics/counts/nodes",
        "analytics/spend/nodes",
        "analytics/spend/graphs",
        "findings",
        "findings/fin_missing",
    ],
)
def test_scoped_read_refusals_modern_and_legacy(client: TestClient, suffix: str) -> None:
    chunk_id = _seed(client)
    query = {"since": "2026-01-01T00:00:00Z"} if suffix.startswith("analytics/") else {}
    path = f"/api/fleet/chunks/{chunk_id}/{suffix}"
    kind = "no-answered-proposal" if suffix.startswith("findings") else "no-run-context"
    modern = client.get(path, params=query)
    assert modern.status_code == 404
    assert modern.headers["content-type"] == "application/problem+json"
    assert modern.json()["type"] == f"urn:blizzard:problem:{kind}"
    assert modern.json()["instance"] == path
    assert modern.json()["status"] == 404
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = client.get(path, params=query)
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"detail": modern.json()["detail"]}
    assert client.get(path, params=query).json()["type"] == modern.json()["type"]
    unknown = client.get(f"/api/fleet/chunks/ch_ghost/{suffix}", params=query)
    assert unknown.status_code == 404
    assert unknown.json()["type"] == "urn:blizzard:problem:chunk-not-found"


def test_cursor_problem_is_distinct_from_validation_and_legacy(client: TestClient) -> None:
    chunk_id = client.post("/_seed/chunk", json=_paged_proposal_spec()).json()["chunk_id"]
    path = f"/api/fleet/chunks/{chunk_id}/garden/proposals/page"
    modern = client.get(path, params={"cursor": "secret-invalid"})
    assert modern.status_code == 422
    assert modern.headers["content-type"] == "application/problem+json"
    assert modern.json()["type"] == "urn:blizzard:problem:malformed-cursor"
    assert modern.json()["detail"] == "malformed cursor"
    assert modern.json()["instance"] == path
    validation = client.get(path, params={"limit": 0})
    assert validation.status_code == 422
    assert validation.headers["content-type"] == "application/json"
    assert isinstance(validation.json()["detail"], list)
    client.post("/_levers/legacy_read_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = client.get(path, params={"cursor": "invalid"})
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"detail": "malformed cursor"}


def test_missing_finding_and_question_refusals_modern_and_legacy(client: TestClient) -> None:
    chunk_id = client.post("/_seed/chunk", json=_answered_spec(garden_answered_findings=[])).json()["chunk_id"]
    for path, kind, scope in [
        (f"/api/fleet/chunks/{chunk_id}/findings/fin_missing", "finding-not-in-chunk", chunk_id),
        ("/api/fleet/questions/q_missing", "question-not-found", None),
    ]:
        modern = client.get(path)
        assert modern.status_code == 404
        assert modern.json()["type"] == f"urn:blizzard:problem:{kind}"
        assert modern.json()["instance"] == path
        client.post("/_levers/legacy_read_refusals", json={"chunk_id": scope, "remaining": 1})
        legacy = client.get(path)
        assert legacy.headers["content-type"] == "application/json"
        assert legacy.json() == {"detail": modern.json()["detail"]}


def test_garden_proposals_404s_on_a_chunk_with_no_run_context(client: TestClient) -> None:
    chunk_id = _seed(client)  # the plain `_SPEC` chunk seeds no `garden_run` at all

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/garden/proposals")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "no run context" in body["detail"]


def test_garden_proposals_404s_on_an_unknown_chunk(client: TestClient) -> None:
    resp = client.get("/api/fleet/chunks/ch_ghost/garden/proposals")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "ch_ghost" in body["detail"]


# --- fleet analytics (worker-scoped counts/spend read) ----------

_ANALYTICS_ROUTES = [
    "counts/files",
    "counts/skills",
    "counts/agent-types",
    "counts/nodes",
    "spend/nodes",
    "spend/graphs",
]


def _analytics_spec(
    *, garden_run: dict[str, object] | None, analytics: dict[str, object] | None = None
) -> dict[str, object]:
    spec: dict[str, object] = dict(_SPEC)
    if garden_run is not None:
        spec["garden_run"] = garden_run
    if analytics is not None:
        spec["analytics"] = analytics
    return spec


@pytest.mark.parametrize("suffix", _ANALYTICS_ROUTES)
def test_analytics_404s_on_a_chunk_with_no_run_context(client: TestClient, suffix: str) -> None:
    chunk_id = _seed(client)  # the plain `_SPEC` chunk seeds no `garden_run` at all

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/analytics/{suffix}", params={"since": "2020-01-01T00:00:00Z"})
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "no run context" in body["detail"]


@pytest.mark.parametrize("suffix", _ANALYTICS_ROUTES)
def test_analytics_404s_on_an_unknown_chunk(client: TestClient, suffix: str) -> None:
    resp = client.get(f"/api/fleet/chunks/ch_ghost/analytics/{suffix}", params={"since": "2020-01-01T00:00:00Z"})
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "ch_ghost" in body["detail"]


@pytest.mark.parametrize("suffix", _ANALYTICS_ROUTES)
def test_analytics_422s_without_since(client: TestClient, suffix: str) -> None:
    spec = _analytics_spec(garden_run={"routine_name": "nightly", "scope_slug": "blizzard"})
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/analytics/{suffix}")
    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize("suffix", _ANALYTICS_ROUTES)
def test_analytics_serves_the_seeded_rows_whatever_the_window(client: TestClient, suffix: str) -> None:
    """The mock does not aggregate: the seeded row is served as-is,
    regardless of the window named — proven here by naming only the required `since`,
    ignored like `until` would be."""
    key = (
        f"counts_{suffix.split('/')[1].replace('-', '_')}"
        if suffix.startswith("counts/")
        else ("spend_nodes" if suffix == "spend/nodes" else "spend_graphs")
    )
    row = (
        {"key": "k1", "count": 3, "graph_name": "g", "node_name": "n"}
        if suffix.startswith("counts/")
        else {
            "key": "k1",
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 10,
            "cache_create_tokens": 5,
            "cost_usd": 0.1,
            "cost_partial": False,
            "graph_name": "g",
            "node_name": "n",
        }
    )
    spec = _analytics_spec(garden_run={"routine_name": "nightly", "scope_slug": "blizzard"}, analytics={key: [row]})
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/analytics/{suffix}", params={"since": "2020-01-01T00:00:00Z"})
    assert resp.status_code == 200, resp.text
    envelope_key = "counts" if suffix.startswith("counts/") else "spend"
    body: dict[str, list[dict[str, object]]] = resp.json()
    assert body[envelope_key] == [row]
    if suffix in {"counts/nodes", "spend/nodes", "spend/graphs"}:
        rolled = client.get(
            f"/api/fleet/chunks/{chunk_id}/analytics/{suffix}",
            params={"since": "2020-01-01T00:00:00Z", "by_name": "true"},
        )
        assert rolled.status_code == 200, rolled.text
        rolled_body: dict[str, list[dict[str, object]]] = rolled.json()
        assert rolled_body[envelope_key] == [row]


def test_analytics_counts_files_serves_the_first_limit_seeded_rows(client: TestClient) -> None:
    rows = [{"key": key, "count": count, "graph_name": None, "node_name": None} for key, count in (("a", 3), ("b", 2))]
    spec = _analytics_spec(
        garden_run={"routine_name": "nightly", "scope_slug": "blizzard"}, analytics={"counts_files": rows}
    )
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    path = f"/api/fleet/chunks/{seeded['chunk_id']}/analytics/counts/files"
    since = {"since": "2020-01-01T00:00:00Z"}

    limited = client.get(path, params={**since, "limit": "1"})
    assert limited.status_code == 200, limited.text
    assert limited.json()["counts"] == rows[:1]
    assert client.get(path, params=since).json()["counts"] == rows
    assert client.get(path, params={**since, "limit": "0"}).status_code == 422


# --- answered findings (worker-scoped per-chunk read) -------------------------


def _answered_spec(*, garden_answered_findings: list[dict[str, object]] | None) -> dict[str, object]:
    spec: dict[str, object] = dict(_SPEC)
    if garden_answered_findings is not None:
        spec["garden_answered_findings"] = garden_answered_findings
    return spec


def test_chunk_findings_reads_the_seeded_answered_set(client: TestClient) -> None:
    spec = _answered_spec(
        garden_answered_findings=[
            {
                "finding_id": "fin_1",
                "routine_name": "nightly",
                "scope_slug": "blizzard",
                "class": "stale-docstring",
                "locus": "a.py:1",
                "summary": "s",
            },
        ]
    )
    resp = client.post("/_seed/chunk", json=spec)
    assert resp.status_code == 201, resp.text
    seeded: _SeedResponse = resp.json()
    chunk_id = seeded["chunk_id"]

    findings = client.get(f"/api/fleet/chunks/{chunk_id}/findings")
    assert findings.status_code == 200, findings.text
    body: list[dict[str, object]] = findings.json()
    assert body == [
        {
            "finding_id": "fin_1",
            "routine_name": "nightly",
            "scope_slug": "blizzard",
            "class": "stale-docstring",
            "locus": "a.py:1",
            "summary": "s",
            "introduced": None,
            "introduced_at": None,
            "first_observed_at": None,
            "live": True,
            "state": "live",
            "note": None,
            "last_seen_at": None,
            "observed_count": 0,
            "source": "routine",
            "severity": None,
            "raised_by_chunk_id": None,
            "exit": None,
            **_DEFAULT_PROJECT_FIELDS,
        }
    ]


def test_chunk_findings_404s_on_a_chunk_with_no_answered_set(client: TestClient) -> None:
    chunk_id = _seed(client)  # the plain `_SPEC` chunk seeds no `garden_answered_findings` at all

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/findings")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "no accepted, minted garden proposal" in body["detail"]


def test_chunk_findings_404s_on_an_unknown_chunk(client: TestClient) -> None:
    resp = client.get("/api/fleet/chunks/ch_ghost/findings")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "ch_ghost" in body["detail"]


def test_chunk_finding_reads_one_finding_within_the_answered_set(client: TestClient) -> None:
    spec = _answered_spec(
        garden_answered_findings=[
            {
                "finding_id": "fin_1",
                "routine_name": "nightly",
                "scope_slug": "blizzard",
                "class": "c",
                "locus": "a.py:1",
                "summary": "s",
            },
            {
                "finding_id": "fin_2",
                "routine_name": "nightly",
                "scope_slug": "blizzard",
                "class": "c",
                "locus": "a.py:2",
                "summary": "s",
            },
        ]
    )
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/findings/fin_2")
    assert resp.status_code == 200, resp.text
    body: dict[str, object] = resp.json()
    assert body["finding_id"] == "fin_2"


def test_chunk_finding_404s_on_an_id_outside_the_answered_set(client: TestClient) -> None:
    spec = _answered_spec(
        garden_answered_findings=[
            {
                "finding_id": "fin_1",
                "routine_name": "nightly",
                "scope_slug": "blizzard",
                "class": "c",
                "locus": "a.py:1",
                "summary": "s",
            },
        ]
    )
    seeded: _SeedResponse = client.post("/_seed/chunk", json=spec).json()
    chunk_id = seeded["chunk_id"]

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/findings/fin_other")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "not among the findings" in body["detail"]


def test_chunk_finding_404s_on_a_chunk_with_no_answered_set(client: TestClient) -> None:
    chunk_id = _seed(client)

    resp = client.get(f"/api/fleet/chunks/{chunk_id}/findings/fin_1")
    assert resp.status_code == 404
    body: dict[str, str] = resp.json()
    assert "no accepted, minted garden proposal" in body["detail"]


# --- the hub's runner-facing refusals -----------------------------------------


_HUB_INSTANT = datetime(2026, 7, 13, tzinfo=UTC)


def _chunk_state(**overrides: object) -> ChunkState:
    fields: dict[str, object] = {
        "chunk_id": "c1",
        "graph_id": "gr_mock",
        "entry": "build",
        "nodes": {"build": NodeSpec(), "deliver": NodeSpec(executor=Executor.HUB)},
    }
    fields.update(overrides)
    return ChunkState.model_validate(fields)


def _question_state(**overrides: object) -> QuestionState:
    fields: dict[str, object] = {
        "question_id": "q1",
        "chunk_id": "c1",
        "runner_id": "r1",
        "epoch": 1,
        "question": "?",
        "asked_at": "2026-07-13T00:00:00+00:00",
    }
    fields.update(overrides)
    return QuestionState.model_validate(fields)


def _ask(client: TestClient, chunk_id: str, *, seq: int, question_id: str = "q1", epoch: int = 1) -> None:
    ack = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {
                    "seq": seq,
                    "kind": "question.asked",
                    "payload": {
                        "question_id": question_id,
                        "chunk_id": chunk_id,
                        "epoch": epoch,
                        "question": "?",
                        "asked_at": "2026-07-13T00:00:00+00:00",
                    },
                }
            ],
        },
    )
    body: _FactAck = ack.json()
    assert seq in body["applied"]


def _complete(
    client: TestClient, chunk_id: str, *, from_node_id: str, epoch: int = 1, choice: str = "pass"
) -> dict[str, object]:
    resp = client.post(
        f"/api/fleet/chunks/{chunk_id}/completions",
        json={"from_node_id": from_node_id, "epoch": epoch, "choice": choice, "runner_id": "r1"},
    )
    assert resp.status_code == 200, resp.text
    body: dict[str, object] = resp.json()
    return body


@pytest.mark.parametrize("status", [ChunkStatus.DONE, ChunkStatus.STOPPED])
def test_an_ended_chunk_refuses_a_claim_as_terminal(status: ChunkStatus) -> None:
    with pytest.raises(ClaimDeniedTerminal) as refused:
        _chunk_state(status=status, claimed=True, route_runner_id="r1").refuse_claim()

    assert (refused.value.chunk_id, refused.value.status) == ("c1", status)


def test_a_held_route_refuses_a_claim_as_a_conflict() -> None:
    with pytest.raises(ClaimConflict) as refused:
        _chunk_state(status=ChunkStatus.RUNNING, claimed=True, route_runner_id="r1").refuse_claim()

    assert refused.value.held_by_runner_id == "r1"


@pytest.mark.parametrize(
    "status", [ChunkStatus.NOT_READY, ChunkStatus.PAUSED, ChunkStatus.NEEDS_HUMAN, ChunkStatus.DELIVERING]
)
def test_a_chunk_not_ready_refuses_a_claim(status: ChunkStatus) -> None:
    with pytest.raises(ClaimDeniedNotReady) as refused:
        _chunk_state(status=status).refuse_claim()

    assert str(refused.value) == f"chunk c1 is {status.value}, not ready to claim"


def test_a_ready_chunk_grants_a_claim() -> None:
    assert _chunk_state().refuse_claim() is None


def test_a_route_on_an_ended_chunk_refuses_a_rekey() -> None:
    with pytest.raises(RekeyDeniedTerminal) as refused:
        _chunk_state(status=ChunkStatus.DONE, claimed=True).refuse_rekey()

    assert str(refused.value) == "chunk c1 is done, its route confers no tenure"


def test_a_running_chunk_rekeys() -> None:
    assert _chunk_state(status=ChunkStatus.RUNNING, claimed=True).refuse_rekey() is None


@pytest.mark.parametrize("status", [ChunkStatus.DONE, ChunkStatus.STOPPED])
def test_an_ended_chunk_refuses_its_envelope(status: ChunkStatus) -> None:
    with pytest.raises(NoCurrentNode) as refused:
        _chunk_state(status=status).refuse_envelope()

    assert str(refused.value) == "chunk has no current runner node (terminal)"


def test_a_report_off_the_current_node_is_incoherent() -> None:
    chunk = _chunk_state(current_node_id="build")

    refusal = chunk.incoherent_attempt(from_node_id="review", epoch=2, open_question_ids=[])

    assert refusal == "node `review` is not the chunk's current node `build` at epoch 2"


def test_a_report_from_an_escalated_attempt_is_incoherent() -> None:
    chunk = _chunk_state(current_node_id="build", escalation=EscalationState(epoch=2))

    refusal = chunk.incoherent_attempt(from_node_id="build", epoch=2, open_question_ids=[])

    assert refusal == "the attempt at epoch 2 escalated — requeue the chunk before it moves on"


def test_an_escalation_at_another_epoch_leaves_the_attempt_coherent() -> None:
    chunk = _chunk_state(current_node_id="build", escalation=EscalationState(epoch=1))

    assert chunk.incoherent_attempt(from_node_id="build", epoch=2, open_question_ids=[]) is None


def test_a_report_from_an_attempt_with_an_open_question_names_the_oldest() -> None:
    chunk = _chunk_state(current_node_id="build")

    refusal = chunk.incoherent_attempt(from_node_id="build", epoch=2, open_question_ids=["q1", "q2"])

    assert refusal == "question q1 is open — answer it before the chunk moves on"


def test_a_report_out_of_a_hub_executed_node_is_refused() -> None:
    chunk = _chunk_state()

    assert chunk.hub_executed("deliver") == "node `deliver` is hub-executed — the hub authors its transitions"
    assert chunk.hub_executed("build") is None


def test_a_delivery_naming_another_chunk_is_refused() -> None:
    question = _question_state(answered=True)

    assert question.delivery_refusal(chunk_id="c2") == "question q1 belongs to chunk c1"


def test_a_delivery_of_an_unanswered_question_is_refused() -> None:
    assert _question_state().delivery_refusal(chunk_id="c1") == "question q1 is not answered"


def test_a_delivery_of_an_answered_question_lands() -> None:
    assert _question_state(answered=True).delivery_refusal(chunk_id="c1") is None


@pytest.mark.parametrize(
    ("owner", "runner_id", "ships"),
    [(None, "r1", True), ("r1", "r1", True), ("r2", "r1", False)],
)
def test_a_transcript_record_ships_only_from_its_epochs_owner(owner: str | None, runner_id: str, ships: bool) -> None:
    assert ships_from_lease_holder(owner, runner_id) is ships


def test_an_unregistered_runner_is_braked() -> None:
    with pytest.raises(ClaimDeniedUnregistered) as refused:
        refuse_braked_runner(None, runner_id="ghost")

    assert str(refused.value) == "runner ghost is not registered at the hub"


def test_an_added_runner_that_never_registered_is_braked_as_unregistered() -> None:
    row = RunnerRow("r1", tenant_id=FIRST_TENANT_ID, name="r1", added_at=_HUB_INSTANT)

    with pytest.raises(ClaimDeniedUnregistered) as refused:
        refuse_braked_runner(row, runner_id="r1")

    assert refused.value.runner_id == "r1"


def test_a_runner_paused_at_the_hub_is_braked() -> None:
    row = RunnerRow("r1", tenant_id=FIRST_TENANT_ID, name="r1", added_at=_HUB_INSTANT)
    row.registered_at = _HUB_INSTANT
    row.paused = True

    with pytest.raises(ClaimDeniedPaused) as refused:
        refuse_braked_runner(row, runner_id="r1")

    assert refused.value.runner_id == "r1"


def test_a_registered_runner_is_not_braked() -> None:
    row = RunnerRow("r1", tenant_id=FIRST_TENANT_ID, name="r1", added_at=_HUB_INSTANT)
    row.registered_at = _HUB_INSTANT

    assert refuse_braked_runner(row, runner_id="r1") is row


def test_a_claim_from_an_unregistered_runner_answers_403_and_leaves_the_chunk_unclaimed(client: TestClient) -> None:
    chunk_id = _seed(client)

    denied = client.post("/api/fleet/routes", json={"chunk_id": chunk_id, "runner_id": "ghost"})

    assert denied.status_code == 403
    assert denied.json() == {
        "type": "urn:blizzard:problem:claim-runner-unregistered",
        "title": "Claim denied: unregistered runner",
        "instance": "/api/fleet/routes",
        "status": 403,
        "detail": "runner ghost is not registered at the hub",
    }
    queue: _Queue = client.get("/api/fleet/queue/peek").json()
    assert [e["chunk_id"] for e in queue["entries"]] == [chunk_id]


def test_a_claim_from_a_runner_paused_at_the_hub_answers_403(client: TestClient) -> None:
    chunk_id = _seed(client)
    _register(client)
    service = _service(client)
    service.set_paused("r1", True)

    denied = client.post("/api/fleet/routes", json={"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 403
    assert denied.json() == {
        "type": "urn:blizzard:problem:claim-paused",
        "title": "Claim denied: paused runner",
        "instance": "/api/fleet/routes",
        "status": 403,
        "detail": "runner is paused at the hub",
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_unknown_claim_problem_and_legacy(client: TestClient, legacy: bool) -> None:
    _register(client)
    if legacy:
        client.post("/_levers/legacy_claim_refusals", json={})
    response = _claim(client, {"chunk_id": "unknown", "runner_id": "r1"})
    assert response.status_code == 404
    if legacy:
        assert response.headers["content-type"] == "application/json"
        assert response.json() == {"detail": "unknown chunk unknown"}
    else:
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json() == {
            "type": "urn:blizzard:problem:chunk-not-found",
            "title": "Chunk not found",
            "detail": "unknown chunk unknown",
            "status": 404,
            "instance": "/api/fleet/routes",
        }


@pytest.mark.parametrize(
    "kind,detail",
    [
        ("retired", "runner r1 is retired — claim refused; `reinstate` it first"),
        ("version_refused", "runner r1 reporting no version is refused by the hub's window: too-old"),
    ],
)
@pytest.mark.parametrize("legacy", [False, True])
def test_claim_runner_refusal_levers(client: TestClient, kind: str, detail: str, legacy: bool) -> None:
    chunk_id = _seed(client)
    client.post(f"/_levers/claim_runner_{kind}", json={"chunk_id": chunk_id, "remaining": 1})
    if legacy:
        client.post("/_levers/legacy_claim_refusals", json={})
    response = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert response.status_code == 403
    payload = response.json()
    assert payload["detail"] == detail
    if legacy:
        assert payload["chunk_id"] == chunk_id
        assert payload["runner_id"] == "r1"
    assert response.headers["content-type"] == ("application/json" if legacy else "application/problem+json")
    if legacy:
        assert set(payload) == {"chunk_id", "runner_id", "detail"}
    else:
        assert payload["type"] == f"urn:blizzard:problem:claim-runner-{kind.replace('_', '-')}"
        assert payload["status"] == 403
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201


def test_missing_pinned_graph_claim_is_scoped_and_does_not_mutate(client: TestClient) -> None:
    chunk_id = _seed(client)
    client.post("/_levers/pinned_graph_missing", json={"chunk_id": chunk_id, "remaining": 1})
    client.post("/_levers/legacy_claim_refusals", json={})
    assert _claim(client, {"chunk_id": "unknown", "runner_id": "r1"}).status_code == 404
    response = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "urn:blizzard:problem:pinned-graph-missing",
        "title": "Pinned graph missing",
        "detail": "chunk's pinned graph is missing",
        "instance": "/api/fleet/routes",
        "status": 500,
    }
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201


def test_claim_legacy_mode_expires_after_refusal(client: TestClient) -> None:
    chunk_id = _seed(client)
    client.post("/_seed/stop", json={"chunk_id": chunk_id})
    client.post("/_levers/legacy_claim_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    legacy = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"chunk_id": chunk_id, "status": "stopped", "detail": "chunk is terminal"}
    modern = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert modern.headers["content-type"] == "application/problem+json"
    assert modern.json()["type"] == "urn:blizzard:problem:claim-terminal"


def test_a_claim_on_a_stopped_chunk_answers_409_terminal(client: TestClient) -> None:
    chunk_id = _seed(client)
    client.post("/_seed/stop", json={"chunk_id": chunk_id})

    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 409
    assert denied.json() == {
        "type": "urn:blizzard:problem:claim-terminal",
        "title": "Claim denied: terminal chunk",
        "instance": "/api/fleet/routes",
        "chunk_status": "stopped",
        "status": 409,
        "detail": "chunk is terminal",
    }


def test_a_claim_on_a_done_chunk_still_carrying_its_route_answers_terminal_before_conflict(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _complete(client, chunk_id, from_node_id="build")
    assert _complete(client, chunk_id, from_node_id="review")["outcome"] == "hub_node_taken"

    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r2"})

    assert denied.status_code == 409
    assert denied.json() == {
        "type": "urn:blizzard:problem:claim-terminal",
        "title": "Claim denied: terminal chunk",
        "instance": "/api/fleet/routes",
        "chunk_status": "done",
        "status": 409,
        "detail": "chunk is terminal",
    }


@pytest.mark.parametrize("status", ["not_ready", "paused", "needs_human", "delivering"])
def test_a_claim_on_a_chunk_not_ready_answers_409_with_its_status(client: TestClient, status: str) -> None:
    seeded: _SeedResponse = client.post("/_seed/chunk", json={**_SPEC, "status": status}).json()
    chunk_id = seeded["chunk_id"]

    denied = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})

    assert denied.status_code == 409
    assert denied.json() == {
        "type": "urn:blizzard:problem:claim-not-ready",
        "title": "Claim denied: chunk not ready",
        "instance": "/api/fleet/routes",
        "chunk_status": status,
        "status": 409,
        "detail": f"chunk {chunk_id} is {status}, not ready to claim",
    }
    queue: _Queue = client.get("/api/fleet/queue/peek").json()
    assert queue["entries"] == []


def test_a_chunk_cannot_be_seeded_running_without_a_route(client: TestClient) -> None:
    assert client.post("/_seed/chunk", json={**_SPEC, "status": "running"}).status_code == 422


def test_a_rekey_on_a_done_chunk_still_carrying_its_route_answers_409(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _complete(client, chunk_id, from_node_id="build")
    _complete(client, chunk_id, from_node_id="review")

    denied = client.post(f"/api/fleet/chunks/{chunk_id}/route-token")

    assert denied.status_code == 409
    assert denied.headers["content-type"] == "application/problem+json"
    assert denied.json() == {
        "type": "urn:blizzard:problem:route-terminal",
        "title": "Route terminal",
        "detail": f"chunk {chunk_id} is done, its route confers no tenure",
        "instance": f"/api/fleet/chunks/{chunk_id}/route-token",
        "status": 409,
    }


def test_legacy_rekey_refusals_are_scoped_and_expire_only_on_refusal(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    path = f"/api/fleet/chunks/{chunk_id}/route-token"
    client.post("/_levers/legacy_rekey_refusals", json={"chunk_id": chunk_id, "remaining": 1})
    assert client.post(path).status_code == 200
    other = client.post("/api/fleet/chunks/unknown/route-token")
    assert other.status_code == 404
    assert other.headers["content-type"] == "application/problem+json"
    _complete(client, chunk_id, from_node_id="build")
    _complete(client, chunk_id, from_node_id="review")
    denied = client.post(path)
    assert denied.status_code == 409
    assert denied.headers["content-type"] == "application/json"
    assert denied.json() == {"detail": f"chunk {chunk_id} is done, its route confers no tenure"}
    assert client.post(path).headers["content-type"] == "application/problem+json"


def test_legacy_rekey_not_found_retains_detail(client: TestClient) -> None:
    chunk_id = _seed(client)
    client.post("/_levers/legacy_rekey_refusals", json={})
    denied = client.post(f"/api/fleet/chunks/{chunk_id}/route-token")
    assert denied.status_code == 404
    assert denied.headers["content-type"] == "application/json"
    assert denied.json() == {"detail": f"chunk {chunk_id} has no live route"}


def test_the_envelope_of_a_stopped_chunk_answers_409(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post("/_seed/stop", json={"chunk_id": chunk_id})

    denied = client.get(f"/api/fleet/chunks/{chunk_id}/envelope")

    assert denied.status_code == 409
    assert denied.json()["detail"] == "chunk has no current runner node (terminal)"
    assert denied.json()["type"] == "urn:blizzard:problem:no-current-node"


def test_the_envelope_of_a_done_chunk_answers_409(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _complete(client, chunk_id, from_node_id="build")
    _complete(client, chunk_id, from_node_id="review")

    denied = client.get(f"/api/fleet/chunks/{chunk_id}/envelope")

    assert denied.status_code == 409
    assert denied.json()["detail"] == "chunk has no current runner node (terminal)"
    assert denied.json()["type"] == "urn:blizzard:problem:no-current-node"


def test_a_completion_off_the_current_node_names_both_nodes_and_the_epoch(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)

    refused = _complete(client, chunk_id, from_node_id="review")

    assert refused == {
        "outcome": "failure",
        "next_envelope": None,
        "detail": "node `review` is not the chunk's current node `build` at epoch 1",
    }


def test_a_completion_from_an_escalated_attempt_is_refused(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [{"seq": 2, "kind": "escalation.recorded", "payload": {"chunk_id": chunk_id, "epoch": 1}}],
        },
    )

    refused = _complete(client, chunk_id, from_node_id="build")

    assert refused["detail"] == "the attempt at epoch 1 escalated — requeue the chunk before it moves on"
    detail: dict[str, object] = client.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["current_node_id"] == "build"


def test_a_completion_waits_on_the_attempts_own_open_question(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _ask(client, chunk_id, seq=2)

    refused = _complete(client, chunk_id, from_node_id="build")
    client.post("/_seed/answer", json={"question_id": "q1", "answer": "yes"})
    moved = _complete(client, chunk_id, from_node_id="build")

    assert refused["detail"] == "question q1 is open — answer it before the chunk moves on"
    assert moved["outcome"] == "next"


def test_a_completion_out_of_a_hub_executed_node_is_refused(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _complete(client, chunk_id, from_node_id="build")
    _complete(client, chunk_id, from_node_id="review")

    refused = _complete(client, chunk_id, from_node_id="deliver")

    assert refused["detail"] == "node `deliver` is hub-executed — the hub authors its transitions"


def test_a_decision_waits_on_the_attempts_own_open_question(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _ask(client, chunk_id, seq=2)

    refused = client.post(
        f"/api/fleet/chunks/{chunk_id}/decisions", json={"from_node_id": "build", "epoch": 1, "runner_id": "r1"}
    ).json()

    assert refused["outcome"] == "failure"
    assert refused["detail"] == "question q1 is open — answer it before the chunk moves on"
    assert client.get(f"/api/fleet/chunks/{chunk_id}").json()["status"] == "running"


def _deliver(client: TestClient, *, seq: int, chunk_id: str, question_id: str = "q1") -> dict[str, object]:
    body: dict[str, object] = client.post(
        "/api/fleet/events",
        json={
            "runner_id": "r1",
            "facts": [
                {"seq": seq, "kind": "answer.delivered", "payload": {"question_id": question_id, "chunk_id": chunk_id}}
            ],
        },
    ).json()
    return body


def test_events_answer_delivered_rejects_an_unanswered_question(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _ask(client, chunk_id, seq=2)

    ack = _deliver(client, seq=3, chunk_id=chunk_id)

    assert (ack["rejected"], ack["high_water"]) == ([3], 2)
    polled = client.get("/api/fleet/questions/q1").json()
    assert (polled["answered"], polled["delivered"]) == (False, False)


def test_events_answer_delivered_rejects_a_question_of_another_chunk(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _ask(client, chunk_id, seq=2)
    client.post("/_seed/answer", json={"question_id": "q1", "answer": "yes"})

    ack = _deliver(client, seq=3, chunk_id="ch_other")

    assert ack["rejected"] == [3]
    assert client.get("/api/fleet/questions/q1").json()["delivered"] is False


def test_events_answer_delivered_repeated_is_applied_without_rewriting(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    _ask(client, chunk_id, seq=2)
    client.post("/_seed/answer", json={"question_id": "q1", "answer": "yes"})
    _deliver(client, seq=3, chunk_id=chunk_id)
    first = client.get("/api/fleet/questions/q1").json()

    ack = _deliver(client, seq=4, chunk_id=chunk_id)

    assert ack["applied"] == [4]
    assert client.get("/api/fleet/questions/q1").json() == first


def test_transcripts_refuse_a_record_whose_epoch_another_runner_owns(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)  # r1 mints, and so owns, epoch 1

    first = client.post(
        "/api/fleet/transcripts", json={"runner_id": "r2", "records": [_transcript_record(chunk_id, seq=1)]}
    ).json()
    replay = client.post(
        "/api/fleet/transcripts", json={"runner_id": "r2", "records": [_transcript_record(chunk_id, seq=1)]}
    ).json()

    assert first == {
        "runner_id": "r2",
        "high_water": 1,
        "applied": [],
        "already_applied": [],
        "capped": [],
        "refused": [1],
    }
    assert replay["refused"] == [1]
    read = client.get(f"/api/fleet/chunks/{chunk_id}/transcript-segments", params={"node_id": "build", "epoch": 1})
    assert read.json()["turns"] == []


def test_transcripts_admit_the_owning_runners_record(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)

    ack = client.post(
        "/api/fleet/transcripts", json={"runner_id": "r1", "records": [_transcript_record(chunk_id, seq=1)]}
    ).json()

    assert (ack["applied"], ack["refused"]) == ([1], [])


# --------------------------------------------------------------------------- #
# chunk detail: the operator-verb affordances, derived the real hub's way
# --------------------------------------------------------------------------- #


def _affordances(detail: dict[str, object]) -> dict[str, object]:
    keys = (
        "pausable",
        "status_if_paused",
        "completable",
        "deletable",
        "graph_editable",
        "terminal",
        "current_node_terminal",
    )
    return {key: detail[key] for key in keys}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (
            "ready",
            {
                "pausable": True,
                "status_if_paused": "paused",
                "completable": True,
                "deletable": True,
                "graph_editable": True,
                "terminal": False,
                "current_node_terminal": False,
            },
        ),
        (
            "not_ready",
            {
                "pausable": True,
                "status_if_paused": "paused",
                "completable": True,
                "deletable": True,
                "graph_editable": True,
                "terminal": False,
                "current_node_terminal": False,
            },
        ),
        (
            "paused",
            {
                "pausable": True,
                "status_if_paused": "paused",
                "completable": True,
                "deletable": False,
                "graph_editable": False,
                "terminal": False,
                "current_node_terminal": False,
            },
        ),
        (
            "needs_human",
            {
                "pausable": True,
                "status_if_paused": "needs_human",
                "completable": True,
                "deletable": False,
                "graph_editable": False,
                "terminal": False,
                "current_node_terminal": False,
            },
        ),
        (
            "delivering",
            {
                "pausable": False,
                "status_if_paused": "delivering",
                "completable": True,
                "deletable": False,
                "graph_editable": False,
                "terminal": False,
                "current_node_terminal": False,
            },
        ),
    ],
)
def test_chunk_detail_derives_each_seeded_status_affordances(
    client: TestClient, status: str, expected: dict[str, object]
) -> None:
    chunk_id = client.post("/_seed/chunk", json={**_SPEC, "status": status}).json()["chunk_id"]

    assert _affordances(client.get(f"/api/fleet/chunks/{chunk_id}").json()) == expected


def test_chunk_detail_has_no_hidden_prerequisite_by_default(client: TestClient) -> None:
    chunk_id = _seed(client)

    detail = client.get(f"/api/fleet/chunks/{chunk_id}").json()

    assert detail["blocked_elsewhere"] is False


@pytest.mark.parametrize(
    ("status", "delete_refusal", "promotable"),
    [
        ("not_ready", None, True),
        ("ready", None, False),
        ("paused", "status", False),
        ("needs_human", "status", False),
        ("delivering", "status", False),
    ],
)
def test_chunk_detail_derives_the_delete_refusal_and_promotable_from_the_seeded_status(
    client: TestClient, status: str, delete_refusal: str | None, promotable: bool
) -> None:
    chunk_id = client.post("/_seed/chunk", json={**_SPEC, "status": status}).json()["chunk_id"]

    detail = client.get(f"/api/fleet/chunks/{chunk_id}").json()

    assert (detail["delete_refusal"], detail["promotable"]) == (delete_refusal, promotable)


def test_chunk_detail_of_a_claimed_chunk_is_no_longer_deletable_or_graph_editable(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)

    assert _affordances(client.get(f"/api/fleet/chunks/{chunk_id}").json()) == {
        "pausable": True,
        "status_if_paused": "paused",
        "completable": True,
        "deletable": False,
        "graph_editable": False,
        "terminal": False,
        "current_node_terminal": False,
    }


def test_chunk_detail_of_a_stopped_chunk_is_terminal_and_still_completable(client: TestClient) -> None:
    chunk_id = _seed(client)
    _claim_and_fence(client, chunk_id)
    client.post("/_seed/stop", json={"chunk_id": chunk_id})

    assert _affordances(client.get(f"/api/fleet/chunks/{chunk_id}").json()) == {
        "pausable": False,
        "status_if_paused": "stopped",
        "completable": True,
        "deletable": False,
        "graph_editable": False,
        "terminal": True,
        "current_node_terminal": False,
    }


def test_chunk_detail_of_a_chunk_routed_to_the_reserved_terminal_is_done(client: TestClient) -> None:
    nodes = _SPEC["nodes"]
    assert isinstance(nodes, dict)
    review_node = nodes["review"]
    assert isinstance(review_node, dict)
    review = {**review_node, "choices": [{"name": "pass", "description": "p", "to": "done"}]}
    spec = {**_SPEC, "nodes": {**nodes, "review": review}}
    chunk_id = client.post("/_seed/chunk", json=spec).json()["chunk_id"]
    _claim_and_fence(client, chunk_id)
    _complete(client, chunk_id, from_node_id="build")
    _complete(client, chunk_id, from_node_id="review")

    detail = client.get(f"/api/fleet/chunks/{chunk_id}").json()

    assert (detail["status"], detail["current_node_id"]) == ("done", "done")
    assert _affordances(detail) == {
        "pausable": False,
        "status_if_paused": "done",
        "completable": False,
        "deletable": False,
        "graph_editable": False,
        "terminal": True,
        "current_node_terminal": True,
    }


def test_work_items_mark_only_the_hub_reserved_source_as_hub_source(client: TestClient) -> None:
    spec = {**_SPEC, "work_refs": [{"source": "o-r", "ref": "1"}, {"source": "hub", "ref": "wi_1"}]}
    chunk_id = client.post("/_seed/chunk", json=spec).json()["chunk_id"]

    items = client.get(f"/api/fleet/chunks/{chunk_id}/work-items").json()["items"]

    assert [(item["source"], item["hub_source"]) for item in items] == [("o-r", False), ("hub", True)]


def test_chunk_findings_carry_each_exited_finding_exit(client: TestClient) -> None:
    def finding(finding_id: str, state: str) -> dict[str, object]:
        return {
            "finding_id": finding_id,
            "routine_name": "nightly",
            "scope_slug": "blizzard",
            "class": "c",
            "locus": "a.py:1",
            "summary": "s",
            "live": state == "live",
            "state": state,
        }

    states = ["live", "gone", "resolved", "gone-confirmed", "wont-fix", "not-a-finding", "superseded"]
    spec = _answered_spec(garden_answered_findings=[finding(f"fin_{i}", s) for i, s in enumerate(states)])
    chunk_id = client.post("/_seed/chunk", json=spec).json()["chunk_id"]

    findings = client.get(f"/api/fleet/chunks/{chunk_id}/findings").json()

    assert [(row["state"], row["exit"]) for row in findings] == [
        ("live", None),
        ("gone", None),
        ("resolved", "outflow"),
        ("gone-confirmed", "outflow"),
        ("wont-fix", "withdrawn"),
        ("not-a-finding", "withdrawn"),
        ("superseded", "withdrawn"),
    ]


# --- runner identity: hub-minted ids, bearer tokens ---------------------------


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _add(client: TestClient, name: str = "r-claude") -> _RunnerAdded:
    added = TestClient(client.app).post("/api/runners", json={"name": name})
    assert added.status_code == 201, added.text
    body: _RunnerAdded = added.json()
    return body


def test_add_mints_a_runner_id_and_token_and_leaves_the_runner_never_connected(client: TestClient) -> None:
    added = _add(client, "  r-claude  ")

    assert added["runner_id"].startswith("rn_") and len(added["runner_id"]) == len("rn_") + 26
    assert added["runner_name"] == "r-claude"
    assert added["token"]
    readback = client.get(f"/api/fleet/runners/{added['runner_id']}", headers=_bearer(added["token"]))
    assert readback.status_code == 409
    assert readback.json()["detail"] == f"runner {added['runner_id']} has not registered"
    assert readback.json()["type"] == "urn:blizzard:problem:runner-not-registered"


def test_add_refuses_a_blank_name_422(client: TestClient) -> None:
    assert TestClient(client.app).post("/api/runners", json={"name": "   "}).status_code == 422


def test_two_runners_added_under_one_name_get_distinct_ids(client: TestClient) -> None:
    first, second = _add(client, "twin"), _add(client, "twin")

    assert first["runner_id"] != second["runner_id"]
    assert first["token"] != second["token"]


def test_registration_takes_the_runner_from_its_token_and_records_its_name(client: TestClient) -> None:
    added = _add(client, "initial")

    first = client.post(
        "/api/fleet/runners",
        json={"runner_id": "someone-else", "name": "r-claude", "workspace_id": "ws"},
        headers=_bearer(added["token"]),
    )
    renamed = client.post(
        "/api/fleet/runners", json={"name": "r-renamed", "workspace_id": "ws"}, headers=_bearer(added["token"])
    )
    kept = client.post("/api/fleet/runners", json={"name": "  ", "workspace_id": "ws"}, headers=_bearer(added["token"]))

    assert first.status_code == 201
    tenant = {"tenant_id": FIRST_TENANT_ID, "tenant_name": FIRST_TENANT_NAME}
    served = [
        {
            "entry": FIRST_PROJECT_ID,
            "project_id": FIRST_PROJECT_ID,
            "slug": DEFAULT_PROJECT_SLUG,
            "name": DEFAULT_PROJECT_NAME,
            "color": None,
            "claimable": False,
        }
    ]
    unbound = {"bindings": None, "subscription": None, "subscription_unrostered": False}
    unbound |= {"hub_version": "0.2.0", "window": {"floor": "0.2", "ceiling": "0.2"}, "mark_icon_wanted": None}
    assert first.json() == {
        "runner_id": added["runner_id"],
        "runner_name": "r-claude",
        "first_registration": True,
        **tenant,
        "projects": served,
        **unbound,
    }
    assert renamed.json() == {
        "runner_id": added["runner_id"],
        "runner_name": "r-renamed",
        "first_registration": False,
        **tenant,
        "projects": served,
        **unbound,
    }
    assert kept.json()["runner_name"] == "r-renamed"
    view = client.get(f"/api/fleet/runners/{added['runner_id']}", headers=_bearer(added["token"])).json()
    assert (view["runner_id"], view["runner_name"]) == (added["runner_id"], "r-renamed")


def test_a_fleet_call_without_a_token_the_hub_issued_is_refused_401(client: TestClient) -> None:
    plain = TestClient(client.app)

    tokenless = plain.post("/api/fleet/runners", json={"workspace_id": "ws"})
    unknown = plain.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer("never-issued"))

    assert (tokenless.status_code, tokenless.json()["detail"]) == (401, "missing or malformed Authorization header")
    assert (unknown.status_code, unknown.json()["detail"]) == (401, "bearer token does not resolve to a known runner")


def test_a_runner_reads_only_its_own_registry_row(client: TestClient) -> None:
    register_runner(_service(client), "r1")
    register_runner(_service(client), "r2")

    other = client.get("/api/fleet/runners/r2", headers=_bearer(runner_token("r1")))

    assert other.status_code == 403
    assert other.json()["detail"] == "token belongs to runner 'r1', not 'r2'"
    assert other.json()["type"] == "urn:blizzard:problem:runner-ownership"


def test_identity_answers_a_current_token_with_its_runner_and_no_side_effects(client: TestClient) -> None:
    added = _add(client, "r-claude")

    answer = TestClient(client.app).get("/api/fleet/identity", headers=_bearer(added["token"]))

    assert answer.status_code == 200
    assert answer.json() == {
        "runner_id": added["runner_id"],
        "runner_name": "r-claude",
        "tenant_id": FIRST_TENANT_ID,
        "tenant_name": FIRST_TENANT_NAME,
        "fleet_flags": {},
    }
    still = client.get(f"/api/fleet/runners/{added['runner_id']}", headers=_bearer(added["token"]))
    assert still.status_code == 409  # the identity read registered nothing


def test_lever_fleet_flags_sets_the_identity_answers_map_until_replaced_or_cleared(client: TestClient) -> None:
    added = _add(client, "r-claude")
    plain = TestClient(client.app)

    def flags() -> object:
        return plain.get("/api/fleet/identity", headers=_bearer(added["token"])).json()["fleet_flags"]

    assert flags() == {}
    assert client.post("/_levers/fleet_flags", json={"payload": {"a": True}}).status_code == 200
    assert flags() == {"a": True}
    assert flags() == {"a": True}, "sticky: reading does not consume it"
    client.post("/_levers/fleet_flags", json={"payload": {"b": False}})
    assert flags() == {"b": False}
    client.delete("/_levers/fleet_flags")
    assert flags() == {}


def test_lever_artifact_refusal_makes_the_artifact_check_refuse_until_cleared(client: TestClient) -> None:
    added = _add(client, "r-claude")
    chunk_id = client.post("/_seed/chunk", json=_SPEC).json()["chunk_id"]
    plain = TestClient(client.app)
    offer = {"name": "delta", "content": "{}"}

    def verdict() -> object:
        resp = plain.post(f"/api/fleet/chunks/{chunk_id}/artifact-check", json=offer, headers=_bearer(added["token"]))
        assert resp.status_code == 200, resp.text
        return resp.json()["refusal"]

    assert verdict() is None
    client.post("/_levers/artifact_refusal", json={"payload": {"refusal": "no good"}})
    assert verdict() == "no good"
    assert verdict() == "no good", "sticky: an offer does not consume it"
    client.delete("/_levers/artifact_refusal")
    assert verdict() is None
    unknown = plain.post("/api/fleet/chunks/ch_ghost/artifact-check", json=offer, headers=_bearer(added["token"]))
    assert unknown.status_code == 404


def test_lever_version_refused_refuses_the_named_runner_alone_and_records_nothing(client: TestClient) -> None:
    refused = _add(client, "r-old")
    admitted = _add(client, "r-new")
    plain = TestClient(client.app)
    armed = client.post(
        "/_levers/version_refused",
        json={"payload": {"runner_id": refused["runner_id"], "reason": "too-old", "detail": "upgrade r-old"}},
    )
    assert armed.status_code == 200

    refusal = plain.post(
        "/api/fleet/runners", json={"workspace_id": "ws", "version": "0.1.4"}, headers=_bearer(refused["token"])
    )
    answer = plain.post(
        "/api/fleet/runners", json={"workspace_id": "ws", "version": "0.2.1"}, headers=_bearer(admitted["token"])
    )

    assert refusal.status_code == 409
    assert refusal.headers["content-type"] == "application/problem+json"
    assert refusal.json() == {
        "type": "urn:blizzard:problem:runner-version",
        "title": "Runner version refused",
        "instance": "/api/fleet/runners",
        "status": 409,
        "reason": "too-old",
        "runner_version": "0.1.4",
        "hub_version": "0.2.0",
        "floor": "0.2",
        "detail": "upgrade r-old",
    }
    unrecorded = plain.get(f"/api/fleet/runners/{refused['runner_id']}", headers=_bearer(refused["token"]))
    assert unrecorded.status_code == 409, "a refused registration leaves the runner never connected"
    assert answer.status_code == 201
    assert answer.json()["hub_version"] == "0.2.0"
    assert answer.json()["window"] == {"floor": "0.2", "ceiling": "0.2"}
    client.delete("/_levers/version_refused")
    healed = plain.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer(refused["token"]))
    assert healed.status_code == 201


def test_legacy_version_refusal_expires_only_on_refusal(client: TestClient) -> None:
    refused, admitted = _add(client, "old"), _add(client, "new")
    client.post("/_levers/version_refused", json={"payload": {"runner_id": refused["runner_id"]}})
    client.post("/_levers/legacy_version_refusals", json={"remaining": 1})
    plain = TestClient(client.app)
    assert (
        plain.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer(admitted["token"])).status_code
        == 201
    )
    response = plain.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer(refused["token"]))
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/json"
    assert set(response.json()) == {"reason", "runner_version", "hub_version", "floor", "detail"}
    assert response.json()["runner_version"] is None
    assert (
        plain.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer(refused["token"])).headers[
            "content-type"
        ]
        == "application/problem+json"
    )


def test_me_lists_every_tenant_the_implicit_operator_may_enter_ordered_by_id(client: TestClient) -> None:
    plain = TestClient(client.app)
    only = plain.get("/api/me")
    assert only.status_code == 200
    assert only.json() == {
        "user_id": "operator",
        "username": "operator",
        "display_name": "operator",
        "role": "admin",
        "permissions": [],
        "assignable_roles": ["pending", "guest", "contributor", "admin"],
        "tenants": [{"tenant_id": FIRST_TENANT_ID, "name": FIRST_TENANT_NAME, "role": "admin", "permissions": []}],
        "hub_admin": True,
        "public_url": None,
        "grants": [],
        "reach": {"tenant": [], "projects": {}},
        "sign_in": False,
    }

    assert plain.post("/_seed/tenants", json={"name": "globex", "tenant_id": "ten_zzz"}).status_code == 201
    several = plain.get("/api/me").json()
    assert [(t["tenant_id"], t["name"]) for t in several["tenants"]] == [
        (FIRST_TENANT_ID, FIRST_TENANT_NAME),
        ("ten_zzz", "globex"),
    ]
    assert several["role"] is None  # several tenants and no header: none resolves
    assert plain.get("/api/me", headers={"X-Blizzard-Tenant": "ten_zzz"}).json()["role"] == "admin"
    assert plain.get("/api/me", headers={"X-Blizzard-Tenant": "ten_nope"}).json()["role"] is None


def test_identity_tells_a_missing_an_unknown_a_revoked_and_a_retired_token_apart(client: TestClient) -> None:
    plain = TestClient(client.app)
    rotated, retired = _add(client, "rotated"), _add(client, "retired")
    fresh = plain.post(f"/api/runners/{rotated['runner_id']}/enrollments")
    assert fresh.status_code == 201 and fresh.json()["runner_id"] == rotated["runner_id"]
    assert plain.post(f"/_seed/runners/{retired['runner_id']}/retire", json={}).status_code == 200

    def refusal(headers: dict[str, str]) -> tuple[int, dict[str, object]]:
        resp = plain.get("/api/fleet/identity", headers=headers)
        if resp.status_code == 200:
            return resp.status_code, resp.json()
        assert resp.headers["content-type"] == "application/problem+json"
        body = resp.json()
        assert {k: body[k] for k in ("type", "title", "detail", "instance", "status")} == {
            "type": "urn:blizzard:problem:runner-identity",
            "title": "Runner identity refused",
            "detail": "runner identity refused",
            "instance": "/api/fleet/identity",
            "status": 401,
        }
        return resp.status_code, {k: body[k] for k in ("reason", "runner_id")}

    assert refusal({}) == (401, {"reason": "missing", "runner_id": None})
    assert refusal(_bearer("never-issued")) == (401, {"reason": "unknown", "runner_id": None})
    assert refusal(_bearer(rotated["token"])) == (401, {"reason": "revoked", "runner_id": rotated["runner_id"]})
    assert refusal(_bearer(retired["token"])) == (401, {"reason": "retired", "runner_id": retired["runner_id"]})
    assert refusal(_bearer(fresh.json()["token"]))[0] == 200


def test_identity_legacy_refusal_expires_only_on_refusal(client: TestClient) -> None:
    plain = TestClient(client.app)
    added = _add(client)
    plain.post("/_levers/legacy_identity_refusals", json={"remaining": 1})
    assert plain.get("/api/fleet/identity", headers=_bearer(added["token"])).status_code == 200
    legacy = plain.get("/api/fleet/identity")
    assert legacy.headers["content-type"] == "application/json"
    assert legacy.json() == {"reason": "missing", "runner_id": None}
    assert plain.get("/api/fleet/identity").headers["content-type"] == "application/problem+json"


def test_a_revoked_token_is_refused_on_every_fleet_call(client: TestClient) -> None:
    added = _add(client)
    assert TestClient(client.app).post(f"/_seed/runners/{added['runner_id']}/token-revocations").status_code == 200

    refused = client.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer(added["token"]))

    assert (refused.status_code, refused.json()["detail"]) == (401, "bearer token has been revoked")
    assert refused.json()["type"] == "urn:blizzard:problem:authentication-revoked"


def test_the_seed_pause_brakes_a_runner_until_released_and_refuses_an_id_never_added(client: TestClient) -> None:
    chunk_id = _seed(client)
    register_runner(_service(client), "r1")
    plain = TestClient(client.app)

    assert plain.post("/_seed/runners/r1/pause").json() == {"paused": True, "runner_id": "r1"}
    braked = _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"})
    assert (braked.status_code, braked.json()["detail"]) == (403, "runner is paused at the hub")
    assert plain.post("/_seed/runners/r1/pause", params={"paused": "false"}).json()["paused"] is False
    assert _claim(client, {"chunk_id": chunk_id, "runner_id": "r1"}).status_code == 201

    unknown = plain.post("/_seed/runners/rn_never_added/pause")
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "unknown runner rn_never_added"})


def test_enrolling_a_retired_or_unknown_runner_is_refused(client: TestClient) -> None:
    plain = TestClient(client.app)
    retired = _add(client)
    plain.post(f"/_seed/runners/{retired['runner_id']}/retire", json={})

    for path, status in [
        (f"/api/runners/{retired['runner_id']}/enrollments", 409),
        ("/api/runners/rn_unknown/enrollments", 404),
    ]:
        modern = plain.post(path)
        assert modern.status_code == status
        assert modern.headers["content-type"] == "application/json"
        assert set(modern.json()) == {"detail"}
        plain.post("/_levers/legacy_read_refusals", json={"remaining": 1})
        legacy = plain.post(path)
        assert legacy.status_code == status
        assert legacy.headers["content-type"] == "application/json"
        assert legacy.json() == {"detail": modern.json()["detail"]}


def test_a_hub_reset_leaves_every_token_a_runner_holds_unknown(client: TestClient) -> None:
    added = _add(client)
    plain = TestClient(client.app)

    plain.post("/_seed/reset")

    body = plain.get("/api/fleet/identity", headers=_bearer(added["token"])).json()
    assert {k: body[k] for k in ("reason", "runner_id")} == {
        "reason": "unknown",
        "runner_id": None,
    }


# --- tenants: the registry, the runner's tenant, X-Blizzard-Tenant ----------------


def _tenant_header(tenant_id: str) -> dict[str, str]:
    return {"X-Blizzard-Tenant": tenant_id}


def _seed_tenant(client: TestClient, name: str, **pinned: str) -> str:
    created = TestClient(client.app).post("/_seed/tenants", json={"name": name, **pinned})
    assert created.status_code == 201, created.text
    return created.json()["tenant_id"]


def test_a_seeded_tenant_gets_a_minted_tenant_id_and_a_pinned_one_is_taken_once(client: TestClient) -> None:
    plain = TestClient(client.app)

    minted = _seed_tenant(client, "acme")
    pinned = plain.post("/_seed/tenants", json={"name": "globex", "tenant_id": "ten_pinned"})
    taken = plain.post("/_seed/tenants", json={"name": "again", "tenant_id": "ten_pinned"})

    assert minted.startswith("ten_") and len(minted) == len("ten_") + 26
    assert pinned.json() == {"tenant_id": "ten_pinned", "name": "globex"}
    assert taken.status_code == 409
    assert plain.post("/_seed/tenants", json={"name": "  "}).status_code == 422


def test_add_acts_in_the_tenant_the_header_names_and_registration_and_identity_answer_it(
    client: TestClient,
) -> None:
    acme = _seed_tenant(client, "acme")
    plain = TestClient(client.app)
    added = plain.post("/api/runners", json={"name": "r-acme"}, headers=_tenant_header(acme)).json()

    registered = plain.post(
        "/api/fleet/runners", json={"name": "r-acme", "workspace_id": "ws"}, headers=_bearer(added["token"])
    )
    identity = plain.get("/api/fleet/identity", headers=_bearer(added["token"]))

    assert (registered.json()["tenant_id"], registered.json()["tenant_name"]) == (acme, "acme")
    assert (identity.json()["tenant_id"], identity.json()["tenant_name"]) == (acme, "acme")


def test_add_with_no_header_acts_in_the_only_tenant_and_with_several_answers_409(client: TestClient) -> None:
    plain = TestClient(client.app)
    only = _add(client)
    assert plain.get("/api/fleet/identity", headers=_bearer(only["token"])).json()["tenant_id"] == FIRST_TENANT_ID

    _seed_tenant(client, "acme")
    ambiguous = plain.post("/api/runners", json={"name": "r"})

    assert ambiguous.status_code == 409
    assert ambiguous.json()["detail"]["code"] == "tenant_required"


def test_add_naming_a_tenant_no_tenant_holds_answers_404_and_adds_nothing(client: TestClient) -> None:
    plain = TestClient(client.app)

    unknown = plain.post("/api/runners", json={"name": "r"}, headers=_tenant_header("ten_never_minted"))
    by_name = plain.post("/api/runners", json={"name": "r"}, headers=_tenant_header(FIRST_TENANT_NAME))

    assert (unknown.status_code, unknown.json()["detail"]) == (404, "no such tenant")
    assert (by_name.status_code, by_name.json()["detail"]) == (404, "no such tenant")
    assert _service(client).state.list_runners() == []


def test_a_fleet_call_naming_another_tenant_is_refused_400_and_its_own_is_accepted(client: TestClient) -> None:
    added = _add(client)
    acme = _seed_tenant(client, "acme")
    plain = TestClient(client.app)

    foreign = plain.post(
        "/api/fleet/runners", json={"workspace_id": "ws"}, headers={**_bearer(added["token"]), **_tenant_header(acme)}
    )
    unknown = plain.get(
        "/api/fleet/queue/peek", headers={**_bearer(added["token"]), **_tenant_header("ten_never_minted")}
    )
    own = plain.post(
        "/api/fleet/runners",
        json={"workspace_id": "ws"},
        headers={**_bearer(added["token"]), **_tenant_header(FIRST_TENANT_ID)},
    )

    detail = "X-Blizzard-Tenant names a tenant other than the presented credential's"
    assert (foreign.status_code, foreign.json()["detail"]) == (400, detail)
    assert (unknown.status_code, unknown.json()["detail"]) == (400, detail)
    assert own.status_code == 201 and own.json()["first_registration"] is True


def test_an_unresolved_token_is_refused_401_before_the_header_is_read(client: TestClient) -> None:
    refused = TestClient(client.app).get(
        "/api/fleet/queue/peek", headers={**_bearer("never-issued"), **_tenant_header("ten_other")}
    )

    assert refused.status_code == 401


def test_the_identity_route_reads_no_tenant_header(client: TestClient) -> None:
    added = _add(client)
    acme = _seed_tenant(client, "acme")

    answer = TestClient(client.app).get(
        "/api/fleet/identity", headers={**_bearer(added["token"]), **_tenant_header(acme)}
    )

    assert answer.status_code == 200 and answer.json()["tenant_id"] == FIRST_TENANT_ID


def test_a_renamed_tenant_reaches_its_runner_on_the_next_registration(client: TestClient) -> None:
    added = _add(client)
    plain = TestClient(client.app)

    renamed = plain.patch(f"/_seed/tenants/{FIRST_TENANT_ID}", json={"name": "acme"})
    tick = plain.post("/api/fleet/runners", json={"workspace_id": "ws"}, headers=_bearer(added["token"]))

    assert renamed.json() == {"tenant_id": FIRST_TENANT_ID, "name": "acme"}
    assert (tick.json()["tenant_id"], tick.json()["tenant_name"]) == (FIRST_TENANT_ID, "acme")
    assert plain.patch("/_seed/tenants/ten_never_minted", json={"name": "x"}).status_code == 404


def test_enrolling_a_runner_of_another_tenant_answers_404_like_an_unknown_one(client: TestClient) -> None:
    added = _add(client)
    acme = _seed_tenant(client, "acme")
    plain = TestClient(client.app)

    across = plain.post(f"/api/runners/{added['runner_id']}/enrollments", headers=_tenant_header(acme))
    own = plain.post(f"/api/runners/{added['runner_id']}/enrollments", headers=_tenant_header(FIRST_TENANT_ID))

    assert across.status_code == 404
    assert across.json()["detail"] == f"unknown runner {added['runner_id']}"
    assert set(across.json()) == {"detail"}
    assert own.status_code == 201


def test_a_seeded_runner_lands_in_the_tenant_it_names_and_an_unknown_one_is_refused_404(client: TestClient) -> None:
    acme = _seed_tenant(client, "acme")
    plain = TestClient(client.app)

    seeded = plain.post("/_seed/runners", json={"name": "r", "runner_id": "r-acme", "token": "t", "tenant_id": acme})
    unknown = plain.post("/_seed/runners", json={"name": "r", "tenant_id": "ten_never_minted"})

    assert seeded.status_code == 201
    assert plain.get("/api/fleet/identity", headers=_bearer("t")).json()["tenant_id"] == acme
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "no such tenant"})


def test_a_hub_reset_returns_the_registry_to_the_first_tenant_under_its_first_name(client: TestClient) -> None:
    plain = TestClient(client.app)
    acme = _seed_tenant(client, "acme")
    plain.patch(f"/_seed/tenants/{FIRST_TENANT_ID}", json={"name": "renamed"})

    plain.post("/_seed/reset")

    gone = plain.post("/api/runners", json={"name": "r"}, headers=_tenant_header(acme))
    added = plain.post("/api/runners", json={"name": "r"})
    assert gone.status_code == 404
    assert added.status_code == 201
    identity = plain.get("/api/fleet/identity", headers=_bearer(added.json()["token"])).json()
    assert (identity["tenant_id"], identity["tenant_name"]) == (FIRST_TENANT_ID, FIRST_TENANT_NAME)


@pytest.mark.parametrize(
    ("model", "capabilities", "ineligible"),
    [
        (["opus", "openai/gpt-5"], [("h1", ("claude-*",)), ("h2", ("openai/*",))], False),
        (["opus", "openai/gpt-5"], [("h1", ("opus",)), ("h2", ())], False),
        (["gemini/pro"], [("h1", ("claude-*",)), ("h2", ("openai/*",))], True),
        (["opus"], [("h1", ()), ("h2", ())], True),
        (["blizzard:frontier"], [("h1", ("*",)), ("h2", ("*",))], True),
    ],
    ids=["pattern-match", "exact-match", "no-pattern-match", "no-patterns-reported", "wildcard-never-meets-a-tier"],
)
def test_a_supported_models_pattern_satisfies_a_strict_native_entry(
    model: list[str], capabilities: list[tuple[str, tuple[str, ...]]], ineligible: bool
) -> None:
    from blizzard_mock.mock_hub.domain.matching import capability_ineligible
    from blizzard_mock.mock_hub.domain.state import RunnerCapability

    chunk = _chunk_state(default_harnesses=["h1", "h2"], default_model=model)
    reported = [RunnerCapability(harness_id=h, supported_models=patterns) for h, patterns in capabilities]

    assert capability_ineligible(chunk, "build", reported) is ineligible
