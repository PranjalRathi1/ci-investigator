"""Small async data-access functions. Raw SQL, parameters always passed separately."""

import uuid
from datetime import datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.db.pool import get_pool

MODES = ("read_only", "actionable")
STATUSES = ("queued", "running", "awaiting_approval", "waiting_ci",
            "completed", "failed", "stopped", "interrupted")


async def create_investigation(run_url: str, owner: str, repo: str, run_id: int, mode: str, *,
                               cache_key: str | None = None, client_ip_hash: str | None = None,
                               cached_from: uuid.UUID | None = None) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"Unknown mode: {mode!r}")
    async with get_pool().connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(
            """
            INSERT INTO investigations (id, run_url, owner, repo, run_id, mode, status,
                                        cache_key, client_ip_hash, cached_from)
            VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s, %s)
            RETURNING *
            """,
            (uuid.uuid4(), run_url, owner, repo, run_id, mode, cache_key, client_ip_hash, cached_from),
        )
        return await cur.fetchone()


async def set_status(investigation_id: uuid.UUID, status: str, error: str | None = None) -> None:
    if status not in STATUSES:
        raise ValueError(f"Unknown status: {status!r}")
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE investigations SET status = %s, error = %s, updated_at = now() WHERE id = %s",
            (status, error, investigation_id),
        )


async def append_event(investigation_id: uuid.UUID, type_: str, payload: dict[str, Any] | None = None) -> int:
    """Append one event and return its seq (1, 2, 3, ... per investigation).

    The investigation row is locked FOR UPDATE first, so two concurrent appends
    for the same investigation take turns and never compute the same seq.
    """
    async with get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT 1 FROM investigations WHERE id = %s FOR UPDATE", (investigation_id,)
            )
            if await cur.fetchone() is None:
                raise LookupError(f"Investigation {investigation_id} not found")
            cur = await conn.execute(
                """
                INSERT INTO events (investigation_id, seq, type, payload)
                SELECT %s, COALESCE(MAX(seq), 0) + 1, %s, %s
                FROM events WHERE investigation_id = %s
                RETURNING seq
                """,
                (investigation_id, type_, Jsonb(payload or {}), investigation_id),
            )
            row = await cur.fetchone()
            await conn.execute("UPDATE investigations SET updated_at = now() WHERE id = %s", (investigation_id,))
            return row[0]


async def list_events_after(investigation_id: uuid.UUID, after_seq: int) -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(
            """
            SELECT seq, type, payload, created_at FROM events
            WHERE investigation_id = %s AND seq > %s
            ORDER BY seq
            """,
            (investigation_id, after_seq),
        )
        return await cur.fetchall()


async def get_investigation(investigation_id: uuid.UUID) -> dict[str, Any] | None:
    async with get_pool().connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute("SELECT * FROM investigations WHERE id = %s", (investigation_id,))
        return await cur.fetchone()


async def list_events(investigation_id: uuid.UUID) -> list[dict[str, Any]]:
    return await list_events_after(investigation_id, 0)


async def replay_events(source_id: uuid.UUID, target_id: uuid.UUID, events: list[tuple[str, dict]]) -> None:
    """Append ``events`` [(type, payload)] to ``target_id`` in one transaction (seq 1, 2, ...)."""
    async with get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT 1 FROM investigations WHERE id = %s FOR UPDATE", (target_id,))
            cur = conn.cursor()
            await cur.executemany(
                "INSERT INTO events (investigation_id, seq, type, payload) VALUES (%s, %s, %s, %s)",
                [(target_id, seq, type_, Jsonb(payload)) for seq, (type_, payload) in enumerate(events, 1)],
            )


# ---------------------------------------------------------------- budget and limits

async def record_llm_usage(investigation_id: uuid.UUID, node: str, model: str, input_tokens: int,
                           cached_input_tokens: int, output_tokens: int) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            """
            INSERT INTO llm_usage (investigation_id, node, model, input_tokens, cached_input_tokens, output_tokens)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (investigation_id, node, model, input_tokens, cached_input_tokens, output_tokens),
        )


async def tokens_used_today() -> int:
    """Input + output tokens of every LLM call since 00:00 UTC today."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            """
            SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM llm_usage
            WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
            """
        )
        return int((await cur.fetchone())[0])


async def count_investigations_since(client_ip_hash: str, since: datetime) -> int:
    """New (not replayed-from-cache) investigations started by one client since ``since``."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            """
            SELECT count(*) FROM investigations
            WHERE client_ip_hash = %s AND created_at >= %s AND cached_from IS NULL
            """,
            (client_ip_hash, since),
        )
        return int((await cur.fetchone())[0])


# ---------------------------------------------------------------- level-1 cache (investigation results)

async def find_inflight(cache_key: str) -> uuid.UUID | None:
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            """
            SELECT id FROM investigations
            WHERE cache_key = %s AND status IN ('queued', 'running') AND cached_from IS NULL
            ORDER BY created_at DESC LIMIT 1
            """,
            (cache_key,),
        )
        row = await cur.fetchone()
        return row[0] if row else None


async def get_investigation_cache(cache_key: str, max_age_seconds: int) -> dict[str, Any] | None:
    """The cached investigation for this key, if it is younger than max_age and still completed."""
    async with get_pool().connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(
            """
            SELECT c.investigation_id, c.created_at FROM investigation_cache c
            JOIN investigations i ON i.id = c.investigation_id
            WHERE c.cache_key = %s AND i.status = 'completed'
              AND c.created_at > now() - make_interval(secs => %s)
            """,
            (cache_key, max_age_seconds),
        )
        return await cur.fetchone()


async def put_investigation_cache(cache_key: str, investigation_id: uuid.UUID) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            """
            INSERT INTO investigation_cache (cache_key, investigation_id) VALUES (%s, %s)
            ON CONFLICT (cache_key) DO UPDATE SET investigation_id = EXCLUDED.investigation_id, created_at = now()
            """,
            (cache_key, investigation_id),
        )


# ---------------------------------------------------------------- level-2 cache (tool results)

async def tool_cache_get(cache_key: str) -> str | None:
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT result FROM tool_cache WHERE cache_key = %s AND (expires_at IS NULL OR expires_at > now())",
            (cache_key,),
        )
        row = await cur.fetchone()
        return row[0] if row else None


async def tool_cache_put(cache_key: str, tool: str, result: str, ttl_seconds: int | None) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            """
            INSERT INTO tool_cache (cache_key, tool, result, expires_at)
            VALUES (%s, %s, %s, CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(secs => %s::int) END)
            ON CONFLICT (cache_key) DO UPDATE
              SET result = EXCLUDED.result, created_at = now(), expires_at = EXCLUDED.expires_at
            """,
            (cache_key, tool, result, ttl_seconds, ttl_seconds),
        )
