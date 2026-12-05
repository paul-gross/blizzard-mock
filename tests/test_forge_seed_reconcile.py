"""Seed reconciliation through the forge's HTTP and real-git boundaries."""

from copy import deepcopy
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.forge_world import REPO, bare_git, forge

AT = "2026-01-01T12:00:00Z"
LATER = "2026-02-01T12:00:00Z"


def _items() -> list[dict[str, Any]]:
    return [
        {"op": "label", "repo": REPO, "name": "ready", "color": "abcdef"},
        {
            "op": "issue",
            "key": "issue-one",
            "repo": REPO,
            "title": "Original",
            "body": "Details",
            "labels": ["ready"],
            "author": "alice",
            "at": AT,
            "state": "open",
        },
        {"op": "comment", "issue_key": "issue-one", "author": "alice", "at": AT, "body": "First"},
        {"op": "comment", "issue_key": "issue-one", "author": "bob", "at": AT, "body": "Second"},
        {
            "op": "pull",
            "key": "pull-one",
            "repo": REPO,
            "branch": "seed-feature",
            "base": "main",
            "title": "Feature",
            "body": "Changes",
            "author": "alice",
            "at": AT,
            "state": "open",
            "commits": [{"message": "feature", "author": "alice", "at": AT, "files": {"new.txt": "hello\n"}}],
            "checks": "passed",
        },
    ]


def _batch(client: TestClient, items: list[dict[str, Any]], *, check: bool = False) -> dict[str, Any]:
    response = client.post("/_seed/batch", json={"items": items, "check": check})
    assert response.status_code == 200, response.text
    return {result["key"]: result for result in response.json()["results"]}


def test_check_is_read_only_and_repeated_seed_retains_identities(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        before = bare_git(tmp_path, "show-ref")
        preview = _batch(client, _items(), check=True)
        assert set(preview) == {f"{REPO}/ready", "issue-one", "pull-one"}
        assert all(result["created"] for result in preview.values())
        assert bare_git(tmp_path, "show-ref") == before
        assert client.get(f"/repos/{REPO}/issues").json() == []
        assert client.get(f"/repos/{REPO}/pulls").json() == []
        assert client.get(f"/repos/{REPO}/labels").json() == []

        created = _batch(client, _items())
        assert all(result["created"] for result in created.values())
        issue_number = created["issue-one"]["number"]
        pull_number = created["pull-one"]["number"]
        head = created["pull-one"]["head_sha"]
        assert bare_git(tmp_path, "rev-parse", "refs/heads/seed-feature") == head
        assert bare_git(tmp_path, "show", f"{head}:new.txt") == "hello"
        assert client.get(f"/repos/{REPO}/pulls/{pull_number}").json()["head"]["sha"] == head
        assert len(client.get(f"/repos/{REPO}/issues/{issue_number}/comments").json()) == 2

        for check in (True, False):
            repeated = _batch(client, _items(), check=check)
            assert all(not result["created"] for result in repeated.values())
            assert all(not result.get("differs") for result in repeated.values())
            assert repeated["issue-one"]["number"] == issue_number
            assert repeated["pull-one"]["number"] == pull_number
            assert repeated["pull-one"]["head_sha"] == head
            assert bare_git(tmp_path, "rev-parse", "refs/heads/seed-feature") == head
            assert len(client.get(f"/repos/{REPO}/issues/{issue_number}/comments").json()) == 2


def test_reconciliation_reads_live_issue_thread_and_pull_state(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        created = _batch(client, _items())
        issue = created["issue-one"]["number"]
        pull = created["pull-one"]["number"]
        assert (
            client.patch(
                f"/repos/{REPO}/issues/{issue}", json={"state": "closed", "state_reason": "completed"}
            ).status_code
            == 200
        )
        assert client.post(f"/repos/{REPO}/issues/{issue}/comments", json={"body": "Third"}).status_code == 201
        assert client.patch(f"/repos/{REPO}/pulls/{pull}", json={"state": "closed"}).status_code == 200
        changed = _items()
        changed[1]["title"] = "Fixture edit"
        changed[4]["title"] = "Fixture pull edit"
        result = _batch(client, changed, check=True)
        assert result["issue-one"]["differs"]["title"] == "Original"
        assert result["issue-one"]["differs"]["state"] == "closed"
        assert result["issue-one"]["differs"]["comments"] == 3
        assert result["pull-one"]["differs"]["title"] == "Feature"
        assert result["pull-one"]["differs"]["state"] == "closed"
        assert client.get(f"/repos/{REPO}/issues/{issue}").json()["title"] == "Original"
        assert client.get(f"/repos/{REPO}/pulls/{pull}").json()["state"] == "closed"


def test_comment_order_and_dates_are_reconciled_as_a_thread(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        _batch(client, _items())
        changed_dates = deepcopy(_items())
        for item in changed_dates:
            if "at" in item:
                item["at"] = LATER
            for commit in item.get("commits", []):
                commit["at"] = LATER
        same = _batch(client, changed_dates, check=True)
        assert all(not result.get("differs") for result in same.values())
        changed_dates[2], changed_dates[3] = changed_dates[3], changed_dates[2]
        reordered = _batch(client, changed_dates, check=True)
        assert reordered["issue-one"]["differs"]["comments"] == 2


def test_checks_reconcile_against_live_pull(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        created = _batch(client, _items())
        pull = created["pull-one"]["number"]
        assert client.post("/_levers/checks_pending", json={"repo": REPO, "number": pull}).status_code == 200
        result = _batch(client, _items(), check=True)
        assert result["pull-one"]["differs"]["checks"] == "pending"
        assert client.delete(f"/_levers/checks_pending?repo={REPO}&number={pull}").status_code == 200
        assert not _batch(client, _items(), check=True)["pull-one"].get("differs")


def test_repo_check_status_history_and_ignored_dates(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        repo: dict[str, Any] = {
            "owner": "other",
            "name": "new",
            "default_branch": "main",
            "history": [{"message": "Initial", "author": "alice", "at": AT, "files": {"a.txt": "first\n"}}],
        }
        path = tmp_path / "repos" / "other" / "new.git"
        assert client.post("/_seed/repos", json={**repo, "check": True}).status_code == 201
        assert not path.exists()
        assert client.post("/_seed/repos", json=repo).status_code == 201
        head = bare_git_for_repo(path, "rev-parse", "main")
        assert client.post("/_seed/repos", json=repo).status_code == 200
        changed = deepcopy(repo)
        changed["history"][0]["at"] = LATER
        assert client.post("/_seed/repos", json={**changed, "check": True}).status_code == 200
        changed["history"][0]["files"]["a.txt"] = "different\n"
        assert client.post("/_seed/repos", json={**changed, "check": True}).status_code == 409
        assert client.post("/_seed/repos", json=changed).status_code == 409
        assert bare_git_for_repo(path, "rev-parse", "main") == head


def bare_git_for_repo(path: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(
        ["git", "--git-dir", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()
