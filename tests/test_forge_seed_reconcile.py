"""Seed reconciliation through the forge's HTTP and real-git boundaries."""

import base64
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

from tests.forge_world import REPO, bare_git, batch, forge, items

AT = "2026-01-01T12:00:00Z"
LATER = "2026-02-01T12:00:00Z"


def test_check_is_read_only_and_repeated_seed_retains_identities(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        before = bare_git(tmp_path, "show-ref")
        preview = batch(client, items(), check=True)
        assert set(preview) == {f"{REPO}/ready", "issue-one", "pull-one"}
        assert all(result["created"] for result in preview.values())
        assert bare_git(tmp_path, "show-ref") == before
        assert client.get(f"/repos/{REPO}/issues").json() == []
        assert client.get(f"/repos/{REPO}/pulls").json() == []
        assert client.get(f"/repos/{REPO}/labels").json() == []

        created = batch(client, items())
        assert all(result["created"] for result in created.values())
        issue_number = created["issue-one"]["number"]
        pull_number = created["pull-one"]["number"]
        head = created["pull-one"]["head_sha"]
        assert bare_git(tmp_path, "rev-parse", "refs/heads/seed-feature") == head
        assert bare_git(tmp_path, "show", f"{head}:new.txt") == "hello"
        assert client.get(f"/repos/{REPO}/pulls/{pull_number}").json()["head"]["sha"] == head
        assert len(client.get(f"/repos/{REPO}/issues/{issue_number}/comments").json()) == 2

        for check in (True, False):
            repeated = batch(client, items(), check=check)
            assert all(not result["created"] for result in repeated.values())
            assert all(not result.get("differs") for result in repeated.values())
            assert repeated["issue-one"]["number"] == issue_number
            assert repeated["pull-one"]["number"] == pull_number
            assert repeated["pull-one"]["head_sha"] == head
            assert bare_git(tmp_path, "rev-parse", "refs/heads/seed-feature") == head
            assert len(client.get(f"/repos/{REPO}/issues/{issue_number}/comments").json()) == 2


def test_reconciliation_reads_live_issue_thread_and_pull_state(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        created = batch(client, items())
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
        changed = items()
        changed[1]["title"] = "Fixture edit"
        changed[4]["title"] = "Fixture pull edit"
        result = batch(client, changed, check=True)
        assert result["issue-one"]["differs"]["title"] == "Original"
        assert result["issue-one"]["differs"]["state"] == "closed"
        assert result["issue-one"]["differs"]["comments"] == 3
        assert result["pull-one"]["differs"]["title"] == "Feature"
        assert result["pull-one"]["differs"]["state"] == "closed"
        assert client.get(f"/repos/{REPO}/issues/{issue}").json()["title"] == "Original"
        assert client.get(f"/repos/{REPO}/pulls/{pull}").json()["state"] == "closed"


def test_comment_order_and_dates_are_reconciled_as_a_thread(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        batch(client, items())
        changed_dates = deepcopy(items())
        for item in changed_dates:
            if "at" in item:
                item["at"] = LATER
            for commit in item.get("commits", []):
                commit["at"] = LATER
        same = batch(client, changed_dates, check=True)
        assert all(not result.get("differs") for result in same.values())
        changed_dates[2], changed_dates[3] = changed_dates[3], changed_dates[2]
        reordered = batch(client, changed_dates, check=True)
        assert reordered["issue-one"]["differs"]["comments"] == 2


def test_checks_reconcile_against_live_pull(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        created = batch(client, items())
        pull = created["pull-one"]["number"]
        assert client.post("/_levers/checks_pending", json={"repo": REPO, "number": pull}).status_code == 200
        result = batch(client, items(), check=True)
        assert result["pull-one"]["differs"]["checks"] == "pending"
        assert client.delete(f"/_levers/checks_pending?repo={REPO}&number={pull}").status_code == 200
        assert not batch(client, items(), check=True)["pull-one"].get("differs")


def test_pull_reconciliation_with_binary_base_file(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        work = tmp_path / "repos" / "work"
        (work / "binary.dat").write_bytes(b"\xff\x00binary")
        subprocess.run(["git", "-C", str(work), "add", "binary.dat"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "binary"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "push", str(tmp_path / "repos" / "octocat" / "hello.git"), "main"],
            check=True,
            capture_output=True,
        )
        created = batch(client, items())
        for check in (True, False):
            result = batch(client, items(), check=check)
            assert not result["pull-one"].get("differs")
            assert result["pull-one"]["head_sha"] == created["pull-one"]["head_sha"]


def test_pull_reconciliation_reports_live_binary_without_rewriting_branch(tmp_path: Path) -> None:
    with forge(tmp_path) as client:
        batch(client, items())
        work = tmp_path / "repos" / "work"
        origin = tmp_path / "repos" / "octocat" / "hello.git"
        subprocess.run(["git", "-C", str(work), "fetch", str(origin), "seed-feature"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "checkout", "-b", "seed-feature", "FETCH_HEAD"], check=True, capture_output=True
        )
        content = b"\xff\x00new binary"
        (work / "new.txt").write_bytes(content)
        subprocess.run(["git", "-C", str(work), "commit", "-am", "binary change"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", str(origin), "seed-feature"], check=True, capture_output=True)
        head = bare_git(tmp_path, "rev-parse", "refs/heads/seed-feature")

        for check in (True, False):
            result = batch(client, items(), check=check)["pull-one"]
            assert not result["created"]
            commits = result["differs"]["commits"]
            assert commits[0][2]["new.txt"] == "hello\n"
            binary = commits[1][2]["new.txt"]
            assert binary["encoding"] == "base64"
            assert base64.b64decode(binary["content"]) == content
            assert bare_git(tmp_path, "rev-parse", "refs/heads/seed-feature") == head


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
