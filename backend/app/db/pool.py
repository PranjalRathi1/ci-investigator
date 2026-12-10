"""One async Postgres connection pool for the process (psycopg 3 + psycopg_pool).

DATABASE_URL is a Neon *direct* (non-pooled) URL with sslmode=require, so the
pool stays small. Connections are autocommit; multi-statement writes use
``async with conn.transaction()``. Neon closes idle connections, so every
connection is checked when it is taken from the pool.
"""

from pathlib import Path

from psycopg_pool import AsyncConnectionPool

SCHEMA_FILE = Path(__file__).with_name("schema.sql")
POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 5
OPEN_TIMEOUT_SECONDS = 30.0
_SCHEMA_LOCK_ID = 7_406_211  # advisory lock: two processes starting together apply the schema one at a time

_pool: AsyncConnectionPool | None = None


async def open_pool(database_url: str) -> AsyncConnectionPool:
    global _pool
    if _pool is not None:
        return _pool
    pool = AsyncConnectionPool(
        database_url,
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        kwargs={"autocommit": True},
        check=AsyncConnectionPool.check_connection,
        open=False,
        name="ci-investigator",
    )
    await pool.open(wait=True, timeout=OPEN_TIMEOUT_SECONDS)
    _pool = pool
    return pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        pool, _pool = _pool, None
        await pool.close()


def get_pool() -> AsyncConnectionPool:
    if _pool is None:
        raise RuntimeError("Database pool is not open.")
    return _pool


async def apply_schema() -> None:
    sql = SCHEMA_FILE.read_text(encoding="utf-8")
    async with get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_ID,))
            await conn.execute(sql)
