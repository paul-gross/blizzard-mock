"""Unit + component coverage for the mock runner (``blizzard-mock:unit-test``).

The mock runner is a *driver*: it performs the runner's outbound protocol against a hub.
These tests wire it to an **in-process mock hub** (over ``httpx.ASGITransport`` — no
network) and drive it through the driver's own control API (a ``TestClient`` over the mock
runner app), asserting the happy path and **each of the eight runner-side levers** — the
misbehaviours a hub-under-test must reject or absorb. For legacy agent nodes the mock hub does not itself
validate the route capability token (``stale_route_token``/``omit_route_token``)
— that check belongs to the real hub, exercised in ``blizzard``'s own
``tests/service/`` tier — so those two levers are asserted here at the driver level
(``held(...).last_submission``), proving what the mock runner *presents* rather than how
a hub reacts to it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from blizzard_mock.clock import FixedClock
from blizzard_mock.harness_identity import OPENCODE_HARNESS_ID
from blizzard_mock.mock_hub.app import create_app as create_hub_app
from blizzard_mock.mock_hub.domain.models import DEFAULT_PROJECT_NAME, DEFAULT_PROJECT_SLUG, FIRST_PROJECT_ID
from blizzard_mock.mock_hub.domain.service import MockHubService
from blizzard_mock.mock_hub.domain.state import FIRST_TENANT_ID, FIRST_TENANT_NAME
from blizzard_mock.mock_runner.app import bootstrap_token
from blizzard_mock.mock_runner.app import create_app as create_runner_app
from blizzard_mock.mock_runner.domain.models import Held
from blizzard_mock.mock_runner.domain.service import MockRunnerService
from blizzard_mock.mock_runner.internal.httpx_gateway import HttpxHubGateway
from tests.fleet_client import FleetClient, add_runner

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
}


@pytest.fixture
def stack() -> tuple[TestClient, TestClient]:
    """A mock hub + a mock runner driving it in-process (no network). The driver holds the token
    of a runner added at the hub under the pinned id ``runner-mock``; the test's own hub client
    presents that runner's token on its fleet reads."""
    hub_app = create_hub_app(clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC)))
    hub_client = FleetClient(hub_app, default_runner_id="runner-mock")
    token = add_runner(hub_client.service, "runner-mock")
    # The driver's gateway talks to the hub app over its own in-process sync TestClient (a real
    # ``httpx.Client``) — no sockets, no network — presenting only the headers it sets itself.
    gateway = HttpxHubGateway(TestClient(hub_app), token=token)
    runner_app = create_runner_app(gateway=gateway, clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC)))
    return hub_client, TestClient(runner_app)


def _seed(hub: TestClient) -> str:
    return hub.post("/_seed/chunk", json=_SPEC).json()["chunk_id"]


def _claim(runner: TestClient, chunk_id: str) -> dict[str, Any]:
    """Claim as a live runner does: registered first, since the hub refuses an unregistered
    claimant."""
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    return runner.post("/_drive/claim", json={"chunk_id": chunk_id}).json()


def _held(runner: TestClient, chunk_id: str) -> Held | None:
    """The driver's own held-lease record — introspection the ``TestClient`` surface
    doesn't expose, for asserting exactly what a route-token lever made it submit."""
    service = cast("MockRunnerService", cast(FastAPI, runner.app).state.service)
    return service.held(chunk_id)


# --- happy path -------------------------------------------------------------


def test_shell_only_peek_still_matches_reachable_agents(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    agent = _seed(hub)
    graph = {
        "entry": "verify",
        "nodes": {
            "verify": {"mode": "shell", "checks": [], "choices": [{"name": "pass", "to": "review"}]},
            "review": {"executor": "runner", "prompt": "Review"},
        },
    }
    mixed = hub.post("/_seed/chunk", json=graph).json()["chunk_id"]
    snapshot = {"shell_checks": True, "capabilities": _DEFAULT_CAPABILITY}
    runner.post("/_drive/register", json=snapshot).raise_for_status()
    path = "/_drive/peek-matched"
    assert runner.post(path, json=snapshot).json()["response"]["entries"][0]["chunk_id"] == agent
    filtered = {**snapshot, "shell_only": True}
    (entry,) = runner.post(path, json=filtered).json()["response"]["entries"]
    assert entry["chunk_id"] == mixed and entry["shell_node"] and entry["position"] == 1
    assert not runner.post(path, json={**filtered, "capabilities": []}).json()["response"]["entries"]


def test_shell_revisit_rotates_the_lease_and_fences_report_delivery(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    node = {
        "mode": "shell",
        "checks": [],
        "choices": [{"name": "pass", "to": "done"}, {"name": "fail", "to": "verify"}],
    }
    chunk = hub.post("/_seed/chunk", json={"entry": "verify", "nodes": {"verify": node}}).json()["chunk_id"]
    runner.post("/_drive/register", json={"shell_checks": True, "capabilities": []})
    claim = runner.post("/_drive/claim", json={"chunk_id": chunk, "shell_checks": True}).json()
    assert claim["claimed"]
    hub.post("/_levers/pinned_graph_missing", json={"chunk_id": chunk, "remaining": 1}).raise_for_status()
    broken = runner.post("/_drive/check-plan", json={"chunk_id": chunk}).json()
    assert broken["status"] == 500
    assert broken["response"]["type"] == "urn:blizzard:problem:unreadable-check-config"
    plan = runner.post("/_drive/check-plan", json={"chunk_id": chunk}).json()
    assert plan["response"]["candidates"] == [] and plan["response"]["timeout_seconds"] == 1800
    gate = runner.post("/_drive/decide", json={"chunk_id": chunk, "choice": "pass"}).json()
    assert gate["response"]["outcome"] == "failure"
    assert runner.post("/_drive/check-plan", json={"chunk_id": chunk}).json()["status"] == 200

    result = {
        "repository_id": None,
        "repository_name": None,
        "repository_slug": None,
        "slug": "test",
        "timed_out": True,
        "exit_code": None,
        "passed": False,
        "stdout": {"text": "", "truncated": False},
        "stderr": {"text": "timeout", "truncated": False},
    }
    content = json.dumps({"version": 1, "summary": "0/1 checks passed", "outcome": "fail", "results": [result]})
    body = {
        "chunk_id": chunk,
        "choice": "fail",
        "artifacts": [{"name": "check-report", "kind": "asset", "content": content}],
    }
    runner.post("/_drive/register", json={"shell_checks": False, "capabilities": []}).raise_for_status()
    for endpoint, payload in (("check-plan", {"chunk_id": chunk}), ("complete", body)):
        refused = runner.post(f"/_drive/{endpoint}", json=payload).json()
        assert refused["status"] == 409 and refused["response"]["type"] == "urn:blizzard:problem:claim-incompatible"
    runner.post("/_drive/register", json={"shell_checks": True, "capabilities": []}).raise_for_status()
    assert runner.post("/_drive/check-plan", json={"chunk_id": chunk}).json()["status"] == 200
    for lever in ("omit_route_token", "stale_route_token", "stale_epoch"):
        runner.post(f"/_levers/{lever}", json={"chunk_id": chunk, "remaining": 1}).raise_for_status()
        assert runner.post("/_drive/complete", json=body).json()["response"]["outcome"] == "failure"
    runner.post("/_levers/replay", json={"chunk_id": chunk}).raise_for_status()
    applied = runner.post("/_drive/complete", json=body).json()
    assert applied["response"]["outcome"] == applied["replayed"]["response"]["outcome"] == "next"
    service = cast("MockHubService", cast(FastAPI, hub.app).state.service)
    state = service.state.get_chunk(chunk)
    assert state and len(state.history) == 1
    assert [(row.node_id, row.epoch, row.content) for row in state.shell_reports] == [("verify", 1, content)]
    assert state.latest_epoch == 2 and state.shell_lease_id != claim["lease_id"]
    stale = runner.post("/_drive/check-plan", json={"chunk_id": chunk, "lease_id": claim["lease_id"]}).json()
    assert stale["status"] == 409 and stale["response"]["type"] == "urn:blizzard:problem:stale-check-attempt"
    assert runner.post("/_drive/check-plan", json={"chunk_id": chunk}).json()["status"] == 200


def _shell_report(exit_code: int) -> str:
    passed = exit_code == 0
    result = {
        "repository_id": None,
        "repository_name": None,
        "repository_slug": None,
        "slug": "test",
        "timed_out": False,
        "exit_code": exit_code,
        "passed": passed,
        "stdout": {"text": "untrusted output", "truncated": False},
        "stderr": {"text": "", "truncated": False},
    }
    return json.dumps(
        {
            "version": 1,
            "summary": f"{int(passed)}/1 checks passed",
            "outcome": "pass" if passed else "fail",
            "results": [result],
        }
    )


def test_shell_evidence_stream_bound() -> None:
    from blizzard_mock.mock_hub.domain.shell import validated_report

    for text in ("a" * 8192, "é" * 4096, "\ufffd" * 8192):
        content = _shell_report(0).replace("untrusted output", text)
        artifact: dict[str, object] = {"name": "check-report", "kind": "asset", "content": content}
        assert validated_report([artifact], "pass") == content
        artifact["content"] = content.replace(text, text + "x")
        assert validated_report([artifact], "pass") is None


def test_delayed_shell_replay_keeps_original_arrival_and_evidence(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    graph = {
        "entry": "verify",
        "nodes": {
            "verify": {
                "mode": "shell",
                "checks": ["test"],
                "choices": [{"name": choice, "to": "review"} for choice in ("pass", "fail")],
            },
            "review": {
                "prompt": "Review",
                "choices": [{"name": "again", "to": "verify"}, {"name": "finish", "to": "done"}],
            },
        },
    }
    chunk = hub.post("/_seed/chunk", json=graph).json()["chunk_id"]
    path = f"/api/fleet/chunks/{chunk}"
    runner.post("/_drive/register", json={"shell_checks": True})
    assert runner.post("/_drive/claim", json={"chunk_id": chunk, "shell_checks": True}).json()["claimed"]
    reports = [_shell_report(1), _shell_report(0)]
    deliveries: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for epoch, content, choice, next_choice in [(1, reports[0], "fail", "again"), (3, reports[1], "pass", "finish")]:
        body = {
            "chunk_id": chunk,
            "choice": choice,
            "artifacts": [{"name": "check-report", "kind": "asset", "content": content}],
        }
        accepted = runner.post("/_drive/complete", json=body).json()["response"]
        held = _held(runner, chunk)
        assert held is not None
        deliveries.append((held.last_submission, accepted))
        arrival = accepted["next_envelope"]
        assert arrival["node"]["node_id"] == "review" and arrival["epoch"] == epoch
        for envelope in (arrival, hub.get(f"{path}/envelope").json()):
            (artifact,) = envelope["artifacts"]
            assert artifact["node_name"] == "verify" and artifact["name"] == "check-report"
            assert artifact["epoch"] == epoch and artifact["content"] == content
            assert envelope["prompt"].startswith(f"Review\n\nRead the check-report from verify at epoch {epoch}:")
            assert f"artifact get check-report --node verify --epoch {epoch} --content" in envelope["prompt"]
            assert "untrusted output" not in envelope["prompt"]
        moved = runner.post("/_drive/complete", json={"chunk_id": chunk, "choice": next_choice}).json()["response"]
        if next_choice == "again":
            assert moved["next_envelope"]["prompt"] is None
        else:
            assert moved["outcome"] == "done"
        for submission, original in deliveries:
            assert hub.post(f"{path}/completions", json=submission).json() == original
    detail = hub.get(path).json()
    assert detail["terminal"] and len(detail["history"]) == 4
    assert [(a["key"], a["content"]) for a in detail["artifacts"]] == [
        ("verify.check-report.1", reports[0]),
        ("verify.check-report.3", reports[1]),
    ]


@pytest.mark.parametrize("field", ["version", "exit_code", "truncated"])
def test_duplicate_report_keys_are_refused_at_every_level(stack: tuple[TestClient, TestClient], field: str) -> None:
    hub, runner = stack
    node = {"mode": "shell", "checks": ["test"], "choices": [{"name": "pass", "to": "done"}]}
    chunk = hub.post("/_seed/chunk", json={"entry": "verify", "nodes": {"verify": node}}).json()["chunk_id"]
    runner.post("/_drive/register", json={"shell_checks": True})
    assert runner.post("/_drive/claim", json={"chunk_id": chunk, "shell_checks": True}).json()["claimed"]
    key = f'"{field}":'
    # Last-value-wins decoding would recover a valid report.
    duplicate = _shell_report(0).replace(key, f"{key} null, {key}", 1)
    body = {
        "chunk_id": chunk,
        "choice": "pass",
        "artifacts": [{"name": "check-report", "kind": "asset", "content": duplicate}],
    }
    assert runner.post("/_drive/complete", json=body).json()["response"]["outcome"] == "failure"
    detail = hub.get(f"/api/fleet/chunks/{chunk}").json()
    assert detail["current_node_id"] == "verify" and not detail["artifacts"]


def test_driver_claims_and_completes_over_the_wire(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    assert runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()["status"] == 201
    assert runner.post("/_drive/peek").json()["response"]["entries"][0]["chunk_id"] == chunk_id

    claim = _claim(runner, chunk_id)
    assert claim["claimed"] is True and claim["from_node_id"] == "build" and claim["epoch"] == 1
    # the driver reported lease.minted, so the hub's fence advanced.
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["latest_epoch"] == 1

    step1 = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert step1["response"]["outcome"] == "next"  # build -> review, accepted over the wire
    step2 = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert step2["response"]["outcome"] == "hub_node_taken"  # review -> deliver hub node
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["status"] == "done"


def test_driver_can_assert_a_capability_snapshot_on_registration(stack: tuple[TestClient, TestClient]) -> None:
    """The driver can drive a registration asserting an arbitrary capability
    snapshot, with no real harness adapter behind it, and the hub reads it back stored."""
    hub, runner = stack
    reg = runner.post(
        "/_drive/register",
        json={
            "capabilities": [
                {"harness_id": "claude_code", "version": "1.0.0", "tiers": ["blizzard:frontier"], "default": True}
            ]
        },
    )
    assert reg.json()["status"] == 201

    service = cast("MockHubService", cast(FastAPI, hub.app).state.service)
    row = service.runner_view("runner-mock")
    assert row is not None
    assert len(row.capabilities) == 1
    capability = row.capabilities[0]
    assert capability.harness_id == "claude_code"
    assert capability.version == "1.0.0"
    assert capability.tiers == ["blizzard:frontier"]
    assert capability.default is True


def _seed_harness_chunk(hub: TestClient, harness_id: str) -> str:
    resp = hub.post(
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
    return resp.json()["chunk_id"]


_DEFAULT_CAPABILITY = [{"harness_id": "claude_code", "default": True}]


def test_drive_peek_matched_returns_the_capability_matched_entry(stack: tuple[TestClient, TestClient]) -> None:
    """The driver's own capabilities/policy are sent on the
    matched verb, and the first workable entry (skipping an ineligible head) comes back."""
    hub, runner = stack
    _seed_harness_chunk(hub, "special_harness")
    workable = _seed(hub)
    assert runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()["status"] == 201

    resp = runner.post("/_drive/peek-matched", json={"capabilities": _DEFAULT_CAPABILITY})
    body = resp.json()
    assert body["status"] == 200, body
    assert [e["chunk_id"] for e in body["response"]["entries"]] == [workable]


def test_drive_peek_matched_opts_in_to_targets_and_the_claim_echoes_them(
    stack: tuple[TestClient, TestClient],
) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    assert runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()["status"] == 201
    hub.post("/_captured/reset")

    runner.post("/_drive/peek-matched", json={"capabilities": _DEFAULT_CAPABILITY})
    assert runner.post("/_drive/claim", json={"chunk_id": chunk_id}).json()["claimed"] is True

    requests = hub.get("/_captured").json()["requests"]
    [peek] = [r for r in requests if r["path"] == "/api/fleet/queue/peek"]
    [claim] = [r for r in requests if r["path"] == "/api/fleet/routes"]
    assert peek["body"]["repository_targets"] is True
    assert claim["body"]["repository_targets"] == []


def test_drive_peek_matched_hold_yields_nothing_at_an_unusable_head(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    _seed_harness_chunk(hub, "special_harness")
    _seed(hub)
    assert runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()["status"] == 201

    resp = runner.post("/_drive/peek-matched", json={"capabilities": _DEFAULT_CAPABILITY, "policy": "hold"})
    body = resp.json()
    assert body["status"] == 200, body
    assert body["response"]["entries"] == []


def test_drive_peek_matched_is_refused_when_tokenless(stack: tuple[TestClient, TestClient]) -> None:
    """``enrolled=False`` presents no token, so the hub refuses the matched verb 401 — and, like the
    real runner's ``IHubClient.peek_queue``, the driver sends no other peek after it."""
    hub, runner = stack
    _seed(hub)
    assert runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()["status"] == 201
    hub.post("/_captured/reset")

    body = runner.post("/_drive/peek-matched", json={"enrolled": False}).json()

    assert body["status"] == 401, body
    sent = [(r["method"], r["path"]) for r in hub.get("/_captured").json()["requests"]]
    assert sent == [("POST", "/api/fleet/queue/peek")]


def test_drive_peek_matched_answers_a_driver_that_has_not_registered_yet(
    stack: tuple[TestClient, TestClient],
) -> None:
    """The matched peek needs only a token the hub issued — an added runner that has never
    registered is answered, as the real verb answers any resolved principal."""
    hub, runner = stack
    chunk_id = _seed(hub)

    body = runner.post("/_drive/peek-matched", json={"capabilities": _DEFAULT_CAPABILITY}).json()

    assert body["status"] == 200, body
    assert [e["chunk_id"] for e in body["response"]["entries"]] == [chunk_id]


def test_driver_learns_its_runner_id_from_its_first_registration(stack: tuple[TestClient, TestClient]) -> None:
    """The driver sends no id — its token names it — and holds the one the hub answers."""
    _hub, runner = stack
    service = cast("MockRunnerService", cast(FastAPI, runner.app).state.service)
    assert service.runner_id is None

    reply = runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()

    assert reply["response"] == {
        "runner_id": "runner-mock",
        "runner_name": "runner-mock",
        "first_registration": True,
        "bindings": None,
        "subscription": None,
        "subscription_unrostered": False,
        "tenant_id": FIRST_TENANT_ID,
        "tenant_name": FIRST_TENANT_NAME,
        "projects": [
            {
                "entry": FIRST_PROJECT_ID,
                "project_id": FIRST_PROJECT_ID,
                "slug": DEFAULT_PROJECT_SLUG,
                "name": DEFAULT_PROJECT_NAME,
                "color": None,
                "claimable": False,
            }
        ],
        "hub_version": "0.2.0",
        "window": {"floor": "0.2", "ceiling": "0.2"},
    }
    assert service.runner_id == "runner-mock"


def test_a_driver_with_no_token_adds_itself_at_the_hub() -> None:
    """With no token configured, the driver adds itself through ``POST /api/runners`` before it
    serves, as ``blizzard runner init`` does, and presents the minted token from then on."""
    hub_app = create_hub_app(clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC)))
    plain = TestClient(hub_app)

    token = bootstrap_token(plain, name="r-fresh")

    identity = plain.get("/api/fleet/identity", headers={"Authorization": f"Bearer {token}"}).json()
    assert identity["runner_name"] == "r-fresh" and identity["runner_id"].startswith("rn_")


def test_driver_absorbs_a_dependency_unmet_claim_denial(stack: tuple[TestClient, TestClient]) -> None:
    """The hub's ``dependency_unmet`` lever denies the claim with a 409
    the driver has no special case for — it reports the denial back like any other
    non-201 claim response rather than raising."""
    hub, runner = stack
    chunk_id = _seed(hub)
    hub.post(
        "/_levers/dependency_unmet",
        json={"chunk_id": chunk_id, "payload": {"prerequisite_chunk_id": "ch_prereq"}},
    )

    claim = _claim(runner, chunk_id)

    assert claim["claimed"] is False
    assert claim["status"] == 409
    assert claim["refusal"] == "dependency"
    assert "prerequisite_chunk_id" not in claim["response"]


@pytest.mark.parametrize(
    ("body", "media"),
    [
        ({"detail": "blocked", "prerequisite_chunk_id": "ch_1"}, "application/json"),
        (
            {
                "type": "urn:blizzard:problem:claim-dependency",
                "title": 42,
                "detail": "blocked",
                "instance": "/api/fleet/routes",
                "prerequisite_chunk_id": "ch_1",
            },
            "application/problem+json",
        ),
        ({"type": "urn:example:unknown", "detail": "blocked", "status": "done"}, "application/problem+json"),
    ],
)
def test_driver_reports_refusals_without_reinterpreting_them(body: dict[str, object], media: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json=body, headers={"content-type": media, "retry-after": "5"})

    gateway = HttpxHubGateway(
        httpx.Client(transport=httpx.MockTransport(respond), base_url="http://hub"), token="token"
    )
    runner = TestClient(create_runner_app(gateway=gateway, clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC))))
    result = runner.post("/_drive/claim", json={"chunk_id": "ch_1"}).json()
    assert result == {
        "claimed": False,
        "status": 409,
        "response": body,
        "headers": {"content-type": media, "retry-after": "5"},
        "refusal": "unexpected",
    }


@pytest.mark.parametrize(
    ("status", "kind", "fields", "expected"),
    [
        (409, "claim-terminal", {"chunk_status": "done"}, "terminal"),
        (409, "claim-not-ready", {"chunk_status": "paused"}, "terminal"),
        (409, "claim-dependency", {"prerequisite_chunk_id": "ch_p"}, "dependency"),
        (409, "claim-incompatible", {"reason": "capability"}, "incompatible"),
        (409, "claim-conflict", {"held_by_runner_id": "rn_1"}, "conflict"),
        (403, "claim-paused", {"runner_id": "rn_1"}, "paused"),
        (403, "claim-runner-retired", {"runner_id": "rn_1"}, "paused"),
        (403, "claim-runner-unregistered", {"runner_id": "rn_1"}, "paused"),
        (403, "claim-runner-version-refused", {"runner_id": "rn_1"}, "paused"),
    ],
)
@pytest.mark.parametrize("typed", [True, False])
def test_claim_refusal_classification(
    status: int, kind: str, fields: dict[str, object], expected: str, typed: bool
) -> None:
    body = {"title": "Denied", "detail": "refused", "instance": "/api/fleet/routes", "status": status, **fields}
    if typed:
        body["type"] = f"urn:blizzard:problem:{kind}"
    gateway = HttpxHubGateway(
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body)), base_url="http://hub"
        ),
        token="token",
    )
    runner = TestClient(create_runner_app(gateway=gateway, clock=FixedClock(datetime(2026, 7, 13, tzinfo=UTC))))
    result = runner.post("/_drive/claim", json={"chunk_id": "ch_1"}).json()
    assert result["refusal"] == (expected if typed else "unexpected")
    assert result["response"] == body


def test_claim_refusal_requires_canonical_type() -> None:
    from blizzard_mock.mock_runner.internal.claim_refusal import classify_claim_refusal

    body = {
        "title": "Denied",
        "detail": "denied",
        "instance": "/api/fleet/routes",
        "status": 409,
        "chunk_status": "done",
        "prerequisite_chunk_id": "ch_p",
    }
    assert classify_claim_refusal(409, body) == "unexpected"
    assert classify_claim_refusal(409, {**body, "type": "urn:blizzard:problem:claim-dependency"}) == "dependency"
    assert classify_claim_refusal(409, {**body, "type": None}) == "unexpected"
    assert classify_claim_refusal(403, {**body, "type": "urn:blizzard:problem:claim-dependency"}) == "dependency"
    assert classify_claim_refusal(409, {"type": "urn:blizzard:problem:claim-dependency"}) == "unexpected"


@pytest.mark.parametrize(
    ("transport", "expected"), [(200, "unexpected"), (302, "dependency"), (403, "dependency"), (500, "unexpected")]
)
@pytest.mark.parametrize("body_status", [403, 409])
def test_claim_refusal_dispatches_by_type(transport: int, expected: str, body_status: int) -> None:
    from blizzard_mock.mock_runner.internal.claim_refusal import classify_claim_refusal

    body = {
        "type": "urn:blizzard:problem:claim-dependency",
        "title": "Denied",
        "detail": "denied",
        "instance": "/api/fleet/routes",
        "status": body_status,
    }
    assert classify_claim_refusal(transport, body) == expected


@pytest.mark.parametrize("status", [None, "invalid", [], {}])
def test_claim_refusal_rejects_invalid_body_status(status: object) -> None:
    from blizzard_mock.mock_runner.internal.claim_refusal import classify_claim_refusal

    body = {
        "type": "urn:blizzard:problem:claim-dependency",
        "title": "Denied",
        "detail": "denied",
        "instance": "/api/fleet/routes",
    }
    assert classify_claim_refusal(409, body) == "unexpected"
    assert classify_claim_refusal(409, {**body, "status": status}) == "unexpected"


def test_driver_absorbs_a_claim_incompatible_denial(stack: tuple[TestClient, TestClient]) -> None:
    """A claim the hub denies for capability incompatibility is reported
    back like any other non-201 claim response — the driver has no special case for this
    denial either."""
    hub, runner = stack
    chunk_id = _seed_harness_chunk(hub, "special_harness")
    assert runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY}).json()["status"] == 201

    claim = runner.post("/_drive/claim", json={"chunk_id": chunk_id}).json()

    assert claim["claimed"] is False
    assert claim["status"] == 409
    assert claim["refusal"] == "incompatible"
    assert "incompatible_runner_id" not in claim["response"]


def test_drive_claim_next_reaches_past_a_marked_head_by_default(stack: tuple[TestClient, TestClient]) -> None:
    """``/_drive/claim-next`` peeks, then reach-ahead (the default) claims
    the first unmarked entry rather than the marked head."""
    hub, runner = stack
    blocked_id = _seed(hub)
    open_id = _seed(hub)
    hub.post(
        "/_levers/dependency_unmet",
        json={"chunk_id": blocked_id, "payload": {"prerequisite_chunk_id": "ch_prereq"}},
    )

    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    claim = runner.post("/_drive/claim-next", json={}).json()

    assert claim["claimed"] is True
    assert claim["response"]["chunk_id"] == open_id


def test_drive_claim_next_strict_holds_at_a_marked_head(stack: tuple[TestClient, TestClient]) -> None:
    """``strict=true`` yields no claim at a marked head, even with an unmarked entry
    later in the peeked list — an idle call, not a claim attempt."""
    hub, runner = stack
    blocked_id = _seed(hub)
    _seed(hub)  # an unmarked entry, reachable only under the default
    hub.post(
        "/_levers/dependency_unmet",
        json={"chunk_id": blocked_id, "payload": {"prerequisite_chunk_id": "ch_prereq"}},
    )

    claim = runner.post("/_drive/claim-next", json={"strict": True}).json()

    assert claim["claimed"] is False
    assert hub.get(f"/api/fleet/chunks/{blocked_id}").json()["route"] is None


@pytest.mark.parametrize("strict", [False, True])
def test_drive_claim_next_finds_nothing_when_every_peeked_chunk_is_marked(
    stack: tuple[TestClient, TestClient], strict: bool
) -> None:
    """The exhaustion boundary: every peeked entry marked claims nothing
    under either policy, pinned explicitly rather than left to converge by accident."""
    hub, runner = stack
    for chunk_id in (_seed(hub), _seed(hub)):
        hub.post(
            "/_levers/dependency_unmet",
            json={"chunk_id": chunk_id, "payload": {"prerequisite_chunk_id": "ch_prereq"}},
        )

    claim = runner.post("/_drive/claim-next", json={"strict": strict}).json()

    assert claim["claimed"] is False


def test_lever_catalog_lists_all_nine(stack: tuple[TestClient, TestClient]) -> None:
    _hub, runner = stack
    assert set(runner.get("/_levers").json()["catalog"]) == {
        "delay",
        "drop_ack",
        "conflicting_fact",
        "unreachable",
        "replay",
        "stale_epoch",
        "stale_route_token",
        "omit_route_token",
    }


# --- levers (the hub-under-test observes each misbehaviour over the wire) ----


def test_lever_stale_epoch_is_rejected_by_the_hub(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/stale_epoch", json={"chunk_id": chunk_id})
    out = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert out["response"]["outcome"] == "failure"  # the hub fenced the zombie (D-007)
    assert "stale" in out["response"]["detail"]
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["current_node_id"] == "build"  # no advance


def test_lever_conflicting_fact_is_rejected_by_the_hub(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/conflicting_fact", json={"chunk_id": chunk_id})
    out = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert out["response"]["outcome"] == "failure"  # from_node did not match the hub's current node
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["current_node_id"] == "build"


def test_lever_replay_is_applied_once_by_the_hub(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/replay", json={"chunk_id": chunk_id})
    out = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert out["response"]["outcome"] == "next"  # first delivery advances
    assert out["replayed"]["response"]["outcome"] == "next"  # the duplicate is idempotent (D-090)
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["current_node_id"] == "review"  # advanced exactly once


def test_completion_reason_is_preserved_on_replay(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/replay", json={"chunk_id": chunk_id})
    result = runner.post(
        "/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass", "reason": "ready to review"}
    ).json()
    assert result["response"]["outcome"] == "next"
    held = _held(runner, chunk_id)
    assert held is not None
    assert held.last_submission["reason"] == "ready to review"
    history = hub.get(f"/api/fleet/chunks/{chunk_id}").json()["history"]
    assert len(history) == 1
    assert history[0]["reason"] == "ready to review"
    assert (history[0]["from_node_id"], history[0]["to_node_id"], history[0]["choice_name"]) == (
        "build",
        "review",
        "pass",
    )


@pytest.mark.parametrize(
    ("reason", "flag", "expected"),
    [
        ("x" * 1999 + " ", True, "x" * 1999 + " "),
        ("x" * 1999 + " ", None, "x" * 1999),
        ("  raw reason  ", False, "raw reason"),
        ("  raw reason  ", True, "raw reason"),
        ("   ", True, None),
    ],
)
def test_completion_reason_normalization_and_replay(
    stack: tuple[TestClient, TestClient], reason: str, flag: bool | None, expected: str | None
) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/replay", json={"chunk_id": chunk_id})
    payload: dict[str, Any] = {"chunk_id": chunk_id, "choice": "pass", "reason": reason}
    if flag is not None:
        payload["reason_truncated"] = flag
    result = runner.post("/_drive/complete", json=payload).json()
    assert result["response"]["outcome"] == "next"
    assert result["replayed"]["response"]["outcome"] == "next"
    held = _held(runner, chunk_id)
    assert held is not None
    assert held.last_submission["reason_truncated"] is (flag or False)
    history = hub.get(f"/api/fleet/chunks/{chunk_id}").json()["history"]
    assert len(history) == 1
    assert history[0]["reason"] == expected


def test_rejected_completion_does_not_add_history(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/stale_epoch", json={"chunk_id": chunk_id})
    result = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass", "reason": "too late"}).json()
    assert result["response"]["outcome"] == "failure"
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["history"] == []


def test_seeded_transition_history_is_served(stack: tuple[TestClient, TestClient]) -> None:
    hub, _runner = stack
    history = [
        {
            "from_node_id": "build",
            "to_node_id": "review",
            "choice_name": "pass",
            "epoch": 1,
            "recorded_at": "2026-07-13T00:00:00+00:00",
            "reason": "seeded",
        }
    ]
    chunk_id = hub.post("/_seed/chunk", json={**_SPEC, "history": history}).json()["chunk_id"]
    result = hub.get(f"/api/fleet/chunks/{chunk_id}").json()["history"]
    assert len(result) == 1
    assert result[0]["reason"] == "seeded"


def test_lever_unreachable_leaves_a_claimed_but_unfinished_chunk(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/unreachable", json={"chunk_id": chunk_id})
    out = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert out["drove"] is False and "unreachable" in out["reason"]  # vanished mid-lease
    detail = hub.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["status"] == "running" and detail["current_node_id"] == "build"  # still claimed, unfinished


def test_lever_drop_ack_does_not_advance_the_driver_but_the_hub_applied(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/drop_ack", json={"chunk_id": chunk_id})
    out = runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert out["dropped_ack"] is True and out["status"] == 200
    # the hub applied the transition; the driver just did not advance its held lease.
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["current_node_id"] == "review"


def test_default_completion_presents_the_claims_own_route_token(stack: tuple[TestClient, TestClient]) -> None:
    """Present-valid is the unlevered default: stamped from the claim
    response, mirroring the real runner's stash-and-stamp — no lever needed."""
    hub, runner = stack
    chunk_id = _seed(hub)
    claimed = _claim(runner, chunk_id)
    real_token = claimed["response"]["route_token"]

    runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"})

    held = _held(runner, chunk_id)
    assert held is not None
    submitted = held.last_submission
    assert submitted["route_token"] == real_token


def test_lever_stale_route_token_submits_a_wrong_token(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    claimed = _claim(runner, chunk_id)
    real_token = claimed["response"]["route_token"]
    runner.post("/_levers/stale_route_token", json={"chunk_id": chunk_id})

    runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"})

    held = _held(runner, chunk_id)
    assert held is not None
    submitted = held.last_submission
    assert submitted["route_token"] and submitted["route_token"] != real_token


def test_lever_omit_route_token_submits_no_token(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/omit_route_token", json={"chunk_id": chunk_id})

    runner.post("/_drive/complete", json={"chunk_id": chunk_id, "choice": "pass"})

    held = _held(runner, chunk_id)
    assert held is not None
    submitted = held.last_submission
    assert "route_token" not in submitted


def test_the_lease_report_rides_the_batched_events_push(stack: tuple[TestClient, TestClient]) -> None:
    """``lease.minted`` reaches the hub through ``/events``, the only intake it has, and
    the hub's fence advances."""
    hub, runner = stack
    chunk_id = _seed(hub)
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    hub.post("/_captured/reset")
    claim = runner.post("/_drive/claim", json={"chunk_id": chunk_id}).json()
    paths = [r["path"] for r in hub.get("/_captured").json()["requests"]]
    assert claim["claimed"] is True and claim["epoch"] == 1
    assert paths == ["/api/fleet/routes", "/api/fleet/events"]
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["latest_epoch"] == 1


def test_every_fact_shares_one_sequence_so_none_replays_as_already_applied(
    stack: tuple[TestClient, TestClient],
) -> None:
    """Two claims and an escalation push three facts on one per-runner sequence: each is
    applied, none is re-acked under the hub's per-runner high-water mark."""
    hub, runner = stack
    first, second = _seed(hub), _seed(hub)
    _claim(runner, first)
    _claim(runner, second)

    escalated = runner.post("/_drive/escalate", json={"chunk_id": second}).json()

    assert escalated["response"]["applied"] == [3]
    assert hub.get(f"/api/fleet/chunks/{first}").json()["latest_epoch"] == 1
    assert hub.get(f"/api/fleet/chunks/{second}").json()["latest_epoch"] == 1


# --- new drive verbs ---------------------------------------------------------


def test_drive_escalate_records_the_escalation_over_the_wire(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    out = runner.post(
        "/_drive/escalate", json={"chunk_id": chunk_id, "takeover_command": "git checkout -b rescue"}
    ).json()
    assert out["drove"] is True and out["status"] == 200 and out["response"]["applied"] == [2]
    detail = hub.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["escalation"] == {
        "epoch": 1,
        "takeover_command": "git checkout -b rescue",
        "wrapped_takeover_command": "",
        "cause": None,
        "detail": None,
    }


def test_drive_escalate_forwards_the_wrapped_takeover_command_to_the_hub(
    stack: tuple[TestClient, TestClient],
) -> None:
    """``/_drive/escalate`` forwards ``wrapped_takeover_command`` through
    ``MockRunnerService.escalate`` to the hub gateway — a positional
    forward at ``drive_escalate`` that drops the field would leave this empty even
    though the request body carried it."""
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    out = runner.post(
        "/_drive/escalate",
        json={
            "chunk_id": chunk_id,
            "takeover_command": "git checkout -b rescue",
            "wrapped_takeover_command": f"blizzard runner takeover {chunk_id} --dir /runner",
        },
    ).json()
    assert out["drove"] is True and out["status"] == 200 and out["response"]["applied"] == [2]
    detail = hub.get(f"/api/fleet/chunks/{chunk_id}").json()
    assert detail["escalation"] == {
        "epoch": 1,
        "takeover_command": "git checkout -b rescue",
        "wrapped_takeover_command": f"blizzard runner takeover {chunk_id} --dir /runner",
        "cause": None,
        "detail": None,
    }


def test_drive_decide_parks_the_chunk_at_the_gate(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    out = runner.post("/_drive/decide", json={"chunk_id": chunk_id, "choice": "pass"}).json()
    assert out["drove"] is True
    assert out["response"]["outcome"] == "parked_at_gate"
    assert hub.get(f"/api/fleet/chunks/{chunk_id}").json()["status"] == "needs_human"


def test_drive_ask_mints_a_question_and_poll_answer_reads_it_unanswered(
    stack: tuple[TestClient, TestClient],
) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    asked = runner.post(
        "/_drive/ask", json={"chunk_id": chunk_id, "question": "which db?", "options": ["sqlite", "postgres"]}
    ).json()
    assert asked["drove"] is True
    question_id = asked["question_id"]

    polled = runner.post("/_drive/poll-answer", json={"question_id": question_id}).json()
    assert polled["status"] == 200
    assert polled["response"]["question_id"] == question_id
    assert polled["response"]["question"] == "which db?"
    assert polled["response"]["session_id"] == f"mock-session-{chunk_id}"
    assert polled["response"]["harness_id"] == "claude_code"
    assert polled["response"]["answered"] is False

    # the question is also visible off the chunk detail (hub-side minted state).
    detail = hub.get(f"/api/fleet/chunks/{chunk_id}").json()
    [question] = [q for q in detail["questions"] if q["question_id"] == question_id]
    assert question["harness_id"] == "claude_code"


def test_drive_ask_forwards_an_explicit_harness_id(stack: tuple[TestClient, TestClient]) -> None:
    """An explicit ``harness_id`` supplied through ``/_drive/ask`` reaches the pushed
    ``question.asked`` fact's own field, rather than always stamping the Claude Code
    compatibility default."""
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    asked = runner.post(
        "/_drive/ask", json={"chunk_id": chunk_id, "question": "which db?", "harness_id": OPENCODE_HARNESS_ID}
    ).json()
    assert asked["drove"] is True
    question_id = asked["question_id"]

    polled = runner.post("/_drive/poll-answer", json={"question_id": question_id}).json()
    assert polled["response"]["harness_id"] == OPENCODE_HARNESS_ID

    detail = hub.get(f"/api/fleet/chunks/{chunk_id}").json()
    [question] = [q for q in detail["questions"] if q["question_id"] == question_id]
    assert question["harness_id"] == OPENCODE_HARNESS_ID


def test_drive_push_transcript_applies_over_the_transcript_lanes_own_route(
    stack: tuple[TestClient, TestClient],
) -> None:
    """No service test previously drove a transcript push from a mock
    runner — ``IHubGateway`` stopped at ``push_facts``. ``push_transcripts`` closes that
    gap, proving the transcript lane's own route (``/transcripts``, distinct from
    ``/events``) is reachable end to end through the mock runner's driver, not just via a
    raw client straight at the mock hub."""
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)

    pushed = runner.post("/_drive/push-transcript", json={"chunk_id": chunk_id, "segment_id": "sg_1"}).json()

    assert pushed["drove"] is True
    assert pushed["status"] == 200
    assert pushed["response"]["applied"] == [1]
    assert pushed["response"]["capped"] == []
    [request] = [r for r in hub.get("/_captured").json()["requests"] if r["path"] == "/api/fleet/transcripts"]
    [record] = request["body"]["records"]
    assert record["harness_id"] == "claude_code"


def test_drive_push_transcript_requires_a_held_chunk(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)

    pushed = runner.post("/_drive/push-transcript", json={"chunk_id": chunk_id}).json()

    assert pushed["drove"] is False


def test_drive_push_transcript_forwards_an_explicit_harness_id(stack: tuple[TestClient, TestClient]) -> None:
    """An explicit ``harness_id`` supplied through ``/_drive/push-transcript`` reaches the
    pushed transcript record's own field (mirrors the ``/_drive/ask`` coverage above)."""
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)

    pushed = runner.post(
        "/_drive/push-transcript",
        json={"chunk_id": chunk_id, "segment_id": "sg_1", "harness_id": OPENCODE_HARNESS_ID},
    ).json()

    assert pushed["drove"] is True
    assert pushed["status"] == 200
    assert pushed["response"]["applied"] == [1]
    [request] = [r for r in hub.get("/_captured").json()["requests"] if r["path"] == "/api/fleet/transcripts"]
    [record] = request["body"]["records"]
    assert record["harness_id"] == OPENCODE_HARNESS_ID


def test_drive_poll_answer_reflects_an_operator_answer(stack: tuple[TestClient, TestClient]) -> None:
    """Drives the answered path through the hub's test-control answer route
    (``POST /_seed/answer``, added alongside this parity work by the hub side)."""
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    asked = runner.post("/_drive/ask", json={"chunk_id": chunk_id, "question": "which db?"}).json()
    question_id = asked["question_id"]

    answer_resp = hub.post("/_seed/answer", json={"question_id": question_id, "answer": "postgres"})
    assert answer_resp.status_code == 200

    polled = runner.post("/_drive/poll-answer", json={"question_id": question_id}).json()
    assert polled["response"]["answered"] is True
    assert polled["response"]["answer"] == "postgres"


def test_drive_pause_sets_the_runners_local_pause_brake(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    out = runner.post("/_drive/pause", json={"by": "operator", "reason": "investigating"}).json()
    assert out["status"] == 200
    view = hub.get("/api/fleet/runners/runner-mock").json()
    assert view["locally_paused"] is True
    assert view["locally_paused_by"] == "operator"
    assert view["locally_paused_reason"] == "investigating"


def test_drive_resume_clears_the_runners_local_pause_brake(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    runner.post("/_drive/pause", json={"by": "operator"})
    out = runner.post("/_drive/resume", json={"by": "operator"}).json()
    assert out["status"] == 200
    view = hub.get("/api/fleet/runners/runner-mock").json()
    assert view["locally_paused"] is False


def test_drive_report_external_usage_lands_the_named_slugs_sample(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    out = runner.post(
        "/_drive/report-external-usage",
        json={"slug": "openai", "name": "OpenAI Plan", "sampled_at": "2026-07-13T00:00:00Z", "windows": []},
    ).json()
    assert out["status"] == 200
    view = hub.get("/api/fleet/runners/runner-mock").json()
    subscriptions = {s["slug"]: s for s in view["subscriptions"]}
    assert subscriptions["openai"]["name"] == "OpenAI Plan"


def test_drive_report_external_usage_raw_slug_lever_pushes_an_unnarrowed_slug(
    stack: tuple[TestClient, TestClient],
) -> None:
    """The malformed-slug lever reaches the hub's intake unnarrowed, so the hub is what
    rejects it — the drive plane's own `slug: str` never gets the chance."""
    hub, runner = stack
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    out = runner.post(
        "/_drive/report-external-usage",
        json={"raw_slug": 123, "sampled_at": "2026-07-13T00:00:00Z", "windows": []},
    ).json()

    assert out["status"] == 200
    assert len(out["response"]["rejected"]) == 1
    assert out["response"]["applied"] == []
    assert hub.get("/api/fleet/runners/runner-mock").json()["subscriptions"] == []


def test_drive_report_external_usage_miss_lands_a_lapsed_condition(stack: tuple[TestClient, TestClient]) -> None:
    """The miss-half sibling drive verb — a miss with no prior sample
    renders as a miss-only, ``credential_lapsed`` row."""
    hub, runner = stack
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    out = runner.post(
        "/_drive/report-external-usage-miss",
        json={
            "slug": "openai",
            "name": "OpenAI Plan",
            "missed_at": "2026-07-13T00:00:00Z",
            "reason": "credential_lapsed",
        },
    ).json()
    assert out["status"] == 200
    view = hub.get("/api/fleet/runners/runner-mock").json()
    subscriptions = {s["slug"]: s for s in view["subscriptions"]}
    assert subscriptions["openai"]["name"] == "OpenAI Plan"
    assert subscriptions["openai"]["condition"] == "credential_lapsed"
    assert subscriptions["openai"]["sampled_at"] is None
    assert subscriptions["openai"]["windows"] == []


def test_drive_report_external_usage_miss_raw_slug_lever_pushes_an_unnarrowed_slug(
    stack: tuple[TestClient, TestClient],
) -> None:
    """Mirrors the sampled drive verb's own malformed-slug lever."""
    hub, runner = stack
    runner.post("/_drive/register", json={"capabilities": _DEFAULT_CAPABILITY})
    out = runner.post(
        "/_drive/report-external-usage-miss",
        json={"raw_slug": 123, "missed_at": "2026-07-13T00:00:00Z", "reason": "credential_lapsed"},
    ).json()

    assert out["status"] == 200
    assert len(out["response"]["rejected"]) == 1
    assert out["response"]["applied"] == []
    assert hub.get("/api/fleet/runners/runner-mock").json()["subscriptions"] == []


def test_driver_reads_a_batch_of_chunk_statuses_over_the_wire(stack: tuple[TestClient, TestClient]) -> None:
    """The runner tick's slim batch read — a repeatable ``chunk_id`` query
    param that omits an unknown id rather than 404ing."""
    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)

    out = runner.post("/_drive/chunk-statuses", json={"chunk_ids": [chunk_id, "no-such-chunk"]}).json()
    assert out["status"] == 200
    statuses = out["response"]["body"]
    assert [s["chunk_id"] for s in statuses] == [chunk_id]
    assert statuses[0]["status"] == "running"
    assert statuses[0]["route_runner_id"] == "runner-mock"


def test_driver_releases_an_incomplete_binding(stack: tuple[TestClient, TestClient]) -> None:
    hub, runner = stack
    chunk_id = _seed(hub)
    claim = _claim(runner, chunk_id)
    observed = runner.post("/_drive/chunk-statuses", json={"chunk_ids": [chunk_id]}).json()["response"]["body"][0]
    request: dict[str, Any] = {
        "chunk_id": chunk_id,
        "epoch": observed["latest_epoch"] or 0,
        "route_token": claim["response"]["route_token"],
        "route_id": observed["route_id"],
        "workspace_id": observed["route_workspace_id"],
        "environment_ids": observed["route_environment_ids"],
        "local_environment_ids": [],
        "local_workspace_ids": [],
    }
    answer = runner.post("/_drive/release-incomplete-binding", json=request).json()
    assert answer["status"] == 200
    detail = runner.post("/_drive/get-chunk", json={"chunk_id": chunk_id}).json()
    assert detail["response"]["status"] == "ready"


def test_lever_delay_slows_a_drive_call(stack: tuple[TestClient, TestClient]) -> None:
    import time

    hub, runner = stack
    chunk_id = _seed(hub)
    _claim(runner, chunk_id)
    runner.post("/_levers/delay", json={"chunk_id": chunk_id, "payload": {"ms": 200}})
    started = time.monotonic()
    runner.post("/_drive/get-chunk", json={"chunk_id": chunk_id})
    assert time.monotonic() - started >= 0.18


# --------------------------------------------------------------------------------- #
# Git-commit declaration channel — the served route + its
# drive-plane lever, both landing in the same local store, no hub call.
# --------------------------------------------------------------------------------- #


def test_served_route_records_a_git_commit_declaration(stack: tuple[TestClient, TestClient]) -> None:
    _hub, runner = stack
    resp = runner.post(
        "/api/leases/lease_1/git-commits",
        json={"forge": "github", "repo": "blizzard", "branch": "feat/x", "commit": "abc123"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"recorded": True, "lease_id": "lease_1", "repo": "blizzard"}

    read_back = runner.post("/_drive/get-git-commits", json={"lease_id": "lease_1"}).json()
    assert read_back["declarations"] == {
        "blizzard": {"forge": "github", "repo": "blizzard", "branch": "feat/x", "commit": "abc123"}
    }


def test_drive_declare_git_commit_lands_in_the_same_store_as_the_served_route(
    stack: tuple[TestClient, TestClient],
) -> None:
    _hub, runner = stack
    driven = runner.post(
        "/_drive/declare-git-commit",
        json={
            "lease_id": "lease_2",
            "forge": "github",
            "repo": "blizzard-mock",
            "branch": "main",
            "commit": "cafef00d",
        },
    ).json()
    assert driven == {"recorded": True, "lease_id": "lease_2", "repo": "blizzard-mock"}

    read_back = runner.post("/_drive/get-git-commits", json={"lease_id": "lease_2"}).json()
    assert read_back["declarations"] == {
        "blizzard-mock": {"forge": "github", "repo": "blizzard-mock", "branch": "main", "commit": "cafef00d"}
    }


def test_re_declaring_the_same_repo_overwrites_the_prior_declaration(stack: tuple[TestClient, TestClient]) -> None:
    _hub, runner = stack
    runner.post(
        "/_drive/declare-git-commit",
        json={"lease_id": "lease_3", "forge": "github", "repo": "blizzard", "branch": "feat/x", "commit": "first"},
    )
    runner.post(
        "/_drive/declare-git-commit",
        json={"lease_id": "lease_3", "forge": "github", "repo": "blizzard", "branch": "feat/x", "commit": "second"},
    )
    read_back = runner.post("/_drive/get-git-commits", json={"lease_id": "lease_3"}).json()
    assert read_back["declarations"]["blizzard"]["commit"] == "second"


def test_drive_reset_clears_declared_git_commits(stack: tuple[TestClient, TestClient]) -> None:
    _hub, runner = stack
    runner.post(
        "/_drive/declare-git-commit",
        json={"lease_id": "lease_4", "forge": "github", "repo": "blizzard", "branch": "feat/x", "commit": "abc123"},
    )
    runner.post("/_drive/reset")
    read_back = runner.post("/_drive/get-git-commits", json={"lease_id": "lease_4"}).json()
    assert read_back["declarations"] == {}
