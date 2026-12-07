"""Fixture repository seeding against real bare origins."""

from pathlib import Path
from typing import Any

import pytest

from blizzard_mock.forge.domain.seed import RepositoryDecision, repository_decision
from tests.forge_world import forge


def test_repository_decisions() -> None:
    assert repository_decision(exists=False) is RepositoryDecision.CREATED
    assert repository_decision(exists=True, matches=True) is RepositoryDecision.MATCHES
    assert repository_decision(exists=True) is RepositoryDecision.DIFFERS


def test_repository_history_and_check(tmp_path: Path) -> None:
    body: dict[str, Any] = {
        "owner": "fixture",
        "name": "world",
        "default_branch": "main",
        "history": [{"message": "first", "author": "alice", "at": "2026-01-01T00:00:00Z", "files": {"a": "one"}}],
    }
    origin = tmp_path / "repos/fixture/world.git"
    with forge(tmp_path) as client:
        assert client.post("/_seed/repos", json={**body, "check": True}).status_code == 201
        assert not origin.exists()
        assert client.post("/_seed/repos", json=body).status_code == 201
        assert client.post("/_seed/repos", json=body).status_code == 200
        history: list[dict[str, Any]] = body["history"]
        history[0]["at"] = "2027-01-01T00:00:00Z"
        assert client.post("/_seed/repos", json=body).status_code == 200
        history[0]["files"]["a"] = "changed"
        assert client.post("/_seed/repos", json=body).status_code == 409
        assert client.post("/_seed/repos", json={**body, "check": True}).status_code == 409
        assert client.get("/repos/fixture/world/git/ref/heads/main").status_code == 200


def test_failed_history_create_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body: dict[str, Any] = {
        "owner": "fixture",
        "name": "failed",
        "default_branch": "main",
        "history": [{"message": "one", "author": "alice", "at": "2026-01-01T00:00:00Z", "files": {"a": "one"}}],
    }
    with forge(tmp_path) as client:

        def boom(*_args: object, **_kwargs: object) -> int:
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "write_text", boom)
            with pytest.raises(OSError):
                client.post("/_seed/repos", json=body)
        assert not (tmp_path / "repos/fixture/failed.git").exists()
        assert client.post("/_seed/repos", json=body).status_code == 201


def test_seed_control_plane_bypasses_edge_middleware(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        for lever in ("strict_tokens", "unreachable", "rate_limited"):
            assert client.post(f"/_levers/{lever}", json={}).status_code == 200
        client.delete("/_journal")
        result = client.post("/_seed/batch", json={"items": [], "check": True})
        assert result.status_code == 200
        assert result.headers.get("x-github-request-id")
        assert "x-ratelimit-remaining" not in result.headers
        assert client.get("/_journal").json()["entries"] == []


def test_batch_atomic_and_merged_lifecycle(tmp_path: Path) -> None:
    from tests.forge_world import REPO, bare_git

    at = "2026-01-01T02:00:00+02:00"
    pull: dict[str, Any] = {
        "op": "pull",
        "key": "p",
        "repo": REPO,
        "branch": "seed",
        "base": "main",
        "title": "Merged",
        "body": "",
        "author": "alice",
        "at": at,
        "state": "merged",
        "commits": [{"message": "change", "author": "alice", "at": at, "files": {"seed.txt": "x"}}],
    }
    with forge(tmp_path) as client:
        before = bare_git(tmp_path, "show-ref")
        bad = {**pull, "key": "bad", "branch": "missing", "base": "no-such-base"}
        assert client.post("/_seed/batch", json={"items": [pull, bad]}).status_code == 422
        assert bare_git(tmp_path, "show-ref") == before
        assert client.get(f"/repos/{REPO}/pulls?state=all").json() == []
        response = client.post("/_seed/batch", json={"items": [pull]})
        assert response.status_code == 200, response.text
        result = response.json()["results"][0]
        detail = client.get(f"/repos/{REPO}/pulls/{result['number']}").json()
        assert detail["merged"] is True
        assert detail["created_at"].startswith("2026-01-01T00:00:00")
        assert bare_git(tmp_path, "show", "-s", "--format=%aI", result["head_sha"]).endswith("Z")
        merge = bare_git(tmp_path, "rev-parse", "main").strip()
        assert result["merge_commit_sha"] == merge != result["head_sha"]
        assert client.delete(f"/repos/{REPO}/git/refs/heads/seed").status_code == 204
        again = client.post("/_seed/batch", json={"items": [pull]})
        assert again.status_code == 200, again.text
        assert again.json()["results"][0]["head_sha"] == result["head_sha"]
        assert again.json()["results"][0]["merge_commit_sha"] == merge
        checked = client.post("/_seed/batch", json={"items": [pull], "check": True}).json()["results"][0]
        assert checked["merge_commit_sha"] == merge
        assert not again.json()["results"][0].get("differs")


def test_seed_head_identity_and_unchanged_files(tmp_path: Path) -> None:
    from tests.forge_world import REPO, bare_git

    at = "2026-01-01T00:00:00Z"
    pull: dict[str, Any] = {
        "op": "pull",
        "key": "p",
        "repo": REPO,
        "branch": "seed",
        "base": "main",
        "title": "Feature",
        "body": "",
        "author": "alice",
        "at": at,
        "state": "open",
        "commits": [
            {"message": "one", "author": "alice", "at": at, "files": {"a.txt": "main change\n", "x": "same"}},
            {"message": "two", "author": "alice", "at": at, "files": {"x": "same", "y": "new"}},
        ],
    }
    with forge(tmp_path) as client:
        first = client.post("/_seed/batch", json={"items": [pull]}).json()["results"][0]
        again = client.post("/_seed/batch", json={"items": [pull]}).json()["results"][0]
        assert not again.get("differs")
        original = first["head_sha"]
        replacement = bare_git(tmp_path, "rev-parse", "main")
        assert (
            client.patch(f"/repos/{REPO}/git/refs/heads/seed", json={"sha": replacement, "force": True}).status_code
            == 200
        )
        changed = client.post("/_seed/batch", json={"items": [pull]}).json()["results"][0]
        assert changed["head_sha"] == original
        assert "commits" in changed["differs"]


def test_reconcile_detects_deleted_file(tmp_path: Path) -> None:
    import subprocess

    from tests.forge_world import BARE, REPO

    at = "2026-01-01T00:00:00Z"
    pull: dict[str, Any] = {
        "op": "pull",
        "key": "p",
        "repo": REPO,
        "branch": "seed",
        "base": "main",
        "title": "Feature",
        "body": "",
        "author": "alice",
        "at": at,
        "state": "open",
        "commits": [{"message": "change", "author": "alice", "at": at, "files": {"x": "new"}}],
    }
    with forge(tmp_path) as client:
        assert client.post("/_seed/batch", json={"items": [pull]}).status_code == 200
        work = tmp_path / "modified"
        subprocess.run(
            ["git", "clone", "-b", "seed", str(tmp_path / "repos" / BARE), str(work)], check=True, capture_output=True
        )
        (work / "a.txt").unlink()
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(work),
                "-c",
                "user.name=alice",
                "-c",
                "user.email=fixture@blizzard-mock.local",
                "commit",
                "--amend",
                "--no-edit",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(work), "push", "--force", "origin", "seed"], check=True, capture_output=True)
        result = client.post("/_seed/batch", json={"items": [pull], "check": True}).json()["results"][0]
        assert "commits" in result["differs"]


def test_ambiguous_comment_key_rejected_without_writes(tmp_path: Path) -> None:
    from tests.forge_world import REPO

    at = "2026-01-01T00:00:00Z"
    issue: dict[str, Any] = {
        "op": "issue",
        "key": "same",
        "repo": REPO,
        "title": "Issue",
        "body": "",
        "labels": [],
        "author": "alice",
        "at": at,
        "state": "open",
    }
    comment = {"op": "comment", "issue_key": "same", "author": "alice", "at": at, "body": "comment"}
    with forge(tmp_path) as client:
        repo = {
            "owner": "other",
            "name": "repo",
            "default_branch": "main",
            "history": [{"message": "initial", "author": "alice", "at": at, "files": {"a": "a"}}],
        }
        assert client.post("/_seed/repos", json=repo).status_code == 201
        items = [issue, {**issue, "repo": "other/repo"}, comment]
        for check in (True, False):
            assert client.post("/_seed/batch", json={"items": items, "check": check}).status_code == 422
        assert client.get(f"/repos/{REPO}/issues").json() == []
        assert client.get("/repos/other/repo/issues").json() == []
