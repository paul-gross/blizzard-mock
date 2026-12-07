"""File-based activity application against an isolated, provisioned hub and mock forge."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import (
    FixtureApplyEnvironment,
    persistence_failure_driver,
    provisioned_target,
)
from tests.test_fixture_apply_e2e import MOCK, command, get, observed_apply, person, report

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
runners:
  - key: box
    name: box
    presence: online
    gates: [build]
    projects: [default]
    subscriptions: []
"""

ACTIVITY = """\
fixture: 1
kind: activity
name: proof
defaults: {graph: review-gated, project: default, urgency: standard}
chunks:
  - {key: nr, work: [w1], status: not_ready}
  - {key: rd, work: [w2], status: ready, after: [nr]}
  - {key: rn, work: [w3], status: running, node: build, runner: box}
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


#: The longest of the hub's fixed sweep intervals that can touch a chunk.
HUB_PASS_SECONDS = 60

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
    unapplied = ACTIVITY.replace("status: not_ready}", "status: not_ready, runner: self}")
    (directory / "activity.yaml").write_text(unapplied)
    unapplied = command(target, "apply", directory, "--tenant", TENANT)
    assert unapplied.returncode == 2 and "runner self is not yet applied" in unapplied.stderr, unapplied.stderr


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
        item = get(target, f"/api/work-sources/hub/items/{done['work_refs'][0]['ref']}", tenant)
        if item["closed_at"] is not None:
            return sorted((row["status"], item["closure"] if row is done else "-") for row in found.values())
        time.sleep(1)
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
    # The done chunk's item closed, so a hub pass has run since the apply; wait out a whole interval for the rest.
    time.sleep(HUB_PASS_SECONDS + 5)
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
