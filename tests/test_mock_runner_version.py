"""The driver may identify a version; absent one it reports its default."""

import json

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from blizzard_mock.mock_runner.app import create_app
from blizzard_mock.mock_runner.config import MockRunnerConfig
from blizzard_mock.mock_runner.internal.httpx_gateway import HttpxHubGateway


@pytest.mark.parametrize("version", [None, "0.6.0"])
def test_registration_reports_the_configured_version_over_the_default(version: str | None) -> None:
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"runner_id": "rn_test"})

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(answer)) as client:
        gateway = HttpxHubGateway(client, token="synthetic", runner_version=version)
        assert gateway.register(name="test", workspace_id="test")[0] == 201
    assert bodies[0].get("version") == (version or "0.5.0")


def test_reported_version_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BZ_MOCK_RUNNER_VERSION", "0.5.0")
    assert MockRunnerConfig.from_env().runner_version == "0.5.0"


@pytest.mark.parametrize(("configured", "expected"), [(None, "0.4.0"), ("0.6.0", "0.6.0")])
def test_drive_registration_uses_environment_version(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, expected: str
) -> None:
    if configured is None:
        monkeypatch.delenv("BZ_MOCK_RUNNER_VERSION", raising=False)
    else:
        monkeypatch.setenv("BZ_MOCK_RUNNER_VERSION", configured)
    config = MockRunnerConfig.from_env()
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"runner_id": "rn_test"})

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(answer)) as client:
        gateway = HttpxHubGateway(client, token="synthetic", runner_version=config.runner_version)
        with TestClient(create_app(config, gateway=gateway)) as runner:
            assert runner.post("/_drive/register", json={}).json()["status"] == 201
    assert bodies[0]["version"] == expected


def test_registration_explicit_version_overrides_configuration() -> None:
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"runner_id": "rn_test"})

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(answer)) as client:
        gateway = HttpxHubGateway(client, token="synthetic", runner_version="0.6.0")
        assert gateway.register(name="test", workspace_id="test", version="0.7.0")[0] == 201
    assert bodies[0]["version"] == "0.7.0"
