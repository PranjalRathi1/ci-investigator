"""FastAPI app: create investigations, run the agent graph in the background, stream events over SSE.
Also serves the read-only MCP tools at /mcp (bearer token required; see app/mcp_server/server.py),
which the agent itself calls over HTTP.

POST /investigations: rate limits per client → daily token budget → level-1 cache (instant replay)
→ in-flight dedupe → concurrency limit → start the graph (app/agent/runner.py).

Local (from backend/): python run_dev.py   (uses a SelectorEventLoop on Windows, which async psycopg needs)
Production (Render):   uvicorn app.main:app --host 0.0.0.0 --port $PORT
"""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from app.agent import budget
from app.agent.cache import CACHE_MAX_AGE_SECONDS, compute_cache_key, replay
from app.agent.llm import openai_model_name
from app.agent.runner import open_checkpointer, production_deps, run_investigation
from app.agent.tracing import init_tracing, shutdown_tracing
from app.agent.version import AGENT_VERSION
from app.config import frontend_origins, get_settings, mcp_internal_token
from app.db import repo
from app.db.pool import apply_schema, close_pool, open_pool
from app.github.client import parse_run_url
from app.mcp_server.server import create_mcp_server, mount_mcp, read_only_github
from app.mcp_server.tool_cache import DbToolCache
from app.pipeline.ingest import STOPPED_MESSAGE, clear_stop_request, request_stop

REQUIRED_SETTINGS = ("GITHUB_READ_TOKEN", "GITHUB_WRITE_TOKEN", "DEMO_REPO", "DATABASE_URL")
# 'interrupted' closes the stream too: nothing more will happen until a resume, which
# the frontend offers. Without it the stream would poll forever.
STREAM_CLOSE_STATUSES = {"completed", "failed", "stopped", "interrupted"}
# Cancel answers 409 for these: there is nothing left to stop.
FINISHED_STATUSES = {"completed", "failed", "interrupted"}
CANCEL_WAIT_SECONDS = 10.0
PRIVATE_COLUMNS = {"client_ip_hash", "cache_key"}  # never sent to the browser
POLL_SECONDS = 1.0
PING_SECONDS = 15

# Running investigation tasks, keyed by investigation id. Holding the reference stops the
# event loop from garbage-collecting a task while it runs. Also the concurrency count.
_tasks: dict[uuid.UUID, asyncio.Task] = {}
# Serializes "is it cached / already running / is there room" with the insert that follows.
_admission_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings(*REQUIRED_SETTINGS)
    app.state.settings = settings
    budget.BudgetLimits.from_settings(settings)  # fail at startup on a malformed limit
    budget.Prices.from_settings(settings)
    init_tracing(settings)
    await open_pool(settings.database_url.get_secret_value())
    checkpoint_pool = None
    try:
        await apply_schema()
        app.state.checkpointer, checkpoint_pool = await open_checkpointer(settings.database_url.get_secret_value())
        async with mcp_server.session_manager.run():
            yield
    finally:
        tasks = list(_tasks.values())
        for task in tasks:
            task.cancel()  # run_guarded marks the investigation 'interrupted'
        await asyncio.gather(*tasks, return_exceptions=True)
        if checkpoint_pool is not None:
            await checkpoint_pool.close()
        await close_pool()
        shutdown_tracing()


app = FastAPI(title="CI Failure Investigator", lifespan=lifespan)
_startup_settings = get_settings()

app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins(_startup_settings),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Last-Event-ID"],
)


# Read-only investigation tools for the agent. Fails at import on Render if
# MCP_INTERNAL_TOKEN is missing, so the tools are never served behind the dev token.
mcp_server = create_mcp_server(tool_cache=DbToolCache())
mount_mcp(app, mcp_server, mcp_internal_token(_startup_settings))

# Swappable for tests and local fake-environment checks.
app.state.deps_provider = production_deps  # what the agent runs with (models, MCP tools, caches)
app.state.cache_key_github = read_only_github  # the two GitHub calls behind the level-1 cache key
app.state.checkpointer = None  # set at startup (AsyncPostgresSaver)


class CreateInvestigation(BaseModel):
    run_url: str


@app.get("/health")
async def health() -> dict:
    return {"ok": True}


@app.post("/investigations", status_code=201)
async def create_investigation(body: CreateInvestigation, request: Request, response: Response) -> dict:
    try:
        owner, repo_name, run_id, job_id = parse_run_url(body.run_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    settings = request.app.state.settings
    limits = budget.BudgetLimits.from_settings(settings)

    # 1. per-client rate limits (cached replays don't count: they cost nothing)
    client = budget.ip_hash(budget.client_ip(request))
    now = datetime.now(UTC)
    if await repo.count_investigations_since(client, now - timedelta(hours=1)) >= limits.rate_limit_per_hour:
        raise HTTPException(429, budget.RATE_LIMIT_HOUR_MESSAGE.format(n=limits.rate_limit_per_hour))
    if await repo.count_investigations_since(client, now - timedelta(days=1)) >= limits.rate_limit_per_day:
        raise HTTPException(429, budget.RATE_LIMIT_DAY_MESSAGE.format(n=limits.rate_limit_per_day))
    # 2. today's global token budget
    if await repo.tokens_used_today() >= limits.daily_token_limit:
        raise HTTPException(429, budget.DAILY_BUDGET_MESSAGE)

    # 3. level-1 cache key: two cheap GitHub calls, no LLM
    mode = "actionable" if f"{owner}/{repo_name}" == settings.demo_repo else "read_only"
    run_url = body.run_url.strip()
    key = await compute_cache_key(request.app.state.cache_key_github, owner, repo_name, run_id, job_id,
                                  openai_model_name(), AGENT_VERSION)
    cache_key = key[0] if key else None

    async with _admission_lock:
        if cache_key:
            cached = await repo.get_investigation_cache(cache_key, CACHE_MAX_AGE_SECONDS)
            if cached:  # replay: zero LLM calls
                inv = await repo.create_investigation(run_url, owner, repo_name, run_id, mode, cache_key=cache_key,
                                                      client_ip_hash=client,
                                                      cached_from=cached["investigation_id"])
                await replay(inv["id"], cached["investigation_id"], cached["created_at"])
                return {"id": inv["id"], "mode": mode, "status": "completed", "cache_hit": True}
            running = await repo.find_inflight(cache_key)
            if running:  # the same question is being answered right now: join it
                response.status_code = 200
                inv = await repo.get_investigation(running)
                return {"id": running, "mode": inv["mode"], "status": inv["status"], "deduplicated": True}
        # 4. concurrency
        active = sum(not task.done() for task in _tasks.values())
        if active >= limits.max_concurrent_investigations:
            raise HTTPException(429, budget.BUSY_MESSAGE.format(n=active))
        inv = await repo.create_investigation(run_url, owner, repo_name, run_id, mode, cache_key=cache_key,
                                              client_ip_hash=client)
        task = asyncio.create_task(
            run_investigation(inv["id"], request.app.state.deps_provider, request.app.state.checkpointer),
            name=f"investigation-{inv['id']}")
        _tasks[inv["id"]] = task
        task.add_done_callback(lambda _t, k=inv["id"]: _tasks.pop(k, None))
    return {"id": inv["id"], "mode": inv["mode"], "status": inv["status"], "cache_hit": False}


@app.get("/investigations/{investigation_id}")
async def get_investigation(investigation_id: uuid.UUID) -> dict:
    inv = await repo.get_investigation(investigation_id)
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found.")
    return {k: v for k, v in inv.items() if k not in PRIVATE_COLUMNS}


@app.post("/investigations/{investigation_id}/cancel")
async def cancel_investigation(investigation_id: uuid.UUID) -> dict:
    """Stop a queued or running investigation. Idempotent; 409 if it already finished."""
    inv = await repo.get_investigation(investigation_id)
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found.")
    if inv["status"] == "stopped":
        return {"id": investigation_id, "status": "stopped", "message": "Already stopped."}
    if inv["status"] in FINISHED_STATUSES:
        raise _already_finished(inv["status"])

    task = _tasks.get(investigation_id)
    if task is not None and not task.done():
        request_stop(investigation_id)
        task.cancel()  # run_guarded records the 'stopped' event and status
        await asyncio.wait({task}, timeout=CANCEL_WAIT_SECONDS)
        clear_stop_request(investigation_id)

    # Fallback: a task cancelled before it started never runs its handler, and after a
    # restart there is no task at all. Either way the status must not stay 'running'.
    inv = await repo.get_investigation(investigation_id)
    if inv["status"] in FINISHED_STATUSES:  # it finished before the stop landed
        raise _already_finished(inv["status"])
    if inv["status"] != "stopped":
        await repo.append_event(investigation_id, "stopped", {"message": STOPPED_MESSAGE})
        await repo.set_status(investigation_id, "stopped")
    return {"id": investigation_id, "status": "stopped", "message": STOPPED_MESSAGE}


def _already_finished(status: str) -> HTTPException:
    return HTTPException(status_code=409,
                         detail=f"This investigation has already finished (status: {status}); there is nothing to stop.")


@app.get("/investigations/{investigation_id}/events")
async def stream_events(investigation_id: uuid.UUID, request: Request,
                        after: int = Query(0, ge=0)) -> EventSourceResponse:
    """Replay events with seq > Last-Event-ID (or ?after=), then follow new ones.

    The Last-Event-ID header wins over ?after=, because a reconnecting browser
    sends the header while the URL still carries the original query.
    """
    if await repo.get_investigation(investigation_id) is None:
        raise HTTPException(status_code=404, detail="Investigation not found.")
    last_seq = after
    header = request.headers.get("last-event-id", "").strip()
    if header.isdigit():
        last_seq = int(header)
    return EventSourceResponse(event_stream(investigation_id, last_seq), ping=PING_SECONDS)


async def event_stream(investigation_id: uuid.UUID, last_seq: int):
    """Yield SSE messages for events with seq > last_seq, polling until a closing status.

    Every message is a default ("message") SSE event: id = seq, data = a JSON
    envelope {seq, type, payload, created_at}. The type travels in the data, not
    in the SSE event name, because a browser EventSource only delivers named
    events to listeners registered for that exact name: an event type the
    frontend does not know yet would be dropped silently.
    """
    while True:
        # Status first, then events: the ingest appends its final event before it
        # sets a final status, so a closing status here means nothing is left unread.
        inv = await repo.get_investigation(investigation_id)
        for event in await repo.list_events_after(investigation_id, last_seq):
            last_seq = event["seq"]
            envelope = {"seq": event["seq"], "type": event["type"], "payload": event["payload"],
                        "created_at": event.get("created_at")}
            yield {"id": str(event["seq"]), "data": json.dumps(envelope, default=str)}
        if inv is None or inv["status"] in STREAM_CLOSE_STATUSES:
            return
        await asyncio.sleep(POLL_SECONDS)
