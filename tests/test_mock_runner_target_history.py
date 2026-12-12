"""The mock runner echoes the target history it observed in a matched peek."""

from typing import Any

from fastapi.testclient import TestClient

from blizzard_mock.mock_runner.internal.httpx_gateway import HttpxHubGateway

pytest_plugins = ("tests.test_mock_runner",)

_CAPABILITIES = [{"harness_id": "claude_code", "default": True}]


def test_claim_echoes_missing_and_unknown_history(stack: tuple[TestClient, TestClient], monkeypatch: Any) -> None:
    hub, runner = stack
    chunk_id = hub.post(
        "/_seed/chunk",
        json={
            "entry": "build",
            "nodes": {
                "build": {
                    "executor": "runner",
                    "prompt": "b",
                    "judgement_prompt": "j",
                    "choices": [{"name": "pass", "description": "p", "to": "deliver"}],
                },
                "deliver": {"executor": "hub"},
            },
        },
    ).json()["chunk_id"]
    runner.post("/_drive/register", json={"capabilities": _CAPABILITIES})
    original = HttpxHubGateway.peek_matched

    def peek_with_targets(self: HttpxHubGateway, **kwargs: Any) -> Any:
        status, body = original(self, **kwargs)
        body["entries"][0]["repository_targets"] = [
            {"repository_id": "rp_old", "base_branch": "main"},
            {"repository_id": "rp_new", "base_branch": "dev", "history": "future-rule"},
        ]
        return status, body

    monkeypatch.setattr(HttpxHubGateway, "peek_matched", peek_with_targets)
    hub.post("/_captured/reset")
    runner.post("/_drive/peek-matched", json={"capabilities": _CAPABILITIES})
    # The mock hub has no linked repositories and refuses nonempty targets.
    runner.post("/_drive/claim", json={"chunk_id": chunk_id})
    requests = hub.get("/_captured").json()["requests"]
    [claim] = [r for r in requests if r["path"] == "/api/fleet/routes"]
    assert claim["body"]["repository_targets"] == [
        {"repository_id": "rp_old", "base_branch": "main", "history": "any"},
        {"repository_id": "rp_new", "base_branch": "dev", "history": "future-rule"},
    ]
