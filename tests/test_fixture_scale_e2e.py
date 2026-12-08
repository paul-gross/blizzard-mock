"""The scale script against an isolated, provisioned hub and mock forge: copies, a stopped run, and one large world."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.support.fixture_apply_environment import FixtureApplyEnvironment, provisioned_target
from tests.support.fixture_runs import MOCK
from tests.test_fixture_activity_e2e import invariants
from tests.test_fixture_apply_e2e import get

pytestmark = [pytest.mark.e2e, pytest.mark.needs_blizzard]

COPIES = 10


@pytest.fixture
def target() -> Iterator[FixtureApplyEnvironment]:
    with provisioned_target(MOCK) as environment:
        yield environment


def script(*args: str) -> list[str]:
    return [str(MOCK / ".venv/bin/python"), str(MOCK / "fixtures/scale/build.py"), *args, "--env", "work"]


def build(target: FixtureApplyEnvironment, *args: str) -> list[str]:
    result = subprocess.run(
        script(*args), cwd=target.layout.workspace, env=target.env, capture_output=True, text=True, timeout=600
    )
    assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    return result.stdout.splitlines()


def stop_after(target: FixtureApplyEnvironment, line: str, *args: str) -> None:
    """Run the script and kill it, with the apply it has in flight, once it reports ``line``."""
    process = subprocess.Popen(
        script(*args),
        cwd=target.layout.workspace,
        env=target.env,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        assert any(found.startswith(line) for found in process.stdout), f"the script never reported {line!r}"
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=30)


def tenant_of(target: FixtureApplyEnvironment) -> str:
    return next(row["tenant_id"] for row in get(target, "/api/admin/tenants") if row["name"] == "scale")


def query(target: FixtureApplyEnvironment, statement: str) -> list[tuple[Any, ...]]:
    database = Path(target.env["BZ_HUB_RUNTIME"]) / "data/hub.db"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return db.execute(statement, (tenant_of(target),)).fetchall()


def held(target: FixtureApplyEnvironment) -> dict[str, tuple[int, int]]:
    """Each project's chunks and the distinct work refs they hold, by project slug."""
    rows = query(
        target,
        "SELECT p.slug, count(DISTINCT c.chunk_id), count(DISTINCT w.source || '#' || w.ref) FROM chunks c "
        "JOIN projects p ON p.project_id = c.project_id JOIN chunk_work_refs w ON w.chunk_id = c.chunk_id "
        "WHERE c.tenant_id = ? GROUP BY p.slug",
    )
    return {slug: (chunks, refs) for slug, chunks, refs in rows}


def issue_numbers(target: FixtureApplyEnvironment, repo: str) -> set[int]:
    """Every issue the forge holds in ``repo``; its listing is not paged."""
    url = f"{target.env['BZ_FORGE_URL']}/repos/blizzard/{repo}/issues"
    response = httpx.get(url, params={"state": "all"}, trust_env=False, timeout=60)
    response.raise_for_status()
    return {issue["number"] for issue in response.json()}


def writes_nothing(lines: list[str]) -> bool:
    applies = lines[:-1]
    return bool(applies) and all(line.endswith("created {}") for line in applies)


def test_ten_copies_stopped_partway_finish_distinct_on_rerun_and_then_write_nothing(
    target: FixtureApplyEnvironment,
) -> None:
    count = ("copies", "--count", str(COPIES))
    stop_after(target, f"copy 3/{COPIES}:", *count)
    assert 300 <= sum(chunks for chunks, _ in held(target).values()) < 100 * COPIES

    finished = build(target, *count)

    assert [line.split(":")[0] for line in finished[1:-1]] == [f"copy {n}/{COPIES}" for n in range(1, COPIES + 1)]
    assert held(target) == {f"s{n}-scale": (100, 100) for n in range(1, COPIES + 1)}
    for n in (1, COPIES):
        assert len(issue_numbers(target, f"s{n}-scale")) == 100
    assert writes_nothing(build(target, *count))
    assert held(target) == {f"s{n}-scale": (100, 100) for n in range(1, COPIES + 1)}
    checked = invariants(target)
    assert (checked.returncode, checked.stdout.strip()) == (0, "invariants hold"), checked.stdout + checked.stderr


def test_one_generated_world_holds_a_thousand_chunks_each_on_its_own_issue_and_a_rerun_writes_nothing(
    target: FixtureApplyEnvironment,
) -> None:
    size = ("single", "--chunks", "1000")
    build(target, *size)

    assert held(target) == {"one-scale": (1000, 1000)}
    refs = query(
        target,
        "SELECT w.ref FROM chunk_work_refs w JOIN chunks c ON c.chunk_id = w.chunk_id WHERE c.tenant_id = ?",
    )
    assert {int(ref) for (ref,) in refs} == issue_numbers(target, "one-scale")
    assert writes_nothing(build(target, *size))
    assert held(target) == {"one-scale": (1000, 1000)}
