"""``runner: self`` applied against an isolated hub, mock forge and live runner, stepped through its ticks."""

from __future__ import annotations

import sqlite3
import subprocess
import time
import tomllib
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
from tests.test_fixture_activity_e2e import fixture_events
from tests.test_fixture_apply_e2e import MOCK, command, get, observed_apply, person, report

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]

#: The runner's first tick joins the hub and prepares its workspace.
TICK_SECONDS = 240
LAST_TURN = "Both options hold up; which should I take?"

BACKLOG = """\
fixture: 1
kind: backlog
name: work
issues:
""" + "".join(
    f"  - {{key: w{n}, repo: toy-api, title: 'Work {n}', body: B, author: dana"
    f"{', state: closed, state_reason: completed' if n == 6 else ''}"
    f"{', state: closed, state_reason: not_planned' if n == 7 else ''}}}\n"
    for n in range(1, 22)
)

ACTIVITY = f"""\
fixture: 1
kind: activity
name: proof
defaults: {{graph: review-gated, project: default, urgency: standard}}
chunks:
  - {{key: rd, work: [w1], status: ready}}
  - key: wq
    work: [w2]
    status: waiting_on_human
    node: build
    runner: self
    questions: [{{text: 'Which way?', options: [left, right], at: -10m}}]
    transcript: {{generate: {{turns: 40}}, then: [{{role: assistant, text: '{LAST_TURN}'}}]}}
  - key: esc
    work: [w3]
    status: needs_human
    node: build
    runner: self
    escalation: {{cause: retries-exhausted, at: -1h}}
    takeover: {{by: dana, at: -5m}}
    transcript: {{generate: {{turns: 6}}, finalized: true}}
  - {{key: rn, work: [w4], status: running, node: build, runner: self}}
  - {{key: gate, work: [w5], status: waiting_on_human, node: signoff, runner: self, decision: {{}}}}
  - key: dn
    work: [w6]
    status: done
    runner: self
    history: [{{node: build, at: -2d}}, {{node: signoff, at: -2d+40m}}, {{node: deliver, at: -2d+1h}}]
  - {{key: stp, work: [w7], status: stopped, node: build, runner: self, stopped: {{at: -4d, by: dana}}}}
  - key: ship
    work: [w20]
    status: delivering
    node: deliver
    runner: self
    history: [{{node: build, choice: built, at: -50m}}, {{node: signoff, choice: approve, at: -40m}}]
    pull_requests: [{{repo: toy-api, branch: fixture/ship, state: open}}]
  - key: bnc
    work: [w21]
    status: waiting_on_human
    node: build
    runner: self
    history: [{{node: build, at: -5h}}, {{node: signoff, at: -4h}}, {{node: deliver, at: -3h, choice: conflict}}]
    bounces: [{{cause: conflict, at: -2h50m}}]
    questions: [{{text: 'Rebase or merge?', options: [rebase, merge], at: -5m}}]
events:
  - {{kind: worker-lost, at: -1h, chunk: rn, runner: self, message: Lost its worker.}}
"""

EXPECTED = {
    "toy-api#1": "ready",
    "toy-api#2": "waiting_on_human",
    "toy-api#3": "needs_human",
    "toy-api#4": "running",
    "toy-api#5": "waiting_on_human",
    "toy-api#6": "done",
    "toy-api#7": "stopped",
    "toy-api#20": "delivering",
    "toy-api#21": "waiting_on_human",
}


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK, "s") as environment:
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
    (directory / "backlog.yaml").write_text(BACKLOG)
    # A host's own tenant need not hold the packaged graphs the starter world names.
    graphs = (MOCK / "fixtures/starter/graphs.yaml").read_text()
    (directory / "graphs.yaml").write_text(graphs.replace("packaged: [bas-dwf, garden-routine]\n", ""))
    (directory / "activity.yaml").write_text(ACTIVITY)
    return directory


def start_runner(target: FixtureApplyEnvironment) -> tuple[str, str]:
    """The host's address, and the one its runner's own routes mount at."""
    host = target.start_runner()
    document = tomllib.loads((Path(target.env["BZ_RUNNER_RUNTIME"]) / "blizzard-host.toml").read_text())
    return host, f"{host}/runners/{document['runner'][0]['id']}"


def runner_read(url: str, path: str) -> Any:
    response = httpx.get(url + path, trust_env=False, timeout=30)
    assert response.status_code == 200, (path, response.text)
    return response.json()


def tick(url: str) -> None:
    deadline = time.monotonic() + TICK_SECONDS
    while time.monotonic() < deadline:
        response = httpx.post(url + "/api/ticks", trust_env=False, timeout=TICK_SECONDS)
        if response.status_code != 409:
            assert response.status_code == 200, response.text
            assert response.json()["error"] is None, response.text
            return
        time.sleep(1)
    raise AssertionError("the runner never took a tick")


def runner_store(target: FixtureApplyEnvironment, sql: str) -> list[tuple[Any, ...]]:
    database = Path(target.env["BZ_RUNNER_RUNTIME"]) / "data" / "host.db"
    host = tomllib.loads((database.parent.parent / "blizzard-host.toml").read_text())
    assert "db_url" not in host
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def statuses(target: FixtureApplyEnvironment) -> dict[str, str]:
    return {row["work_refs"][0]["label"]: row["status"] for row in get(target, "/api/chunks")["chunks"]}


def chunk_ids(target: FixtureApplyEnvironment) -> dict[str, str]:
    return {row["work_refs"][0]["label"]: row["chunk_id"] for row in get(target, "/api/chunks")["chunks"]}


def session_files(target: FixtureApplyEnvironment) -> dict[str, tuple[int, bytes]]:
    root = Path(target.env["BZ_TRANSCRIPTS_ROOT"])
    return {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in root.glob("*/*.jsonl")}


def invariants(target: FixtureApplyEnvironment, runner_url: str) -> None:
    blizzard = str(MOCK.parent / "blizzard/.venv/bin/blizzard")
    for option, url in (("--hub-url", target.env["BZ_HUB_URL"]), ("--runner-url", runner_url)):
        held = subprocess.run(
            [blizzard, "dev", "check-invariants", option, url],
            cwd=target.layout.workspace,
            env=target.env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert (held.returncode, held.stdout.strip()) == (0, "invariants hold"), held.stdout + held.stderr


def transcript(runner_url: str, chunk_id: str) -> dict[str, Any]:
    [segment] = runner_read(runner_url, f"/api/chunks/{chunk_id}/transcripts")["segments"]
    return runner_read(runner_url, f"/api/chunks/{chunk_id}/transcripts/{segment['segment_id']}")


def test_self_chunks_survive_the_runners_ticks_and_a_second_apply_writes_nothing(
    target: FixtureApplyEnvironment,
) -> None:
    directory = world(target)
    host_url, runner_url = start_runner(target)
    tick(runner_url)
    applied = report(command(target, "apply", directory))
    assert applied["created"]["chunk"] == 9 and applied["unreconciled"] == []
    assert applied["created"]["event"] == 1
    before = (
        runner_store(target, "SELECT lease_id, reason FROM lease_closures"),
        runner_store(target, "SELECT chunk_id, environment_id FROM binding_releases"),
    )
    tick(runner_url)
    tick(runner_url)
    assert statuses(target) == EXPECTED
    assert before == (
        runner_store(target, "SELECT lease_id, reason FROM lease_closures"),
        runner_store(target, "SELECT chunk_id, environment_id FROM binding_releases"),
    )
    [runner] = get(target, "/api/runners")["runners"]
    assert runner["locally_paused"] is True, runner
    ids = chunk_ids(target)
    [lost] = fixture_events(target, "")
    assert (lost["chunk_id"], lost["runner_id"]) == (ids["toy-api#4"], runner_url.rsplit("/", 1)[1])
    claimed = {row[0] for row in runner_store(target, "SELECT chunk_id FROM leases")}
    assert ids["toy-api#1"] not in claimed and len(claimed) == 8
    assert ids["toy-api#20"] not in {chunk for chunk, _ in before[1]}
    dashboard = runner_read(runner_url, "/api/dashboard")
    assert sorted((ask["chunk_id"], ask["question"]) for ask in dashboard["asks"]["items"]) == sorted(
        [(ids["toy-api#2"], "Which way?"), (ids["toy-api#21"], "Rebase or merge?")]
    )
    assert [(item["chunk_id"], item["cause"]) for item in dashboard["escalations"]["items"]] == [
        (ids["toy-api#3"], "retries-exhausted")
    ]
    assert [item["chunk_id"] for item in dashboard["takeovers"]["items"]] == [ids["toy-api#3"]]

    asking = transcript(runner_url, ids["toy-api#2"])
    turns = asking["turns"]
    assert asking["final"] is False
    assert {turn["kind"] for turn in turns} == {"env", "asst", "tool"}, turns
    assert any(turn["kind"] == "tool" and turn["tool"]["output"] for turn in turns), turns
    assert (turns[-1]["kind"], turns[-1]["text"]) == ("asst", LAST_TURN), turns[-1]
    assert transcript(runner_url, ids["toy-api#3"])["final"] is True
    invariants(target, host_url)

    files = session_files(target)
    assert len(files) == 2
    writes = target.scratch / "observed-writes.log"
    writes.write_text("")
    again = report(observed_apply(target, directory, writes))
    assert not any(again["created"].values()) and again["unreconciled"] == [], again
    assert writes.read_text() == ""
    assert session_files(target) == files

    lost = Path(target.env["BZ_TRANSCRIPTS_ROOT"]) / "mock-claude-code" / sorted(files)[0]
    content = lost.read_bytes()
    lost.unlink()
    assert report(command(target, "apply", directory))["unreconciled"] == []
    assert lost.read_bytes() == content

    changed = ACTIVITY.replace("{turns: 6}, finalized: true", "{turns: 6}, finalized: false")
    (directory / "activity.yaml").write_text(changed)
    writes.write_text("")
    differing = report(observed_apply(target, directory, writes), 3)
    assert [(d["key"], d["field"]) for d in differing["unreconciled"]] == [("esc", "transcript.finalized")]
    assert writes.read_text() == ""


def recovery_activity(case: int) -> str:
    """Two ``self`` chunks of their own for one stopped apply, each with a transcript."""
    first = 8 + case * 2
    return f"""\
fixture: 1
kind: activity
name: recovery
defaults: {{graph: review-gated}}
chunks:
  - key: asked-{case}
    work: [w{first}]
    status: waiting_on_human
    node: build
    runner: self
    questions: [{{text: 'Which way?'}}]
    transcript: {{generate: {{turns: 2}}}}
  - key: held-{case}
    work: [w{first + 1}]
    status: needs_human
    node: build
    runner: self
    escalation: {{cause: retries-exhausted, at: -1h}}
    takeover: {{by: dana, at: -5m}}
    transcript: {{generate: {{turns: 2}}, finalized: true}}
"""


def _apply_with(target: FixtureApplyEnvironment, directory: Path, driver: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MOCK / ".venv/bin/python"), "-c", driver, "fixture", "apply", str(directory), "--env", "work"],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def test_the_pause_is_engaged_before_config_apply_and_a_stop_around_either_store_commit_is_finished_by_a_rerun(
    target: FixtureApplyEnvironment,
) -> None:
    directory = world(target)
    host_url, runner_url = start_runner(target)
    tick(runner_url)
    with target.failing_hub("/api/config/apply") as requests:
        failed = command(target, "apply", directory)
    assert failed.returncode == 4, failed.stderr
    assert any(path == "/api/config/apply" for _, path, _ in requests)
    assert runner_store(target, "SELECT paused FROM local_pause_facts") == [(1,)]
    assert runner_store(target, "SELECT count(*) FROM leases") == [(0,)]
    assert report(command(target, "apply", directory))["unreconciled"] == []
    boundaries = [
        (store, boundary) for store in ("hub", "runner") for boundary in ("after_pending", "after_store_commit")
    ]
    for case, (store, boundary) in enumerate(boundaries):
        (directory / "activity.yaml").write_text(recovery_activity(case))
        leases = runner_store(target, "SELECT count(*) FROM leases")[0][0]
        stopped = _apply_with(target, directory, persistence_failure_driver(boundary, store))
        assert stopped.returncode == 4, stopped.stderr
        finished = report(command(target, "apply", directory))
        assert finished["unreconciled"] == [], (store, boundary, finished)
        assert runner_store(target, "SELECT count(*) FROM leases") == [(leases + 2,)], (store, boundary)
        writes = target.scratch / "observed-writes.log"
        writes.write_text("")
        again = report(observed_apply(target, directory, writes))
        assert not any(again["created"].values()) and again["unreconciled"] == [], (store, boundary, again)
        assert writes.read_text() == "", (store, boundary)
    assert runner_store(target, "SELECT paused FROM local_pause_facts") == [(1,)]
    tick(runner_url)
    invariants(target, host_url)
