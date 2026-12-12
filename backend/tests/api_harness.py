"""POST /investigations through the real FastAPI app, with the store, a Harness and a FakeLLM."""

import asyncio

import httpx

from app.config import Settings
from tests.agent_harness import RUN_URL, Harness


def configure(main, monkeypatch, harness: Harness, **settings) -> None:
    monkeypatch.setattr(main, "_tasks", {})
    monkeypatch.setattr(main, "_admission_lock", asyncio.Lock())
    monkeypatch.setattr(main, "_action_lock", asyncio.Lock())
    state = main.app.state._state  # Starlette's State keeps its attributes in this dict
    monkeypatch.setitem(state, "settings", Settings(**{"demo_repo": "someone/else", **settings}))
    monkeypatch.setitem(state, "deps_provider", harness.provider)
    monkeypatch.setitem(state, "cache_key_github", lambda: harness.fake)
    monkeypatch.setitem(state, "checkpointer", harness.checkpointer)


async def post(main, run_url: str = RUN_URL, headers: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/investigations", json={"run_url": run_url}, headers=headers or {})


async def finish(main) -> None:
    """Wait for every investigation task started by the app."""
    while main._tasks:
        await asyncio.gather(*list(main._tasks.values()), return_exceptions=True)
