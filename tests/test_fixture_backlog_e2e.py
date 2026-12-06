"""File-based backlog application against an isolated, provisioned hub and mock forge."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, failing_forge, provisioned_target
from tests.test_fixture_apply_e2e import MOCK, command, get, people_document, person, report, shell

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
