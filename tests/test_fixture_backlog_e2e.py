"""File-based backlog application against an isolated, provisioned hub and mock forge."""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, failing_forge, provisioned_target
from tests.support.fixture_runs import MOCK, command, report
from tests.test_fixture_apply_e2e import get, people_document, person, shell

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]

BACKLOG = """fixture: 1
kind: backlog
name: work
labels:
  - {repo: toy-api, names: [bug, triage]}
issues:
  - key: checkout-500
    repo: toy-api
    title: Checkout fails
    body: Checkout returns 500.
    labels: [bug]
    author: dana
    comments:
      generate: {comments: 3, authors: [dana]}
  - key: dropped
    repo: toy-api
    title: Dropped idea
    body: Not planned.
    author: dana
    state: closed
    state_reason: not_planned
"""


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK) as environment:
        report(command(environment, "apply", shell(environment)))
        report(command(environment, "apply", people_document(environment, person("dana", "dana", "dana@example.test"))))
        yield environment


def forge(target: FixtureApplyEnvironment, path: str) -> Any:
    response = httpx.get(target.env["BZ_FORGE_URL"] + path, params={"state": "all"}, trust_env=False)
    response.raise_for_status()
    return response.json()


def issues(target: FixtureApplyEnvironment) -> dict[int, tuple[str, str, int]]:
    """Every toy-api issue by number: its title, state, and comment count."""
    return {
        issue["number"]: (
            issue["title"],
            issue["state"],
            len(forge(target, f"/repos/blizzard/toy-api/issues/{issue['number']}/comments")),
        )
        for issue in forge(target, "/repos/blizzard/toy-api/issues")
    }


def ledger(target: FixtureApplyEnvironment) -> bytes:
    return (Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db").read_bytes()


def document(target: FixtureApplyEnvironment, text: str = BACKLOG) -> Path:
    path = target.scratch / "backlog.yaml"
    path.write_text(text)
    return path


def test_backlog_reads_back_ingests_copies_by_prefix_and_refuses_or_reports_changes(
    target: FixtureApplyEnvironment,
) -> None:
    backlog = document(target)
    before, ledger_before = issues(target), ledger(target)

    prospective = report(command(target, "check", backlog))
    assert prospective["created"] == {"label": 2, "issue": 2}
    assert (issues(target), ledger(target)) == (before, ledger_before)

    applied = report(command(target, "apply", backlog))
    assert applied["created"] == prospective["created"] and applied["unreconciled"] == []
    assert {label["name"] for label in forge(target, "/repos/blizzard/toy-api/labels")} >= {"bug", "triage"}
    written = {title: (number, state, count) for number, (title, state, count) in issues(target).items()}
    number = written["Checkout fails"][0]
    assert written["Checkout fails"][1:] == ("open", 3)
    assert written["Dropped idea"][1:] == ("closed", 0)
    issue = forge(target, f"/repos/blizzard/toy-api/issues/{number}")
    assert (issue["user"]["login"], [label["name"] for label in issue["labels"]]) == ("dana", ["bug"])
    thread = forge(target, f"/repos/blizzard/toy-api/issues/{number}/comments")

    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]
    chunk = httpx.post(
        target.env["BZ_HUB_URL"] + "/api/chunks",
        headers={"X-Blizzard-Tenant": tenant},
        json={"tokens": [f"toy-api#{number}"]},
        trust_env=False,
    )
    assert chunk.status_code == 201, chunk.text
    [item] = get(target, f"/api/chunks/{chunk.json()['chunk_id']}/work-items", tenant)["items"]
    assert (item["title"], item["body"]) == ("Checkout fails", "Checkout returns 500.")
    assert item["comments"] == [comment["body"] for comment in thread]

    held, rows = issues(target), ledger(target)
    again = report(command(target, "apply", backlog))
    assert not any(again["created"].values())
    assert (issues(target), ledger(target)) == (held, rows)

    for prefix in ("p1-", "p2-"):
        copy = report(command(target, "apply", backlog, "--prefix", prefix))
        assert copy["created"] == {"issue": 2}
    copies = issues(target)
    assert len(copies) == 6
    assert sorted(title for title, _, _ in copies.values()).count("Checkout fails") == 3
    for prefix in ("p1-", "p2-"):
        assert not any(report(command(target, "apply", backlog, "--prefix", prefix))["created"].values())
    assert issues(target) == copies

    rows = ledger(target)
    document(target, BACKLOG.replace("title: Checkout fails", "title: Checkout breaks"))
    for verb in ("check", "apply"):
        result = report(command(target, verb, backlog), 3)
        assert [(d["kind"], d["key"], d["field"]) for d in result["unreconciled"]] == [
            ("issue", "checkout-500", "title")
        ]
    document(target, BACKLOG.replace("state: closed\n    state_reason: not_planned", "state: open"))
    result = report(command(target, "apply", backlog), 3)
    assert [(d["key"], d["field"], d["env"]) for d in result["unreconciled"]] == [("dropped", "state", "closed")]
    assert (issues(target), ledger(target)) == (copies, rows)

    document(target, BACKLOG.replace("labels: [bug]", "labels: [bug, wontfix]").replace("key: dropped", "key: fresh"))
    for verb in ("check", "apply"):
        refused = command(target, verb, backlog)
        assert refused.returncode == 2, (refused.stdout, refused.stderr)
        assert f"{backlog}:11: label wontfix is not declared" in refused.stderr
    assert (issues(target), ledger(target)) == (copies, rows)


HUB_ITEM = """fixture: 1
kind: backlog
name: intake
hub_items:
  - key: intake
    source: hub
    project: default
    title: Triage the queue
    body: Sort what came in overnight.
"""

ITEMS_PATH = "/api/work-sources/hub/items?project=default"
#: A path no apply posts to, so the relay only observes.
UNFAILED = "/unposted"


def hub_rows(target: FixtureApplyEnvironment) -> list[tuple[object, ...]]:
    with sqlite3.connect(Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db") as db:
        return db.execute(
            "SELECT key, minted_id, after_ref, state FROM fixture_keys WHERE kind = 'hub_item' ORDER BY key"
        ).fetchall()


def test_a_hub_item_is_minted_once_and_compared_after(target: FixtureApplyEnvironment) -> None:
    backlog = document(target, HUB_ITEM)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]

    with target.failing_hub(UNFAILED) as requests:
        assert report(command(target, "apply", backlog))["created"] == {"hub_item": 1}
    assert [path for method, path, _ in requests if method == "POST" and path == ITEMS_PATH] == [ITEMS_PATH]
    [(key, chunk, after_ref, state)] = hub_rows(target)
    assert (key, after_ref, state) == ("intake", None, "done")
    [item] = get(target, f"/api/chunks/{chunk}/work-items", tenant)["items"]
    assert (item["title"], item["body"]) == ("Triage the queue", "Sort what came in overnight.")

    assert not any(report(command(target, "apply", backlog))["created"].values())
    assert hub_rows(target) == [("intake", chunk, None, "done")]

    document(target, HUB_ITEM.replace("title: Triage the queue", "title: Triage the backlog"))
    result = report(command(target, "apply", backlog), 3)
    assert [(d["kind"], d["key"], d["field"], d["env"]) for d in result["unreconciled"]] == [
        ("hub_item", "intake", "title", "Triage the queue")
    ]


def test_a_hub_item_posted_before_a_crash_is_adopted_and_two_candidates_refuse(
    target: FixtureApplyEnvironment,
) -> None:
    backlog = document(target, HUB_ITEM)
    tenant = get(target, "/api/me")["tenants"][0]["tenant_id"]

    with target.failing_hub(ITEMS_PATH, after_effect=True):
        stopped = command(target, "apply", backlog)
    assert stopped.returncode == 4, (stopped.stdout, stopped.stderr)
    [(_, minted, after_ref, state)] = hub_rows(target)
    assert (minted, state) == (None, "pending") and isinstance(after_ref, int)

    with target.failing_hub(UNFAILED) as requests:
        recovered = report(command(target, "apply", backlog))
    assert [path for method, path, _ in requests if method == "POST" and path == ITEMS_PATH] == []
    assert recovered["unreconciled"] == []
    [(_, chunk, _, state)] = hub_rows(target)
    assert state == "done"
    [item] = get(target, f"/api/chunks/{chunk}/work-items", tenant)["items"]
    assert item["title"] == "Triage the queue"

    copy = document(target, HUB_ITEM.replace("key: intake", "key: copy"))
    with target.failing_hub(ITEMS_PATH, after_effect=True):
        assert command(target, "apply", copy).returncode == 4
    twin = httpx.post(
        target.env["BZ_HUB_URL"] + ITEMS_PATH,
        headers={"X-Blizzard-Tenant": tenant},
        json={"title": "Triage the queue", "body": "Sort what came in overnight."},
        trust_env=False,
    )
    assert twin.status_code == 201, twin.text
    refs = [int(after_ref), int(after_ref) + 1, int(after_ref) + 2]
    refused = command(target, "apply", copy)
    assert refused.returncode == 2, (refused.stdout, refused.stderr)
    assert f"hub item copy has 2 recovery candidates: refs {refs[1]}, {refs[2]}" in refused.stderr


def test_a_multi_request_backlog_stopped_after_one_write_finishes_on_rerun(target: FixtureApplyEnvironment) -> None:
    text = "fixture: 1\nkind: backlog\nname: bulk\nlabels: [{repo: toy-api, names: [bug]}]\nissues:\n" + "".join(
        f"  - {{key: bulk-{n}, repo: toy-api, title: Bulk {n}, body: B, labels: [bug], author: dana,"
        " comments: {generate: {comments: 60, authors: [dana]}}}\n"
        for n in range(3)
    )
    backlog = document(target, text)
    stopped = subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            failing_forge(1),
            "fixture",
            "apply",
            str(backlog),
            "--env",
            "work",
            "--report",
            "json",
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert stopped.returncode == 4, (stopped.stdout, stopped.stderr)
    assert [title for title, _, _ in issues(target).values()] == ["Bulk 0"]

    finished = report(command(target, "apply", backlog))
    assert finished["unreconciled"] == []
    assert finished["created"] == {"issue": 2}
    assert sorted(issues(target).values()) == [(f"Bulk {n}", "open", 60) for n in range(3)]
    assert report(command(target, "apply", backlog))["unreconciled"] == []
