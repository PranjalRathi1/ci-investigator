"""The lease SQL in app/db/repo.py against a real Postgres. Skipped unless TEST_DATABASE_URL is set (a throwaway
database: the schema is applied to it and test rows are written and deleted). Never reads backend/.env.

    docker run -d --name ci-lease-pg -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:17
    TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres pytest tests/test_lease_postgres.py
"""

import asyncio
import os
import uuid

import pytest

from app.db import pool, repo

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")


def run(coro):
    # async psycopg needs a selector event loop on Windows
    return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)


async def _with_db(body):
    await pool.open_pool(URL)
    created: list[uuid.UUID] = []
    try:
        await pool.apply_schema()

        async def new(status: str, owner_id: str | None, age_seconds: int | None = 0) -> uuid.UUID:
            inv = await repo.create_investigation("u", "o", "r", 1, "actionable", owner_id=owner_id)
            created.append(inv["id"])
            async with pool.get_pool().connection() as conn:
                await conn.execute(
                    "UPDATE investigations SET status = %s, heartbeat_at = CASE WHEN %s::int IS NULL THEN NULL "
                    "ELSE now() - make_interval(secs => %s::int) END WHERE id = %s",
                    (status, age_seconds, age_seconds, inv["id"]))
            return inv["id"]
        await body(new)
    finally:
        if created:
            async with pool.get_pool().connection() as conn:
                await conn.execute("DELETE FROM investigations WHERE id = ANY(%s)", (created,))
        await pool.close_pool()


def test_claim_respects_a_live_lease_and_takes_a_stale_one():
    async def body(new):
        live = await new("waiting_ci", "process-a", 5)
        assert await repo.claim_lease(live, "process-b", ["waiting_ci"]) is None
        assert (await repo.get_investigation(live))["lease_stale"] is False

        stale = await new("waiting_ci", "process-a", 61)
        assert (await repo.get_investigation(stale))["lease_stale"] is True
        claimed = await repo.claim_lease(stale, "process-b", ["waiting_ci"])
        assert claimed["owner_id"] == "process-b" and claimed["lease_stale"] is False

        released = await new("interrupted", None, None)
        assert await repo.claim_lease(released, "process-b", ["running"]) is None  # wrong status
        row = await repo.claim_lease(released, "process-b", ["interrupted"], new_status="running")
        assert row["status"] == "running" and row["owner_id"] == "process-b"
    run(_with_db(body))


def test_concurrent_claims_on_one_stale_row_have_one_winner():
    async def body(new):
        inv = await new("waiting_ci", "dead-process", 120)
        results = await asyncio.gather(*(repo.claim_lease(inv, f"process-{i}", ["waiting_ci"]) for i in range(4)))
        winners = [r["owner_id"] for r in results if r is not None]
        assert len(winners) == 1
        assert (await repo.get_investigation(inv))["owner_id"] == winners[0]
    run(_with_db(body))


def test_heartbeat_release_and_mark_interrupted():
    async def body(new):
        inv = await new("running", "process-a", 30)
        assert await repo.heartbeat(inv, "process-b") is False
        assert await repo.heartbeat(inv, "process-a") is True
        assert await repo.mark_interrupted(inv, "gone") is False  # live: not interrupted by anyone else
        assert await repo.mark_interrupted(inv, "gone", owner_id="process-b") is False
        assert await repo.mark_interrupted(inv, "gone", owner_id="process-a") is True  # its owner shutting down
        row = await repo.get_investigation(inv)
        assert (row["status"], row["owner_id"], row["heartbeat_at"], row["lease_stale"]) == \
            ("interrupted", None, None, True)
        assert [e["type"] for e in await repo.list_events(inv)] == ["interrupted"]
        assert await repo.mark_interrupted(inv, "gone") is False  # once

        dead = await new("running", "process-a", 61)
        assert await repo.mark_interrupted(dead, "gone") is True

        other = await new("running", "process-a", 0)
        await repo.release_lease(other, "process-b")  # not its lease: no-op
        assert (await repo.get_investigation(other))["owner_id"] == "process-a"
        await repo.release_lease(other, "process-a")
        assert (await repo.get_investigation(other))["lease_stale"] is True
    run(_with_db(body))
