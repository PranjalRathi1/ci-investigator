"""Small async data-access functions. Raw SQL, parameters always passed separately."""

import uuid
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.db.pool import get_pool

MODES = ("read_only", "actionable")
STATUSES = ("queued", "running", "awaiting_approval", "waiting_ci",
            "completed", "failed", "stopped", "interrupted")


async def create_investigation(run_url: str, owner: str, repo: str, run_id: int, mode: str) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"Unknown mode: {mode!r}")
    async with get_pool().connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        await cur.execute(
            """
            INSERT INTO investigations (id, run_url, owner, repo, run_id, mode, status)
            VALUES (%s, %s, %s, %s, %s, %s, 'queued')
            RETURNING *
            """,
            (uuid.uuid4(), run_url, owner, repo, run_id, mode),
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
