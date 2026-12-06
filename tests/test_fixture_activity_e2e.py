"""File-based activity application against an isolated, provisioned hub and mock forge."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, provisioned_target
from tests.test_fixture_apply_e2e import MOCK, command, get, person, report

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
    f"{', state: closed, state_reason: completed' if n == 8 else ', state: closed, state_reason: not_planned' if n == 7 else ''}}}\n"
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


def test_activity_reads_back_in_each_status_and_a_second_apply_is_refused_until_held_chunks_compare(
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
    time.sleep(5)
    assert chunks(target, tenant)["toy-api#2"]["status"] == "ready"
    held = invariants(target)
    assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr
    again = command(target, "apply", directory, "--tenant", TENANT)
    assert again.returncode == 2 and "comparing a held chunk is not yet applied" in again.stderr, again.stderr


def test_a_refusal_is_made_at_its_line_before_any_write(target: FixtureApplyEnvironment) -> None:
    directory = world(target)
    bad = ACTIVITY.replace("node: signoff, runner: box, decision: {}", "node: build, runner: box, decision: {}")
    (directory / "activity.yaml").write_text(bad)
    refused = command(target, "apply", directory, "--tenant", TENANT)
    line = bad.splitlines().index(next(line for line in bad.splitlines() if "key: gate" in line)) + 1
    assert refused.returncode == 2
    assert f"activity.yaml:{line}: " in refused.stderr and "judged by no human" in refused.stderr, refused.stderr
    assert not (Path(target.env["BZ_HUB_RUNTIME"]) / "fixtures/ledger.db").exists()
    later = ACTIVITY.replace("status: not_ready}", "status: not_ready, runner: self}")
    (directory / "activity.yaml").write_text(later)
    unapplied = command(target, "apply", directory, "--tenant", TENANT)
    assert unapplied.returncode == 2 and "runner self is not yet applied" in unapplied.stderr, unapplied.stderr
