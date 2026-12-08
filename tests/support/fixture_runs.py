"""Runs of the fixture CLI, and of the checks around it, against a fixture apply environment."""

from __future__ import annotations

import json
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx2 as httpx

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, write_observation_driver

#: This checkout.
MOCK = Path(__file__).resolve().parents[2]

#: The runner's first tick joins the hub and prepares its workspace.
TICK_SECONDS = 240


def command(
    target: FixtureApplyEnvironment, verb: str, document: Path, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(MOCK / ".venv/bin/blizzard-mock-data"),
            "fixture",
            verb,
            str(document),
            "--env",
            "work",
            "--report",
            "json",
            *options,
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def observed_apply(
    target: FixtureApplyEnvironment, document: Path, writes: Path, *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            write_observation_driver(writes),
            "fixture",
            "apply",
            str(document),
            "--env",
            "work",
            "--report",
            "json",
            *options,
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def report(result: subprocess.CompletedProcess[str], code: int = 0) -> dict[str, Any]:
    assert result.returncode == code, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    return json.loads(result.stdout)


def start_runner(target: FixtureApplyEnvironment) -> tuple[str, str]:
    """The host's address, and the one its runner's own routes mount at."""
    host = target.start_runner()
    document = tomllib.loads((Path(target.env["BZ_RUNNER_RUNTIME"]) / "blizzard-host.toml").read_text())
    return host, f"{host}/runners/{document['runner'][0]['id']}"


def tick(url: str) -> None:
    deadline = time.monotonic() + TICK_SECONDS
    while time.monotonic() < deadline:
        response = httpx.post(url + "/api/ticks", trust_env=False, timeout=TICK_SECONDS)
        if response.status_code != 409:
            assert response.status_code == 200, response.text
            assert response.json()["error"] is None, response.text
            return
        time.sleep(1)
    raise AssertionError("the runner never took a tick")


def invariants(target: FixtureApplyEnvironment, runner_url: str) -> None:
    blizzard = str(MOCK.parent / "blizzard/.venv/bin/blizzard")
    for option, url in (("--hub-url", target.env["BZ_HUB_URL"]), ("--runner-url", runner_url)):
        held = subprocess.run(
            [blizzard, "dev", "check-invariants", option, url],
            cwd=target.layout.workspace,
            env=target.env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr
