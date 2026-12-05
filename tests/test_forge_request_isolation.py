"""Ordinary HTTP traffic is isolated from a failing seed publication."""

import asyncio
import threading
from pathlib import Path

import httpx2 as httpx
import pytest
from starlette.types import Receive, Scope, Send

from blizzard_mock.forge.app import create_app
from blizzard_mock.forge.config import ForgeConfig
from blizzard_mock.forge.domain.git import HistoryCommit
from blizzard_mock.forge.internal.state_store import InMemoryForgeState
from tests.forge_world import REPO, build_repos


@pytest.mark.asyncio
async def test_requests_cannot_see_or_lose_writes_during_failed_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(ForgeConfig(build_repos(tmp_path / "repos")))
    published = threading.Event()
    release = threading.Event()
    original_publish = InMemoryForgeState.publish

    def hold_then_fail(state: InMemoryForgeState, staged: InMemoryForgeState) -> None:
        original_publish(state, staged)
        if published.is_set():
            return
        published.set()
        assert release.wait(10), "test did not release publication"
        raise OSError("injected publication failure")

    monkeypatch.setattr(InMemoryForgeState, "publish", hold_then_fail)

    @app.post("/_seed/test-seed")
    def seed() -> dict[str, bool]:
        try:
            with app.state.transactions.transaction([("octocat", "hello")]) as tx:
                repo = tx.git.get_repo("octocat", "hello")
                tx.git.write_history(
                    repo,
                    "seed-partial",
                    "main",
                    [HistoryCommit("seed", "alice", "2026-01-01T12:00:00+00:00", {"seed": "partial"})],
                )
                app.state.service.for_transaction(tx).create_issue(
                    "octocat", "hello", title="seed partial", body="", user="alice", labels=[]
                )
        except OSError:
            return {"failed": True}
        return {"failed": False}

    arrivals = asyncio.Event()
    arrived: set[str] = set()

    async def observed_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] in {
            f"/repos/{REPO}/git/ref/heads/seed-partial",
            f"/repos/{REPO}/issues",
        }:
            arrived.add(f"{scope['method']} {scope['path']}")
            if len(arrived) == 3:
                arrivals.set()
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observed_app), base_url="http://forge") as client:
        seed_request = asyncio.create_task(client.post("/_seed/test-seed"))
        try:
            assert await asyncio.to_thread(published.wait, 10), "publication was not reached"
            read_ref = asyncio.create_task(client.get(f"/repos/{REPO}/git/ref/heads/seed-partial"))
            read_issues = asyncio.create_task(client.get(f"/repos/{REPO}/issues"))
            write_issue = asyncio.create_task(client.post(f"/repos/{REPO}/issues", json={"title": "ordinary"}))
            await asyncio.wait_for(arrivals.wait(), 10)
            assert not any(task.done() for task in (read_ref, read_issues, write_issue))
        finally:
            release.set()

        assert (await seed_request).json() == {"failed": True}
        ref_response, issues_response, write_response = await asyncio.gather(read_ref, read_issues, write_issue)
        assert ref_response.status_code == 422
        assert issues_response.status_code == 200
        assert all(issue["title"] != "seed partial" for issue in issues_response.json())
        assert write_response.status_code == 201
        issues = (await client.get(f"/repos/{REPO}/issues")).json()
        assert [issue["title"] for issue in issues] == ["ordinary"]
