"""Reset through the control plane against real bare origins."""

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from blizzard_mock.forge.app import create_app
from blizzard_mock.forge.config import ForgeConfig
from blizzard_mock.forge.domain.clock import FixedClock
from tests.forge_apps_world import app_jwt, arm_lever, bearer, install, mint_token
from tests.forge_world import AT, BARE, REPO, START, bare_git, batch, build_repos, forge, items, open_pull


def test_reset_clears_forge_state_without_touching_git_or_observability(tmp_path: Path) -> None:
    clock = FixedClock(START)
    clock.tick(123)
    with forge(tmp_path, clock) as client:
        seeded = batch(client, items())
        issue = client.post(f"/repos/{REPO}/issues", json={"title": "ordinary"}).json()["number"]
        client.post(f"/repos/{REPO}/issues/{issue}/comments", json={"body": "ordinary"})
        open_pull(client, "ahead")
        install(client)
        token = mint_token(client, clock)
        arm_lever(client, "token_lifetime", seconds=42)
        arm_lever(client, "strict_tokens")
        arm_lever(client, "checks_pending", repo=REPO, number=seeded["pull-one"]["number"])
        arm_lever(
            client,
            "ref_checks",
            repo=REPO,
            ref="main",
            checks=[{"name": "custom-check", "status": "success"}],
        )
        arm_lever(client, "ref_statuses", repo=REPO, ref="main", statuses=[{"context": "ci", "state": "success"}])
        arm_lever(client, "status_read_error", repo=REPO, ref="ahead", status_code=503)
        arm_lever(client, "rate_budget", token=token, remaining=20)
        refs = bare_git(tmp_path, "show-ref")
        objects = bare_git(tmp_path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        journal = client.get("/_journal").json()
        now = clock.now()
        assert client.post("/_seed/reset").status_code == 204
        assert client.get("/_journal").json() == journal
        assert clock.now() == now
        assert bare_git(tmp_path, "show-ref") == refs
        assert bare_git(tmp_path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)") == objects
        assert client.get("/_levers").json()["active"] == []
        assert client.get(f"/repos/{REPO}/issues?state=all").json() == []
        assert client.get(f"/repos/{REPO}/pulls?state=all").json() == []
        assert client.get(f"/repos/{REPO}/labels").json() == []
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json() == []
        assert client.get(f"/repos/{REPO}/commits/ahead/statuses").status_code == 200
        assert all(
            run["name"] != "custom-check"
            for run in client.get(f"/repos/{REPO}/commits/main/check-runs").json()["check_runs"]
        )
        assert (
            client.post("/app/installations/77/access_tokens", json={}, headers=bearer(app_jwt(clock))).status_code
            == 401
        )
        arm_lever(client, "strict_tokens")
        assert client.get(f"/repos/{REPO}", headers=bearer(token)).status_code == 401
        client.delete("/_levers/strict_tokens")
        response = client.get(f"/repos/{REPO}", headers=bearer(token))
        assert int(response.headers["x-ratelimit-remaining"]) == 19
        arm_lever(client, "ref_statuses", repo=REPO, ref="main", statuses=[{"context": "ci", "state": "success"}])
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json()[0]["id"] == 1
        reseeded = batch(client, items()[:3])
        assert reseeded["issue-one"]["created"] is True
        assert reseeded["issue-one"]["number"] == 1
        assert client.get(f"/repos/{REPO}/issues/1/comments").json()[0]["id"] == 1


def test_reset_invalidates_open_repository_cache(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        old = client.get(f"/repos/{REPO}/git/ref/heads/main").json()["object"]["sha"]
        origin = tmp_path / "repos" / BARE
        replacement = tmp_path / "replacement.git"
        subprocess.run(
            ["git", "clone", "--bare", str(tmp_path / "repos/work"), str(replacement)], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "--git-dir", str(replacement), "update-ref", "refs/heads/main", "refs/heads/ahead"],
            check=True,
            capture_output=True,
        )
        shutil.rmtree(origin)
        replacement.rename(origin)
        assert client.post("/_seed/reset").status_code == 204
        new = client.get(f"/repos/{REPO}/git/ref/heads/main").json()["object"]["sha"]
        assert new != old
        assert new == bare_git(tmp_path, "rev-parse", "refs/heads/ahead")


def test_durable_reset_stays_cleared_after_reopen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repos = build_repos(tmp_path / "repos")
    monkeypatch.setenv("BZ_FORGE_RUNTIME", str(tmp_path / "runtime"))
    config = ForgeConfig.from_env(repos_dir=str(repos))
    clock = FixedClock(START)
    with TestClient(create_app(config, clock=clock)) as client:
        seeded = batch(client, items())
        install(client)
        token = mint_token(client, clock)
        arm_lever(client, "checks_pending", repo=REPO, number=seeded["pull-one"]["number"])
        arm_lever(client, "ref_statuses", repo=REPO, ref="main", statuses=[{"context": "ci", "state": "success"}])
        refs = bare_git(tmp_path, "show-ref")

    with TestClient(create_app(config, clock=clock)) as client:
        assert len(client.get(f"/repos/{REPO}/issues?state=all").json()) == 1
        assert len(client.get(f"/repos/{REPO}/pulls?state=all").json()) == 1
        pull = client.get(f"/repos/{REPO}/pulls/{seeded['pull-one']['number']}")
        assert pull.status_code == 200
        assert pull.json()["created_at"] == AT
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json()
        assert client.get("/_levers").json()["active"]
        assert client.post("/_seed/reset").status_code == 204
        assert bare_git(tmp_path, "show-ref") == refs

    with TestClient(create_app(config, clock=clock)) as client:
        assert client.get(f"/repos/{REPO}/issues?state=all").json() == []
        assert client.get(f"/repos/{REPO}/pulls?state=all").json() == []
        assert client.get(f"/repos/{REPO}/labels").json() == []
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json() == []
        assert client.get("/_levers").json()["active"] == []
        assert (
            client.post("/app/installations/77/access_tokens", json={}, headers=bearer(app_jwt(clock))).status_code
            == 401
        )
        arm_lever(client, "strict_tokens")
        assert client.get(f"/repos/{REPO}", headers=bearer(token)).status_code == 401
        client.delete("/_levers/strict_tokens")
        assert bare_git(tmp_path, "show-ref") == refs
        reseeded = batch(client, items()[:3])
        assert reseeded["issue-one"]["created"] and reseeded["issue-one"]["number"] == 1
        assert client.get(f"/repos/{REPO}/issues/1/comments").json()[0]["id"] == 1
        arm_lever(client, "ref_statuses", repo=REPO, ref="main", statuses=[{"context": "ci", "state": "success"}])
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json()[0]["id"] == 1


def test_durable_reset_failure_restores_every_family(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repos = build_repos(tmp_path / "repos")
    monkeypatch.setenv("BZ_FORGE_RUNTIME", str(tmp_path / "runtime"))
    config = ForgeConfig.from_env(repos_dir=str(repos))
    clock = FixedClock(START)
    with TestClient(create_app(config, clock=clock)) as client:
        seeded = batch(client, items())
        install(client)
        token = mint_token(client, clock)
        arm_lever(client, "checks_pending", repo=REPO, number=seeded["pull-one"]["number"])
        arm_lever(client, "ref_checks", repo=REPO, ref="main", checks=[{"name": "custom", "status": "success"}])
        arm_lever(client, "ref_statuses", repo=REPO, ref="main", statuses=[{"context": "ci", "state": "success"}])
        refs = bare_git(tmp_path, "show-ref")

    app = create_app(config, clock=clock)
    with TestClient(app) as client:
        assert client.get(f"/repos/{REPO}/issues/1").json()["title"] == "Original"
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json()
        statuses = app.state.seed_service._statuses
        reset = statuses.reset
        injected: list[bool] = []

        def fail_after_status_reset() -> None:
            reset()
            injected.append(True)
            raise OSError("injected reset failure")

        monkeypatch.setattr(statuses, "reset", fail_after_status_reset)
        with pytest.raises(OSError, match="injected reset failure"):
            client.post("/_seed/reset")
        assert injected == [True]

    with TestClient(create_app(config, clock=clock)) as client:
        assert bare_git(tmp_path, "show-ref") == refs
        assert client.get(f"/repos/{REPO}/issues/1").json()["title"] == "Original"
        assert len(client.get(f"/repos/{REPO}/issues/1/comments").json()) == 2
        assert len(client.get(f"/repos/{REPO}/pulls?state=all").json()) == 1
        assert len(client.get(f"/repos/{REPO}/labels").json()) == 1
        assert client.get(f"/repos/{REPO}/commits/main/statuses").json()[0]["context"] == "ci"
        assert any(
            run["name"] == "custom" for run in client.get(f"/repos/{REPO}/commits/main/check-runs").json()["check_runs"]
        )
        assert client.get("/_levers").json()["active"]
        arm_lever(client, "strict_tokens")
        assert client.get(f"/repos/{REPO}", headers=bearer(token)).status_code == 200
        client.delete("/_levers/strict_tokens")
        repeated = batch(client, items())
        assert not repeated["issue-one"]["created"] and repeated["issue-one"]["number"] == 1
        assert not repeated["pull-one"]["created"] and repeated["pull-one"]["number"] == 2
