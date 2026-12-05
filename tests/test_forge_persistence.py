"""Forge metadata lifetime, mutation, and restart contracts."""

import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from blizzard_mock.forge import app as forge_app
from blizzard_mock.forge.app import create_app
from blizzard_mock.forge.config import ForgeConfig
from blizzard_mock.forge.domain.app_service import AppService
from blizzard_mock.forge.domain.apps import MockInstallation, MockToken
from blizzard_mock.forge.domain.clock import FixedClock
from blizzard_mock.forge.domain.levers import LeverKind, LeverParams
from blizzard_mock.forge.internal.app_registry import InMemoryAppRegistry
from blizzard_mock.forge.internal.lever_store import InMemoryLeverStore
from blizzard_mock.forge.internal.sqlite.database import Database
from tests.forge_apps_world import INSTALLATION, app_jwt, arm_lever, bearer, install, mint_token, tok
from tests.forge_world import REPO, START, build_repos


class DetachedRegistry(InMemoryAppRegistry):
    def get_installation(self, installation_id: int) -> MockInstallation | None:
        return deepcopy(super().get_installation(installation_id))

    def get_token(self, value: str) -> MockToken | None:
        return deepcopy(super().get_token(value))

    def installation_tokens(self, installation_id: int) -> list[MockToken]:
        return deepcopy(super().installation_tokens(installation_id))


def test_app_actions_write_back_detached_records() -> None:
    registry = DetachedRegistry()
    clock = FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    service = AppService(registry, InMemoryLeverStore(), clock)
    registry.put_installation(MockInstallation(1, 2, {"owner/repo"}, {"contents": "read"}))
    registry.put_token(MockToken("one", "installation", installation_id=1))
    registry.put_token(MockToken("two", "installation", installation_id=1))

    service.fire(LeverKind.REMOVE_REPOSITORY, LeverParams(installation_id=1, repo="owner/repo"))
    service.fire(LeverKind.SET_PERMISSIONS, LeverParams(installation_id=1, permissions={"issues": "write"}))
    service.fire(LeverKind.SUSPEND_INSTALLATION, LeverParams(installation_id=1))
    installation = registry.get_installation(1)
    assert installation is not None
    assert installation.repositories == set()
    assert installation.permissions == {"issues": "write"}
    assert installation.suspended_at == clock.now()

    service.fire(LeverKind.REVOKE_TOKEN, LeverParams(token="one"))
    assert registry.get_token("one") == MockToken("one", "installation", installation_id=1, revoked=True)
    service.fire(LeverKind.REVOKE_TOKEN, LeverParams(installation_id=1))
    assert all(token.revoked for token in registry.installation_tokens(1))


def test_http_mutations_survive_fresh_app(tmp_path: Path) -> None:
    config = ForgeConfig(build_repos(tmp_path / "repos"), runtime_dir=tmp_path / "runtime")
    url = f"/repos/{REPO}"
    with TestClient(create_app(config)) as client:
        issue = client.post(f"{url}/issues", json={"title": "before", "body": "edited"})
        assert issue.status_code == 201
        number = issue.json()["number"]
        assert (
            client.patch(f"{url}/issues/{number}", json={"state": "closed", "state_reason": "completed"}).status_code
            == 200
        )
        assert client.post(f"{url}/issues/{number}/labels", json=["ready"]).status_code == 200
        comment = client.post(f"{url}/issues/{number}/comments", json={"body": "hello"})
        assert comment.status_code == 201
        pull = client.post(f"{url}/pulls", json={"title": "pull", "head": "ahead", "base": "main"})
        assert pull.status_code == 201
        pull_number = pull.json()["number"]
        closed = client.patch(f"{url}/pulls/{pull_number}", json={"state": "closed"})
        assert closed.status_code == 200
        frozen_head = closed.json()["head"]["sha"]
        assert client.delete(f"{url}/git/refs/heads/ahead").status_code == 204
    with TestClient(create_app(config)) as client:
        issue = client.get(f"{url}/issues/{number}").json()
        assert (issue["state"], issue["body"], issue["labels"]) == ("closed", "edited", [{"name": "ready"}])
        comments = client.get(f"{url}/issues/{number}/comments").json()
        assert [(c["id"], c["body"]) for c in comments] == [(comment.json()["id"], "hello")]
        pull = client.get(f"{url}/pulls/{pull_number}").json()
        assert pull["state"] == "closed"
        assert pull["head"]["sha"] == frozen_head
        next_issue = client.post(f"{url}/issues", json={"title": "next"})
        assert next_issue.status_code == 201
        assert next_issue.json()["number"] == pull_number + 1


def test_app_token_changes_survive_reopen(tmp_path: Path) -> None:
    config = ForgeConfig(build_repos(tmp_path / "repos"), runtime_dir=tmp_path / "runtime")
    clock = FixedClock(START)
    with TestClient(create_app(config, clock=clock)) as client:
        install(client)
        token = mint_token(client, clock)
        arm_lever(client, "strict_tokens")
        assert client.get(f"/repos/{REPO}", headers=tok(token)).status_code == 200
        arm_lever(client, "set_permissions", installation_id=INSTALLATION, permissions={"metadata": "read"})
    with TestClient(create_app(config, clock=clock)) as client:
        installation = client.get(f"/app/installations/{INSTALLATION}", headers=bearer(app_jwt(clock)))
        assert installation.status_code == 200
        assert installation.json()["permissions"] == {"metadata": "read"}
        assert client.get(f"/repos/{REPO}", headers=tok(token)).status_code == 200
        arm_lever(client, "revoke_token", token=token)
    with TestClient(create_app(config, clock=clock)) as client:
        assert client.get(f"/repos/{REPO}", headers=tok(token)).status_code == 401


def test_scoped_lever_consumption_survives_reopen(tmp_path: Path) -> None:
    config = ForgeConfig(build_repos(tmp_path / "repos"), runtime_dir=tmp_path / "runtime")
    with TestClient(create_app(config)) as client:
        arm_lever(client, "rate_limited", repo=REPO, remaining=2)
        assert client.get(f"/repos/{REPO}").status_code == 403
    with TestClient(create_app(config)) as client:
        assert client.get(f"/repos/{REPO}").status_code == 403
        assert client.get(f"/repos/{REPO}").status_code == 200
    with TestClient(create_app(config)) as client:
        assert client.get(f"/repos/{REPO}").status_code == 200


def test_concurrent_issue_allocations_survive_reopen(tmp_path: Path) -> None:
    config = ForgeConfig(build_repos(tmp_path / "repos"), runtime_dir=tmp_path / "runtime")
    with TestClient(create_app(config)) as client:

        def create(i: int) -> int:
            response = client.post(f"/repos/{REPO}/issues", json={"title": f"issue {i}"})
            assert response.status_code == 201
            return int(response.json()["number"])

        with ThreadPoolExecutor(max_workers=8) as executor:
            numbers = list(executor.map(create, range(24)))
        assert len(set(numbers)) == 24
    with TestClient(create_app(config)) as client:
        issues = client.get(f"/repos/{REPO}/issues").json()
        assert {issue["number"] for issue in issues} == set(numbers)
        response = client.post(f"/repos/{REPO}/issues", json={"title": "next"})
        assert response.json()["number"] == max(numbers) + 1


def test_invalid_database_refuses_startup_without_replacement(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    database = runtime / "forge.db"
    database.write_bytes(b"not a sqlite database")
    with pytest.raises(sqlite3.DatabaseError):
        create_app(ForgeConfig(tmp_path / "repos", runtime_dir=runtime))
    assert database.read_bytes() == b"not a sqlite database"


def test_partial_construction_closes_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[Database] = []
    original = Database

    def acquire(path: Path) -> Database:
        db = original(path)
        opened.append(db)
        return db

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("construction failed")

    monkeypatch.setattr(forge_app, "Database", acquire)
    monkeypatch.setattr(forge_app, "GitBackend", fail)
    with pytest.raises(RuntimeError, match="construction failed"):
        create_app(ForgeConfig(tmp_path / "repos", runtime_dir=tmp_path / "runtime"))
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].conn.execute("SELECT 1")


def test_unset_runtime_is_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BZ_FORGE_RUNTIME", raising=False)
    repos = build_repos(tmp_path / "repos")
    config = ForgeConfig.from_env(repos_dir=str(repos))
    assert config.runtime_dir is None
    with TestClient(create_app(config)) as client:
        assert client.post(f"/repos/{REPO}/issues", json={"title": "temporary"}).status_code == 201
    with TestClient(create_app(config)) as client:
        assert client.get(f"/repos/{REPO}/issues").json() == []
    assert not list(tmp_path.rglob("forge.db"))


def test_unsupported_format_refuses_startup(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    config = ForgeConfig(tmp_path / "repos", runtime_dir=runtime)
    with TestClient(create_app(config)):
        pass
    with sqlite3.connect(runtime / "forge.db") as conn:
        conn.execute("PRAGMA user_version=999")
    with pytest.raises(ValueError, match="unsupported forge database format"):
        create_app(config)
    with sqlite3.connect(runtime / "forge.db") as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (999,)


@contextmanager
def _forge_process(tmp_path: Path, repos: Path, name: str) -> Generator[tuple[subprocess.Popen[str], str]]:
    listening = tmp_path / f"{name}.url"
    log_path = tmp_path / f"{name}.log"
    env = {**os.environ, "BZ_FORGE_RUNTIME": str(tmp_path / "runtime")}
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "blizzard_mock.forge.cli",
                "--repos-dir",
                str(repos),
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--listening-file",
                str(listening),
            ],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 30
            while not listening.exists():
                assert proc.poll() is None, f"forge exited: {log_path.read_text()}"
                assert time.monotonic() < deadline, f"forge did not start: {log_path.read_text()}"
                time.sleep(0.05)
            yield proc, listening.read_text().strip()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)


def test_acknowledged_http_writes_survive_abrupt_process_termination(tmp_path: Path) -> None:
    repos = build_repos(tmp_path / "repos")
    path = f"/repos/{REPO}"
    with _forge_process(tmp_path, repos, "first") as (proc, url):
        assert httpx.get(f"{url}/healthz").status_code == 200
        issue = httpx.post(f"{url}{path}/issues", json={"title": "durable", "body": "acknowledged"})
        assert issue.status_code == 201
        number = issue.json()["number"]
        labels = httpx.post(f"{url}{path}/issues/{number}/labels", json=["retained"])
        assert labels.status_code == 200
        comment = httpx.post(f"{url}{path}/issues/{number}/comments", json={"body": "before kill"})
        assert comment.status_code == 201
        comment_id = comment.json()["id"]
        proc.kill()
        assert proc.wait(timeout=10) == -9

    with _forge_process(tmp_path, repos, "second") as (_, url):
        assert httpx.get(f"{url}/healthz").status_code == 200
        issue = httpx.get(f"{url}{path}/issues/{number}")
        assert issue.status_code == 200
        assert (issue.json()["title"], issue.json()["body"], issue.json()["labels"]) == (
            "durable",
            "acknowledged",
            [{"name": "retained"}],
        )
        comments = httpx.get(f"{url}{path}/issues/{number}/comments")
        assert comments.status_code == 200
        assert [(item["id"], item["body"]) for item in comments.json()] == [(comment_id, "before kill")]
        next_issue = httpx.post(f"{url}{path}/issues", json={"title": "next"})
        assert next_issue.status_code == 201
        assert next_issue.json()["number"] == number + 1
