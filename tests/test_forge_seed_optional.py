"""Only declared optional fields participate in seed reconciliation."""

from pathlib import Path

from tests.forge_world import REPO, forge


def test_omitted_optional_fields_do_not_report_differences(tmp_path: Path) -> None:
    at = "2026-01-01T00:00:00Z"
    label: dict[str, object] = {"op": "label", "repo": REPO, "name": "ready", "color": "abcdef"}
    issue: dict[str, object] = {
        "op": "issue",
        "key": "issue",
        "repo": REPO,
        "title": "Issue",
        "body": "",
        "labels": [],
        "author": "alice",
        "at": at,
        "state": "closed",
        "state_reason": "completed",
    }
    pull: dict[str, object] = {
        "op": "pull",
        "key": "pull",
        "repo": REPO,
        "branch": "seed",
        "base": "main",
        "title": "Pull",
        "body": "",
        "author": "alice",
        "at": at,
        "state": "open",
        "commits": [{"message": "change", "author": "alice", "at": at, "files": {"seed": "new"}}],
        "checks": "pending",
    }
    with forge(tmp_path) as client:
        assert client.post("/_seed/batch", json={"items": [label, issue, pull]}).status_code == 200
        for item, field in ((label, "color"), (issue, "state_reason"), (pull, "checks")):
            omitted = {key: value for key, value in item.items() if key != field}
            response = client.post("/_seed/batch", json={"items": [omitted], "check": True})
            assert response.status_code == 200
            assert field not in response.json()["results"][0].get("differs", {})
