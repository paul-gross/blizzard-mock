"""File-based activity application against an isolated, provisioned hub and mock forge."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import (
    FixtureApplyEnvironment,
    persistence_failure_driver,
    provisioned_target,
)
from tests.support.fixture_runs import MOCK, command, observed_apply, report
from tests.test_fixture_apply_e2e import get, person

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]

TENANT = "activity-proof"

BACKLOG = """\
fixture: 1
kind: backlog
name: work
labels:
  - {repo: toy-api, names: [bug]}
issues:
""" + "".join(
    f"  - {{key: w{n}, repo: toy-api, title: 'Work {n}', body: 'Body of {n}.', author: dana"
    f"{', state: closed, state_reason: completed' if n == 8 else ', state: closed, state_reason: not_planned' if n == 7 else ''}"
    f"{', comments: [{author: dana, body: First}, {author: dana, body: Second}]' if n == 3 else ''}}}\n"
    for n in range(1, 9)
)

RUNNERS = """\
fixture: 1
kind: runners
name: fleet
hosts:
  - key: rack
    name: rack
    presence: online
    workspaces: [{workspace_id: box-ws, env_capacity: 4, claim_limit: 2}]
runners:
  - key: box
    name: box
    host: rack
    presence: online
    gates: [build]
    bindings: [{project: default, workspace: box-ws}]
"""

ACTIVITY = """\
fixture: 1
kind: activity
name: proof
defaults: {graph: review-gated, project: default, urgency: standard}
chunks:
  - {key: nr, work: [w1], status: not_ready}
  - {key: rd, work: [w2], status: ready, after: [nr]}
  - key: rn
    work: [w3]
    status: running
    node: build
    runner: box
    environments: [proof-env-1, proof-env-2]
    questions: [{text: 'Resume?', at: -20m, answer: {text: Yes., by: dana, at: -15m, delivered: true}}]
  - {key: ps, work: [w4], status: paused, paused: {at: -1h, by: dana}}
  - key: wq
    work: [w5]
    status: waiting_on_human
    node: build
    runner: box
    questions: [{text: 'Which way?', options: [left, right], at: -10m}]
  - {key: gate, work: [w6], status: waiting_on_human, node: signoff, runner: box, decision: {}}
  - {key: stp, work: [w7], status: stopped, stopped: {at: -4d, by: dana}}
  - key: dn
    work: [w8]
    status: done
    runner: box
    history: [{node: build, at: -2d}, {node: signoff, at: -2d+40m}, {node: deliver, at: -2d+1h}]
    artifacts: [{name: notes, kind: asset, node: build, content: 'Built it.'}]
  - {key: esc, work: [w9], status: needs_human, node: build, runner: box, escalation: {cause: retries-exhausted, at: -1h}}
"""


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK) as environment:
        yield environment


def world(target: FixtureApplyEnvironment) -> Path:
    directory = target.scratch / "world"
    directory.mkdir(exist_ok=True)
    (directory / "shell.yaml").write_text(
        (MOCK / "fixtures/env/shell.yaml").read_text().replace("${BZ_BASE_BRANCH}", "main")
    )
    (directory / "people.yaml").write_text(
        "fixture: 1\nname: people\nkind: shell\npeople:\n" + person("dana", "dana", "dana@example.test") + "\n"
    )
    (directory / "backlog.yaml").write_text(
        BACKLOG.replace("\n", "\n", 1) + "  - {key: w9, repo: toy-api, title: 'Work 9', body: B, author: dana}\n"
    )
    (directory / "graphs.yaml").write_text((MOCK / "fixtures/starter/graphs.yaml").read_text())
    (directory / "runners.yaml").write_text(RUNNERS)
    (directory / "activity.yaml").write_text(ACTIVITY)
    return directory


def chunks(target: FixtureApplyEnvironment, tenant: str) -> dict[str, dict[str, Any]]:
    """The tenant's chunks by the first issue number each holds, as ``toy-api#<n>``."""
    rows = get(target, "/api/chunks", tenant)["chunks"]
    return {row["work_refs"][0]["label"]: row for row in rows}


def invariants(target: FixtureApplyEnvironment) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MOCK.parent / "blizzard/.venv/bin/blizzard"), "dev", "check-invariants"],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def request_pass(target: FixtureApplyEnvironment, name: str) -> None:
    """Run one pass of a hub sweep now and wait for it to finish; a pass that answers ``failed`` fails the test.

    A timed pass of the same sweep may hold its lock, which the hub answers with a 409 and no pass run: ask again."""
    deadline = time.monotonic() + 30
    while True:
        response = httpx.post(
            target.env["BZ_HUB_URL"] + f"/api/admin/sweeps/{name}/passes", trust_env=False, timeout=60
        )
        if response.status_code != 409 or time.monotonic() > deadline:
            break
        time.sleep(0.2)
    assert response.status_code == 200, (name, response.status_code, response.text)
    answer = response.json()
    assert answer["outcome"] != "failed", (name, answer)


#: A chunk that has not moved reads at its graph's entry node.
EXPECTED = {
    1: ("not_ready", "build"),
    2: ("ready", "build"),
    3: ("running", "build"),
    4: ("paused", "build"),
    5: ("waiting_on_human", "build"),
    6: ("waiting_on_human", "signoff"),
    7: ("stopped", "build"),
    8: ("done", None),
    9: ("needs_human", "build"),
}


def test_activity_reads_back_in_each_status_and_a_second_apply_writes_nothing(
    target: FixtureApplyEnvironment,
) -> None:
    directory = world(target)
    applied = report(command(target, "apply", directory, "--tenant", TENANT))
    assert applied["created"]["chunk"] == 9
    tenant = next(row["tenant_id"] for row in get(target, "/api/admin/tenants") if row["name"] == TENANT)
    found = chunks(target, tenant)
    assert {
        number: (found[f"toy-api#{number}"]["status"], found[f"toy-api#{number}"]["current_node_name"])
        for number in EXPECTED
    } == {number: (status, node) for number, (status, node) in EXPECTED.items()}
    assert found["toy-api#3"]["runner_name"] == "box"
    resumed = get(target, f"/api/chunks/{found['toy-api#3']['chunk_id']}", tenant)
    assert [(q["answered"], q["delivered"]) for q in resumed["questions"]] == [(True, True)]
    assert resumed["route"]["environment_ids"] == ["proof-env-1", "proof-env-2"]
    routed = found["toy-api#3"]
    assert (routed["environment_count"], routed["environments_wanted"]) == (2, 2)
    assert found["toy-api#8"]["terminal"] is True
    assert found["toy-api#2"]["blocked"] is not None
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr
    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    again = report(observed_apply(target, directory, writes, "--tenant", TENANT))
    assert not any(again["created"].values()) and again["unreconciled"] == [], again
    assert writes.read_text() == ""
    detail = get(target, f"/api/chunks/{found['toy-api#8']['chunk_id']}", tenant)
    assert (detail["status"], detail["route"], [h["to_node_name"] for h in detail["history"]]) == (
        "done",
        None,
        ["signoff", "deliver", None],
    )
    assert found["toy-api#8"]["runner_name"] is None
    stopped = get(target, f"/api/chunks/{found['toy-api#7']['chunk_id']}", tenant)
    assert (stopped["status"], stopped["terminal"], stopped["route"]) == ("stopped", True, None)
    item = get(target, f"/api/chunks/{found['toy-api#3']['chunk_id']}/work-items", tenant)["items"][0]
    assert (item["title"], item["body"]) == ("Work 3", "Body of 3.")
    thread = item["comments"]
    assert len(thread) == 2 and "First" in thread[0] and "Second" in thread[1], thread
    unreconciled = ACTIVITY.replace("{key: nr, work: [w1], status: not_ready}", "{key: nr, work: [w1], status: ready}")
    (directory / "activity.yaml").write_text(unreconciled)
    writes.write_text("")
    differing = report(observed_apply(target, directory, writes, "--tenant", TENANT), 3)
    assert [(d["kind"], d["key"], d["field"], d["env"], d["fixture"]) for d in differing["unreconciled"]] == [
        ("chunk", "nr", "status", "not_ready", "ready")
    ]
    assert writes.read_text() == ""
    assert chunks(target, tenant)["toy-api#1"]["status"] == "not_ready"


def test_a_refusal_is_made_at_its_line_before_any_write(target: FixtureApplyEnvironment) -> None:
    directory = world(target)
    bad = ACTIVITY.replace("node: signoff, runner: box, decision: {}", "node: build, runner: box, decision: {}")
    (directory / "activity.yaml").write_text(bad)
    refused = command(target, "apply", directory, "--tenant", TENANT)
    line = bad.splitlines().index(next(line for line in bad.splitlines() if "key: gate" in line)) + 1
    assert refused.returncode == 2
    assert f"activity.yaml:{line}: " in refused.stderr and "judged by no human" in refused.stderr, refused.stderr
    assert not (Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db").exists()
    own = ACTIVITY.replace("status: not_ready}", "status: not_ready, runner: self}")
    (directory / "activity.yaml").write_text(own)
    refused = command(target, "apply", directory, "--tenant", TENANT)
    assert refused.returncode == 2 and "holds no runner for self to name" in refused.stderr, refused.stderr


HUB_BACKLOG = """\
fixture: 1
kind: backlog
name: hub
hub_items:
  - {key: hi-ready, project: default, source: hub, title: 'Hub ready', body: 'A hub item.'}
  - {key: hi-done, project: default, source: hub, title: 'Hub done', body: 'Another hub item.'}
"""

HUB_ACTIVITY = """\
fixture: 1
kind: activity
name: hub
defaults: {graph: default-delivery}
chunks:
  - {key: hub-ready, work: [hi-ready], status: ready}
  - {key: hub-done, work: [hi-done], status: done, runner: box}
"""


def hub_world(target: FixtureApplyEnvironment) -> Path:
    directory = world(target)
    (directory / "activity.yaml").unlink()
    (directory / "hub-backlog.yaml").write_text(HUB_BACKLOG)
    (directory / "hub.yaml").write_text(HUB_ACTIVITY)
    return directory


def tenant_of(target: FixtureApplyEnvironment) -> str:
    return next(row["tenant_id"] for row in get(target, "/api/admin/tenants") if row["name"] == TENANT)


def hub_chunks(target: FixtureApplyEnvironment, tenant: str) -> dict[str, dict[str, Any]]:
    rows = get(target, "/api/chunks", tenant)["chunks"]
    return {row["work_refs"][0]["label"]: row for row in rows if row["work_refs"][0]["label"].startswith("hub")}


def settled(target: FixtureApplyEnvironment, tenant: str) -> list[tuple[str, str]]:
    """Each hub item chunk's status and, for the done one, how its item reads once the hub has drained its close."""
    found = hub_chunks(target, tenant)
    assert len(found) == 2, found
    done = next(row for row in found.values() if row["status"] == "done")
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        request_pass(target, "close_drain")
        item = get(target, f"/api/work-sources/hub/items/{done['work_refs'][0]['ref']}", tenant)
        if item["closed_at"] is not None:
            return sorted((row["status"], item["closure"] if row is done else "-") for row in found.values())
        time.sleep(0.5)
    raise AssertionError("the hub never closed the done chunk's item")


def test_a_chunk_adopts_its_hub_items_chunk_and_the_hub_closes_a_done_ones_item(
    target: FixtureApplyEnvironment,
) -> None:
    directory = hub_world(target)
    applied = report(command(target, "apply", directory, "--tenant", TENANT))
    assert applied["created"]["chunk"] == 2
    assert applied["created"]["hub_item"] == 2
    tenant = tenant_of(target)
    assert settled(target, tenant) == [("done", "delivered"), ("ready", "-")]
    # The done chunk's item closed, so a close pass has run since the apply; run the hub's other passes over it too.
    for name in ("cadence", "event_derivation", "forge_status"):
        request_pass(target, name)
    assert sorted(row["status"] for row in hub_chunks(target, tenant).values()) == ["done", "ready"]
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr
    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    again = report(observed_apply(target, directory, writes, "--tenant", TENANT))
    assert not any(again["created"].values()) and again["unreconciled"] == []
    assert writes.read_text() == ""
    assert len(hub_chunks(target, tenant)) == 2


@pytest.mark.parametrize("boundary", ["after_pending", "after_store_commit"])
def test_an_apply_stopped_around_the_store_commit_finishes_a_hub_items_chunk_on_rerun(
    target: FixtureApplyEnvironment, boundary: str
) -> None:
    directory = hub_world(target)
    failed = subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            persistence_failure_driver(boundary),
            "fixture",
            "apply",
            str(directory),
            "--env",
            "work",
            "--report",
            "json",
            "--tenant",
            TENANT,
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert failed.returncode == 4, (failed.stdout, failed.stderr)
    tenant = tenant_of(target)
    assert len(hub_chunks(target, tenant)) == 2
    finished = report(command(target, "apply", directory, "--tenant", TENANT))
    assert finished["unreconciled"] == []
    assert settled(target, tenant) == [("done", "delivered"), ("ready", "-")]
    assert len(hub_chunks(target, tenant)) == 2
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr


def test_a_hub_items_chunk_a_person_moved_first_is_unreconciled_and_left_alone(
    target: FixtureApplyEnvironment,
) -> None:
    directory = hub_world(target)
    (directory / "hub.yaml").rename(target.scratch / "hub.yaml")
    report(command(target, "apply", directory, "--tenant", TENANT))
    tenant = tenant_of(target)
    minted = hub_chunks(target, tenant)
    assert {row["status"] for row in minted.values()} == {"not_ready"}
    moved = max(minted.values(), key=lambda row: int(row["work_refs"][0]["ref"]))
    response = httpx.post(
        target.env["BZ_HUB_URL"] + f"/api/chunks/{moved['chunk_id']}/promote",
        headers={"X-Blizzard-Tenant": tenant},
        trust_env=False,
    )
    assert response.status_code == 202, response.text
    (target.scratch / "hub.yaml").rename(directory / "hub.yaml")
    differing = report(command(target, "apply", directory, "--tenant", TENANT), 3)
    assert [(d["key"], d["field"], d["env"], d["fixture"]) for d in differing["unreconciled"]] == [
        ("hub-done", "status", "ready", "done"),
        ("hub-done", "runner", None, "box"),
    ]
    now = {row["chunk_id"]: row["status"] for row in hub_chunks(target, tenant).values()}
    assert now[moved["chunk_id"]] == "ready"
    assert sorted(now.values()) == ["ready", "ready"]


def test_earlier_applies_resolve_and_two_prefixes_give_two_worlds(target: FixtureApplyEnvironment) -> None:
    directory = world(target)
    held = directory.parent / "held"
    held.mkdir()
    (directory / "activity.yaml").rename(held / "activity.yaml")
    report(command(target, "apply", directory, "--tenant", TENANT))
    later = report(command(target, "apply", held, "--tenant", TENANT))
    assert later["created"]["chunk"] == 9
    tenant = tenant_of(target)
    assert len(chunks(target, tenant)) == 9
    (held / "activity.yaml").rename(directory / "activity.yaml")
    for prefix in ("p1-", "p2-"):
        copy = report(command(target, "apply", directory, "--tenant", TENANT, "--prefix", prefix))
        assert copy["created"]["chunk"] == 9 and copy["unreconciled"] == []
    assert len(get(target, "/api/chunks", tenant)["chunks"]) == 27
    again = report(command(target, "apply", directory, "--tenant", TENANT, "--prefix", "p1-"))
    assert not any(again["created"].values())
    held_ok = invariants(target)
    assert (held_ok.returncode, held_ok.stdout.strip()) == (0, "invariants hold"), held_ok.stdout + held_ok.stderr


BACKDATED = """\
fixture: 1
kind: activity
name: backdated
defaults: {graph: review-gated}
chunks:
  - {key: dated, work: [w3], status: running, runner: box, history: [{node: build, at: -3s}], node: signoff}
  - {key: undated, work: [w1], status: not_ready}
"""


def test_chunks_dated_before_their_source_was_linked_to_an_older_project_keep_the_invariants(
    target: FixtureApplyEnvironment,
) -> None:
    directory = world(target)
    (directory / "activity.yaml").write_text(BACKDATED)
    older = target.scratch / "older"
    older.mkdir()
    (older / "people.yaml").write_text((directory / "people.yaml").read_text())
    report(command(target, "apply", older, "--tenant", TENANT))  # the tenant and its project, with no source linked
    time.sleep(10)
    applied = report(command(target, "apply", directory, "--tenant", TENANT))
    assert applied["created"]["chunk"] == 2
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr


DELIVERY_TENANT = "delivery-proof"

DELIVERY_BACKLOG = """\
fixture: 1
kind: backlog
name: delivery
issues:
  - {key: d1, repo: toy-api, title: 'Deliver across both', body: 'Two repositories.', author: dana}
  - {key: d2, repo: toy-api, title: 'Delivered', body: 'Landed.', author: dana, state: closed, state_reason: completed}
  - {key: d3, repo: toy-api, title: 'Bounced', body: 'Bounced thrice.', author: dana}
  - {key: d4, repo: toy-api, title: 'Capped', body: 'Bounced six times.', author: dana}
"""

CODEBASE = """\
fixture: 1
kind: codebase
name: {repo}
repo: {{owner: blizzard, name: {repo}, default_branch: main}}
history:
  - message: "chore: scaffold {repo}"
    author: dana
    at: -30d
    files:
      README.md: "# {repo}\\n"
"""

DELIVERY_ACTIVITY = """\
fixture: 1
kind: activity
name: delivery
defaults: {graph: review-gated, project: default, urgency: standard}
chunks:
  - key: across
    work: [d1]
    repositories: [toy-api, toy-web]
    status: delivering
    node: deliver
    runner: box
    history: [{node: build, at: -3h}, {node: signoff, at: -2h}]
    pull_requests:
      - {repo: toy-api, branch: across-api, state: merged, at: -30m}
      - {repo: toy-web, branch: across-web, state: open}
  - key: landed
    work: [d2]
    status: done
    runner: box
    history: [{node: build, at: -2d}, {node: signoff, at: -2d+40m}, {node: deliver, at: -2d+1h, choice: landed}]
    pull_requests: [{repo: ledger, branch: landed, state: merged}]
  - key: bounced
    work: [d3]
    status: running
    node: build
    runner: box
    history:
      - {node: build, at: -8h}
      - {node: signoff, at: -7h}
      - {node: deliver, at: -6h, choice: conflict}
      - {node: build, at: -5h}
      - {node: signoff, at: -4h30m}
      - {node: deliver, at: -4h, choice: conflict}
      - {node: build, at: -3h}
      - {node: signoff, at: -2h30m}
      - {node: deliver, at: -2h, choice: failure}
    pull_requests: [{repo: toy-web, branch: bounced, state: merged, at: -2h}]
    bounces: [{cause: conflict, at: -5h50m}, {cause: conflict, at: -3h50m}, {cause: failure, at: -1h50m}]
  - key: capped
    work: [d4]
    status: needs_human
    node: deliver
    runner: box
    history: [{node: build, at: -8h}, {node: signoff, at: -7h}]
    escalation: {cause: bounce-cap, at: -1m}
    pull_requests: [{repo: toy-web, branch: capped, state: open}]
    bounces: [CAPPED]
"""


def capped(bounces: int) -> str:
    listed = ", ".join(f"{{cause: conflict, at: -{60 - 5 * n}m}}" for n in range(bounces))
    return DELIVERY_ACTIVITY.replace("CAPPED", listed)


def delivery_world(target: FixtureApplyEnvironment) -> Path:
    directory = world(target)
    for name in ("backlog.yaml", "activity.yaml"):
        (directory / name).unlink()
    (directory / "backlog.yaml").write_text(DELIVERY_BACKLOG)
    (directory / "shell.yaml").write_text(
        (directory / "shell.yaml")
        .read_text()
        .replace("repositories: [toy-api, toy-web]", "repositories: [ledger, toy-api, toy-web]")
        .replace(
            "projects:",
            "  - {slug: ledger, name: ledger, forge: mock, owner: blizzard, repo: ledger, base_branch: main,\n"
            "     credential: mock-forge}\nprojects:",
        )
    )
    (directory / "codebase-ledger.yaml").write_text(CODEBASE.format(repo="ledger"))
    (directory / "activity.yaml").write_text(capped(6))
    graphs = (directory / "graphs.yaml").read_text()
    assert graphs.count("          action: land\n") == 1
    (directory / "graphs.yaml").write_text(
        graphs.replace("          action: land\n", "          action: land\n          poll_interval: 2\n")
    )
    return directory


def forge(target: FixtureApplyEnvironment, path: str) -> Any:
    response = httpx.get(
        target.env["BZ_FORGE_URL"] + path, headers={"Authorization": "token mock-forge-token"}, trust_env=False
    )
    response.raise_for_status()
    return response.json()


def git(target: FixtureApplyEnvironment, repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    origins = target.layout.origins
    origin = next(path for path in (origins / f"{repo}.git", origins / f"blizzard/{repo}.git") if path.is_dir())
    return subprocess.run(["git", "-C", str(origin), *args], capture_output=True, text=True, timeout=30)


def delivered(target: FixtureApplyEnvironment, tenant: str) -> dict[str, dict[str, Any]]:
    """Each delivery world chunk's detail, by the label of its first forge issue."""
    rows = get(target, "/api/chunks", tenant)["chunks"]
    return {row["work_refs"][0]["label"]: get(target, f"/api/chunks/{row['chunk_id']}", tenant) for row in rows}


def holds(target: FixtureApplyEnvironment) -> None:
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr


def hub_node_polls(target: FixtureApplyEnvironment) -> int:
    """How many wait polls the hub has recorded at hub command nodes, across every chunk. The delivery world's only
    hub command node that waits is the land node, so its polls are what move this count."""
    with sqlite3.connect(Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db") as db:
        return db.execute("SELECT COUNT(*) FROM hub_node_poll").fetchone()[0]


def hub_node_polled(target: FixtureApplyEnvironment, before: int, wanted: int) -> None:
    """Run the hub's passes until its hub command nodes have been polled ``wanted`` times since ``before``."""
    deadline = time.monotonic() + 60
    while hub_node_polls(target) - before < wanted:
        assert time.monotonic() < deadline, (
            f"the land node was polled {hub_node_polls(target) - before} times, not {wanted}"
        )
        for name in ("cadence", "event_derivation", "forge_status", "close_drain"):
            request_pass(target, name)
        time.sleep(1)


def test_delivery_reads_back_lands_on_the_origin_survives_hub_polls_and_a_second_apply_writes_nothing(
    target: FixtureApplyEnvironment,
) -> None:
    directory = delivery_world(target)
    (directory / "activity.yaml").write_text(capped(5))
    refused = command(target, "apply", directory, "--tenant", DELIVERY_TENANT)
    assert refused.returncode == 2 and "follows more than 5 bounces at node deliver, not 5" in refused.stderr
    assert not (Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db").exists()
    (directory / "activity.yaml").write_text(capped(6))
    applied = report(command(target, "apply", directory, "--tenant", DELIVERY_TENANT))
    assert applied["created"]["chunk"] == 4 and applied["unreconciled"] == [], applied
    tenant = next(row["tenant_id"] for row in get(target, "/api/admin/tenants") if row["name"] == DELIVERY_TENANT)
    holds(target)
    polled_before = hub_node_polls(target)
    pulls = {
        repo: {pull["head"]["ref"]: pull for pull in forge(target, f"/repos/blizzard/{repo}/pulls?state=all")}
        for repo in ("toy-api", "toy-web", "ledger")
    }
    assert {repo: {branch: pull["state"] for branch, pull in held.items()} for repo, held in pulls.items()} == {
        "toy-api": {"across-api": "closed"},
        "toy-web": {"across-web": "open", "bounced": "closed", "capped": "open"},
        "ledger": {"landed": "closed"},
    }
    for repo, held in pulls.items():
        for branch, pull in held.items():
            listed = git(target, repo, "ls-remote", ".", f"refs/heads/{branch}").stdout.split()
            assert listed[:1] == [pull["head"]["sha"]], (repo, branch, listed)
    found = delivered(target, tenant)
    across = found["toy-api#1"]
    assert (across["status"], across["current_node_name"]) == ("delivering", "deliver")
    assert [(row["repo"], row["commit_hash"]) for row in across["landed_repos"]] == [
        ("blizzard/toy-api", pulls["toy-api"]["across-api"]["merge_commit_sha"])
    ]
    assert [(row["repo"], row["number"]) for row in across["open_prs"]] == [
        ("blizzard/toy-web", pulls["toy-web"]["across-web"]["number"])
    ]
    done = found["toy-api#2"]
    assert done["status"] == "done"
    assert done["landed_repos"][0]["commit_hash"] == pulls["ledger"]["landed"]["merge_commit_sha"]
    for repo, row in (("ledger", done["landed_repos"][0]), ("toy-api", across["landed_repos"][0])):
        on_base = git(target, repo, "merge-base", "--is-ancestor", row["commit_hash"], "refs/heads/main")
        assert on_base.returncode == 0, (repo, on_base.stderr)
    bounced = found["toy-api#3"]
    assert [row["cause"] for row in bounced["bounces"]] == ["conflict", "conflict", "failure"]
    assert [len(json.loads(row["envelope"])["unlanded"]) for row in bounced["bounces"]] == [1, 1, 0]
    capped_chunk = found["toy-api#4"]
    assert (capped_chunk["status"], capped_chunk["escalation"]["cause"], len(capped_chunk["bounces"])) == (
        "needs_human",
        "bounce-cap",
        6,
    )
    # The land node answers at least twice, and the hub's passes run, before the chunks are read again.
    hub_node_polled(target, polled_before, 2)
    holds(target)
    after = delivered(target, tenant)
    assert {label: (row["status"], row["current_node_name"]) for label, row in after.items()} == {
        label: (row["status"], row["current_node_name"]) for label, row in found.items()
    }
    polled = after["toy-api#1"]
    assert any(row["kind"] == "turn-ended" and row["outcome"] == "pending" for row in polled["flow_record"])
    assert len(polled["landed_repos"]) == 1 and len(polled["open_prs"]) == 1
    assert sorted(row["name"] for row in polled["artifacts"]) == sorted(row["name"] for row in across["artifacts"])
    assert forge(target, "/repos/blizzard/toy-api/issues/1")["state"] == "open"
    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    again = report(observed_apply(target, directory, writes, "--tenant", DELIVERY_TENANT))
    assert not any(again["created"].values()) and again["unreconciled"] == [], again
    assert writes.read_text() == ""
    assert {repo: len(forge(target, f"/repos/blizzard/{repo}/pulls?state=all")) for repo in pulls} == {
        repo: len(held) for repo, held in pulls.items()
    }
    # A delivering chunk with no open pull request is refused, so the escalated chunk's open one is declared merged.
    merged = capped(6).replace("branch: capped, state: open", "branch: capped, state: merged")
    (directory / "activity.yaml").write_text(merged)
    differing = report(observed_apply(target, directory, writes, "--tenant", DELIVERY_TENANT), 3)
    assert [(d["key"], d["field"], d["env"], d["fixture"]) for d in differing["unreconciled"]] == [
        ("capped", "pull_requests.0.state", "open", "merged")
    ], differing
    assert writes.read_text() == ""
    assert forge(target, f"/repos/blizzard/toy-web/pulls/{pulls['toy-web']['capped']['number']}")["state"] == "open"


USAGE_TENANT = "usage-proof"

USAGE_ACTIVITY = """\
fixture: 1
kind: activity
name: ledger
defaults: {graph: review-gated, project: default, urgency: standard}
chunks:
  - key: live
    work: [w1]
    status: running
    node: build
    runner: box
    usage: [{kind: spawn, node: build, model: m, input_tokens: 1000, output_tokens: 100, cost_usd: null}]
  - key: asked
    work: [w2]
    status: running
    node: build
    runner: box
    usage: {generate: {every: 1h, for: 7d, models: [m], cost_per_call: [0.02, 0.40]}}
events:
  - {kind: turn-interrupted, at: -1h, chunk: live}
  - {key: noted, kind: flow-landed, at: -30m, message: 'Shipped the fix.'}
generate: {count: 30, over: 2d, severities: {info: 0.5, warning: 0.5}}
"""


def usage_world(target: FixtureApplyEnvironment) -> Path:
    directory = world(target)
    (directory / "activity.yaml").write_text(USAGE_ACTIVITY)
    return directory


def fixture_events(target: FixtureApplyEnvironment, tenant: str) -> list[dict[str, Any]]:
    """The tenant's events an apply wrote, told apart from the hub's own and open escalations by their ``detail``."""
    rows = get(target, "/api/events?limit=200", tenant)["events"]
    return [row for row in rows if isinstance(row["detail"], dict) and "fixture_event" in row["detail"]]


def drawn_events(events: list[dict[str, Any]]) -> list[tuple[float, str]]:
    """Each event's offset from its apply's instant, read off the ``noted`` event at ``-30m``, with its kind."""
    [noted] = [row for row in events if row["message"] == "Shipped the fix."]
    instant = datetime.fromisoformat(noted["recorded_at"]) + timedelta(minutes=30)
    return sorted(
        (round((datetime.fromisoformat(row["recorded_at"]) - instant).total_seconds()), row["kind"]) for row in events
    )


def tenant_named(target: FixtureApplyEnvironment, name: str) -> str:
    return next(row["tenant_id"] for row in get(target, "/api/admin/tenants") if row["name"] == name)


def usage_of(target: FixtureApplyEnvironment, tenant: str) -> dict[str, list[dict[str, Any]]]:
    """Each chunk's usage rows, by the first issue it holds."""
    return {
        label: get(target, f"/api/chunks/{row['chunk_id']}", tenant)["usage"]
        for label, row in chunks(target, tenant).items()
    }


def test_usage_and_events_read_back_a_rerun_writes_nothing_and_a_held_event_is_compared(
    target: FixtureApplyEnvironment,
) -> None:
    directory = usage_world(target)
    applied = report(command(target, "apply", directory, "--tenant", USAGE_TENANT))
    assert (applied["created"]["chunk"], applied["created"]["event"]) == (2, 32), applied
    tenant = tenant_named(target, USAGE_TENANT)
    found = chunks(target, tenant)
    assert found["toy-api#1"]["cost"]["cost_partial"] is True
    assert found["toy-api#2"]["cost"]["cost_partial"] is False and found["toy-api#2"]["cost"]["cost_usd"] > 0
    usage = usage_of(target, tenant)
    assert len(usage["toy-api#2"]) == 168
    assert all(0.02 <= row["cost_usd"] <= 0.40 for row in usage["toy-api#2"])
    events = fixture_events(target, tenant)
    assert len(events) == 32
    generated = [row for row in events if row["kind"] not in {"turn-interrupted", "flow-landed"}]
    assert {row["severity"] for row in generated} <= {"info", "warning"}
    [interrupted] = [row for row in events if row["chunk_id"] == found["toy-api#1"]["chunk_id"]]
    assert (interrupted["kind"], interrupted["message"]) == ("turn-interrupted", "Turn interrupted.")
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr

    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    again = report(observed_apply(target, directory, writes, "--tenant", USAGE_TENANT))
    assert not any(again["created"].values()) and again["unreconciled"] == [], again
    assert writes.read_text() == ""

    (directory / "activity.yaml").write_text(USAGE_ACTIVITY.replace("Shipped the fix.", "Shipped it twice."))
    differing = report(command(target, "apply", directory, "--tenant", USAGE_TENANT), 3)
    assert [(d["kind"], d["key"], d["field"]) for d in differing["unreconciled"]] == [("event", "noted", "message")]
    assert sorted(row["message"] for row in fixture_events(target, tenant)) == sorted(row["message"] for row in events)

    grown = USAGE_ACTIVITY.replace(
        "  - {key: noted,", "  - {kind: worker-no-progress, at: -20m}\n  - {key: noted,"
    ).replace("\ngenerate: {count", "\n  - {kind: work-item-closed, at: -5m}\ngenerate: {count")
    (directory / "activity.yaml").write_text(grown)
    added = report(command(target, "apply", directory, "--tenant", USAGE_TENANT))
    assert added["created"] == {"event": 2} and added["unreconciled"] == [], added
    after = fixture_events(target, tenant)
    assert len(after) == 34
    assert [row["message"] for row in after].count("Shipped the fix.") == 1

    log = target.scratch / "log"
    log.mkdir()
    (log / "events.yaml").write_text(
        "fixture: 1\nkind: activity\nname: notes\nevents:\n"
        "  - {kind: credential-check, at: -1h}\n  - {key: kept, kind: flow-landed, at: now, message: Copied.}\n"
    )
    for prefix in ("p1-", "p2-"):
        copy = report(command(target, "apply", log, "--tenant", USAGE_TENANT, "--prefix", prefix))
        assert copy["created"] == {"event": 2}, copy
    copies = fixture_events(target, tenant)
    assert len(copies) == 38
    assert [row["message"] for row in copies].count("Copied.") == 2
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr


def test_another_seed_into_a_fresh_tenant_gives_as_many_rows_with_other_values(
    target: FixtureApplyEnvironment,
) -> None:
    directory = usage_world(target)
    report(command(target, "apply", directory, "--tenant", USAGE_TENANT))
    report(command(target, "apply", directory, "--tenant", "usage-reseeded", "--seed", "2"))
    first, second = (tenant_named(target, name) for name in (USAGE_TENANT, "usage-reseeded"))
    usage = [usage_of(target, tenant)["toy-api#2"] for tenant in (first, second)]
    assert len(usage[0]) == len(usage[1]) == 168
    assert [row["cost_usd"] for row in usage[0]] != [row["cost_usd"] for row in usage[1]]
    events = [fixture_events(target, tenant) for tenant in (first, second)]
    assert len(events[0]) == len(events[1]) == 32
    drawn = [drawn_events(rows) for rows in events]
    assert drawn[0] != drawn[1]


@pytest.mark.parametrize("boundary", ["after_pending", "after_store_commit"])
def test_an_apply_stopped_around_the_store_commit_is_finished_by_a_rerun_with_no_row_doubled(
    target: FixtureApplyEnvironment, boundary: str
) -> None:
    directory = usage_world(target)
    failed = subprocess.run(
        [
            str(MOCK / ".venv/bin/python"),
            "-c",
            persistence_failure_driver(boundary),
            "fixture",
            "apply",
            str(directory),
            "--env",
            "work",
            "--report",
            "json",
            "--tenant",
            USAGE_TENANT,
        ],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert failed.returncode == 4, (failed.stdout, failed.stderr)
    finished = report(command(target, "apply", directory, "--tenant", USAGE_TENANT))
    assert finished["unreconciled"] == [], finished
    tenant = tenant_named(target, USAGE_TENANT)
    usage = usage_of(target, tenant)
    assert (len(usage["toy-api#1"]), len(usage["toy-api#2"])) == (1, 168)
    assert len(fixture_events(target, tenant)) == 32
    again = report(command(target, "apply", directory, "--tenant", USAGE_TENANT))
    assert not any(again["created"].values()), again
