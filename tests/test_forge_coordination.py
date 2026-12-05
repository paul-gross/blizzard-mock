"""Seed isolation and request concurrency at the forge HTTP boundary."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from blizzard_mock.forge.api.middleware import ForgeCoordinationMiddleware
from blizzard_mock.forge.app import create_app
from blizzard_mock.forge.config import ForgeConfig
from blizzard_mock.forge.internal.lever_store import InMemoryLeverStore
from tests.forge_world import REPO, build_repos


@pytest.mark.asyncio
async def test_latency_does_not_hold_up_other_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(ForgeConfig(repos_dir=build_repos(tmp_path / "repos"), host="127.0.0.1", port=4421))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delay(_seconds: float) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr("blizzard_mock.forge.api.middleware.asyncio.sleep", delay)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://forge") as client:
        assert (await client.post("/_levers/latency", json={"repo": REPO, "seconds": 10})).status_code == 200
        delayed = asyncio.create_task(client.get(f"/repos/{REPO}"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert (await asyncio.wait_for(client.get("/healthz"), 2)).status_code == 200
            assert (
                await asyncio.wait_for(client.delete("/_levers/latency", params={"repo": REPO}), 2)
            ).status_code == 200
            assert (await asyncio.wait_for(client.get(f"/repos/{REPO}"), 2)).status_code == 200
        finally:
            release.set()
            await delayed


@pytest.mark.asyncio
async def test_seed_excludes_handlers_but_not_response_streaming() -> None:
    app = FastAPI()
    app.add_middleware(ForgeCoordinationMiddleware, levers=InMemoryLeverStore())
    seed_entered = asyncio.Event()
    seed_release = asyncio.Event()
    stream_entered = asyncio.Event()
    stream_release = asyncio.Event()
    observed: list[str] = []

    @app.post("/_seed/batch")
    async def seed() -> dict[str, bool]:
        observed.append("partial")
        seed_entered.set()
        await seed_release.wait()
        observed.clear()  # rollback
        return {"ok": False}

    @app.get("/ordinary")
    async def ordinary() -> list[str]:
        return observed.copy()

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            stream_entered.set()
            await stream_release.wait()
            yield b"done"

        return StreamingResponse(body())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://forge") as client:
        streaming = asyncio.create_task(client.get("/stream"))
        await asyncio.wait_for(stream_entered.wait(), 2)
        seeding = asyncio.create_task(client.post("/_seed/batch"))
        try:
            await asyncio.wait_for(seed_entered.wait(), 2)
            assert (await asyncio.wait_for(client.get("/healthz"), 2)).status_code == 200
            reading = asyncio.create_task(client.get("/ordinary"))
            await asyncio.sleep(0.01)
            assert not reading.done()
            seed_release.set()
            assert (await asyncio.wait_for(reading, 2)).json() == []
            await seeding
        finally:
            seed_release.set()
            stream_release.set()
            await streaming
