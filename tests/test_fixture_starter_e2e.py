"""``starter`` against an isolated env it can reset: real hub, mock forge and runner service."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, provisioned_target
from tests.support.fixture_runs import MOCK, command, invariants, report, tick
from tests.support.starter_census import REPOS, World, missing

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]

LIBRARY = MOCK / "fixtures/starter"
#: Longer than the hub's two-second pass over delivering chunks, several times over.
HUB_POLL_SECONDS = 10
FIRST_FOUR = ("shell", "graphs", "gardening", "backlog")
REMAINING = ("codebase-billing", "backlog-billing", "runners", "activity")


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK, "w", resettable=True) as environment:
        yield environment


def mock_data(target: FixtureApplyEnvironment, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MOCK / ".venv/bin/blizzard-mock-data"), *args, "--env", "work"],
        cwd=target.layout.workspace,
        env=target.env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def starter(target: FixtureApplyEnvironment) -> World:
    built = mock_data(target, "starter")
    assert built.returncode == 0, f"stdout: {built.stdout}\nstderr: {built.stderr}"
    return world(target)


def world(target: FixtureApplyEnvironment) -> World:
    return World(target.env, target.listening("runner"))


_MASKS = (
    (re.compile(r"toolu_\w+"), "<tool-use>"),
    (re.compile(r'"agent_id": "\w+"'), '"agent_id": "<agent>"'),
    (re.compile(r"\b[a-z]+_[0-9A-HJKMNP-TV-Z]{26}\b"), "<id>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{40}\b"), "<sha>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|\+00:00)?"), "<time>"),
)


def masked(entries: list[Any]) -> list[str]:
    """Each entry as a line of text, ids and times aside, in no order of the env's own."""
    lines: list[str] = []
    for entry in entries:
        line = json.dumps(entry, sort_keys=True, ensure_ascii=False)
        for pattern, name in _MASKS:
            line = pattern.sub(name, line)
        lines.append(line)
    return sorted(lines)


def generated_text(seen: World) -> dict[str, list[str]]:
    """Everything the world says, as the rerun must repeat it word for word."""
    return {
        "issues": masked(
            [
                [
                    repo,
                    i["number"],
                    i["title"],
                    i["body"],
                    i["state"],
                    [label["name"] for label in i["labels"]],
                    i["user"]["login"],
                    [[c["user"]["login"], c["body"]] for c in i["thread"]],
                ]
                for repo in REPOS
                for i in seen.issues[repo]
            ]
        ),
        "pulls": masked(
            [
                [repo, p["number"], p["title"], p["body"], p["state"], p["head"]["ref"]]
                for repo in REPOS
                for p in seen.pulls[repo]
            ]
        ),
        "proposals": masked(
            [[p["title"], p["class"], p["body"], p["closure"] and p["closure"]["closure"]] for p in seen.proposals]
        ),
        "chunks": masked(
            [
                [
                    [ref["label"] for ref in c["work_refs"]],
                    c["status"],
                    c["current_node_name"],
                    [[a["node_name"], a["name"], a["content"]] for a in c["artifacts"]],
                    [[u["kind"], u["model"], u["input_tokens"], u["output_tokens"], u["cost_usd"]] for u in c["usage"]],
                    [[q["question"], q["options"], q["answer"]] for q in c["questions"]],
                ]
                for c in seen.chunks
            ]
        ),
        "events": masked([[e["severity"], e["kind"], e["message"]] for e in seen.events]),
        "transcripts": masked([[t["final"], t["turns"]] for t in seen.transcripts]),
    }


def records(seen: World) -> dict[str, list[str]]:
    """The records a rerun must neither double nor leave over."""
    names = {r["runner_id"]: r["runner_name"] for r in seen.runners}
    # The env's own runner reports its brakes and rosters on its own clock.
    reported = ("hub_paused", "locally_paused", "locally_paused_reason", "declared_subscriptions")
    return {
        "runners": masked(
            [
                [r["runner_name"], r["retired"]]
                + ([] if r["runner_id"] == seen.runner_id else [r["connection"], *(r[field] for field in reported)])
                for r in seen.runners
            ]
        ),
        "hosts": masked(
            [[h["host_name"], h["retired"], sorted(names[i] for i in h["runner_ids"])] for h in seen.hosts]
        ),
        "members": masked([[m["username"], m["display_name"], m["email"], m["role"]] for m in seen.members]),
        "invitations": masked([[i["email"], i["role"], i["state"]] for i in seen.invitations]),
        "projects": masked([[p["slug"], p["name"]] for p in seen.projects]),
        "cadences": masked(
            [
                [
                    c["project_slug"],
                    c["slug"],
                    c["schedule"],
                    c["retired"],
                    [[chore["key"], chore["routine"], chore["scopes"], chore["mode"]] for chore in c["chores"]],
                ]
                for c in seen.cadences
            ]
        ),
    }


def test_every_starter_chunk_the_fixture_mints_is_dated_before_the_apply_and_apart_from_the_rest(
    target: FixtureApplyEnvironment,
) -> None:
    began = datetime.now(UTC)
    starter(target)
    hub = target.env["BZ_HUB_URL"]
    held = cast(
        "dict[str, Any]", httpx.get(f"{hub}/api/chunks", params={"limit": 200}, trust_env=False, timeout=30).json()
    )
    own = {
        str(c["chunk_id"])
        for c in cast("list[dict[str, Any]]", held["chunks"])
        if all(ref["source"] != "hub" for ref in c["work_refs"])
    }
    feed = cast(
        "dict[str, Any]", httpx.get(f"{hub}/api/activity", params={"limit": 200}, trust_env=False, timeout=30).json()
    )
    rows = next(cast("list[dict[str, Any]]", v) for v in feed.values() if isinstance(v, list))
    entries = [e for e in rows if e["type"] == "chunk-changed" and e["chunk_id"] in own]
    minted = [str(e["at"]) for e in entries if e["cause"] == "minted"]
    assert minted and len(minted) == len(set(minted))  # the feed holds only the recent days
    late = [(e["chunk_id"], e["cause"]) for e in entries if datetime.fromisoformat(str(e["at"])) >= began]
    assert late == []


def test_the_starter_world_holds_every_state_and_a_rerun_over_a_changed_env_repeats_it(
    target: FixtureApplyEnvironment,
) -> None:
    first = starter(target)
    assert missing(first) == []
    said = {**generated_text(first), **records(first)}
    assert all(said.values()), said

    tick(first.runner_url)
    tick(first.runner_url)
    time.sleep(HUB_POLL_SECONDS)
    assert missing(world(target)) == []
    invariants(target, target.listening("runner"))

    auth = {"Authorization": "token mock-forge-token"}
    filed = httpx.post(
        target.env["BZ_FORGE_URL"] + "/repos/blizzard/toy-api/issues",
        headers=auth,
        json={"title": "Filed by hand", "body": "Not part of the starter world."},
        trust_env=False,
    )
    filed.raise_for_status()
    ingested = httpx.post(
        target.env["BZ_HUB_URL"] + "/api/chunks",
        json={"tokens": [f"toy-api#{filed.json()['number']}"]},
        trust_env=False,
        timeout=30,
    )
    assert ingested.status_code in {200, 201}, ingested.text
    assert len(world(target).chunks) == len(first.chunks) + 1

    again = starter(target)

    assert missing(again) == []
    assert {**generated_text(again), **records(again)} == said


def _query(database: Path, sql: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def holdings(target: FixtureApplyEnvironment) -> dict[str, object]:
    """What a reset or an apply would change, none of it written by a daemon on its own."""
    hub = Path(target.env["BZ_HUB_RUNTIME"])
    seen = world(target)
    return {
        "chunks": _query(hub / "data/hub.db", "SELECT chunk_id FROM chunks ORDER BY 1"),
        "ledger": _query(hub / "fixtures/ledger.db", "SELECT * FROM fixture_keys ORDER BY 1, 2, 3, 4"),
        "leases": _query(
            Path(target.env["BZ_RUNNER_RUNTIME"]) / "data/host.db", "SELECT lease_id FROM leases ORDER BY 1"
        ),
        "issues": [[repo, i["number"], i["title"], i["state"]] for repo in REPOS for i in seen.issues[repo]],
        "origins": [
            subprocess.run(
                ["git", "-C", str(origin), "for-each-ref"], capture_output=True, text=True, check=True
            ).stdout
            for origin in sorted(Path(target.env["BZ_FORGE_REPOS_DIR"]).rglob("*.git"))
        ],
    }


def test_starter_changes_nothing_while_a_service_is_down_and_names_it(target: FixtureApplyEnvironment) -> None:
    starter(target)
    before = holdings(target)
    assert all(before.values()), before
    for service in ("hub", "forge", "runner"):
        target.winter("service", "down", f"work/{service}")
        refused = mock_data(target, "starter")
        target.winter("service", "up", f"work/{service}", "--wait", "--timeout", "90")
        assert refused.returncode == 2, (service, refused.stdout, refused.stderr)
        assert f"refused: {service}:" in refused.stderr, refused.stderr
        assert holdings(target) == before, service


def test_the_librarys_files_apply_one_by_one(target: FixtureApplyEnvironment) -> None:
    reset = mock_data(target, "reset")
    assert reset.returncode == 0, reset.stderr
    for name in FIRST_FOUR:
        assert report(command(target, "apply", LIBRARY / f"{name}.yaml"))["unreconciled"] == [], name
    seen = world(target)
    export = seen.hub("/api/config/export?version=3")
    assert "billing" in {project["slug"] for project in export["projects"]}
    assert {graph["name"] for graph in seen.hub("/api/graphs")} >= {"review-gated", "overflow"}
    assert export["routines"] and export["cadences"] and seen.proposals
    assert seen.forge("/repos/blizzard/toy-api/issues?state=all&per_page=100")

    for name in REMAINING:
        assert report(command(target, "apply", LIBRARY / f"{name}.yaml"))["unreconciled"] == [], name
