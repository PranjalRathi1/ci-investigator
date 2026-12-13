"""FastAPI app: create investigations, run the agent graph in the background, stream events over SSE.
Also serves the read-only MCP tools at /mcp (bearer token required; see app/mcp_server/server.py),
which the agent itself calls over HTTP.

POST /investigations: rate limits per client → daily token budget → level-1 cache (instant replay of the
diagnosis, then a fresh action stage) → in-flight dedupe → concurrency limit → start the graph
(app/agent/runner.py). POST .../actions/{action_id}/approve|reject answers the graph's approval interrupt;
POST .../resume continues an interrupted investigation from its last checkpoint.

Several processes may share one database (a local server and Render, or two Render instances during a deploy), so
each investigation has a lease (app/agent/lease.py): the process running it refreshes a heartbeat every 10 s.
An investigation whose heartbeat is older than 60 s has no live owner: at startup, and whenever it is read
(GET or the event stream), 'queued'/'running' becomes 'interrupted' and 'waiting_ci' is claimed and its CI polling
resumed here. A live lease is never taken over; resuming one answers 409.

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
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from app.agent import budget, lease
from app.agent.cache import CACHE_MAX_AGE_SECONDS, compute_cache_key, replay
from app.agent.llm import openai_model_name
from app.agent.action_stage import action_id_of
from app.agent.runner import open_checkpointer, production_deps, resume_investigation, run_investigation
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
SETTLE_WAIT_SECONDS = 10.0  # an approval waits this long for the graph to finish pausing
RESTART_MESSAGE = ("The server running this investigation stopped before it finished. Resume continues from the "
                   "last checkpoint.")
RUNNING_ELSEWHERE = "This investigation is still running elsewhere (another server process is working on it)."
# Statuses with a running task, so with a lease that must stay alive (awaiting_approval has no task).
TAKEOVER_STATUSES = ("queued", "running", "waiting_ci")
PRIVATE_COLUMNS = {"client_ip_hash", "cache_key", "owner_id"}  # never sent to the browser
POLL_SECONDS = 1.0
PING_SECONDS = 15

# Running graph tasks, keyed by investigation id. Holding the reference stops the event loop from
# garbage-collecting a task while it runs. Tasks named "investigation-…" (a diagnosis, or a resume of one)
# count against MAX_CONCURRENT_INVESTIGATIONS; "action-…" tasks (after an approval, CI polling) do not.
_tasks: dict[uuid.UUID, asyncio.Task] = {}
# Serializes "is it cached / already running / is there room" with the insert that follows.
_admission_lock = asyncio.Lock()
# Serializes approval decisions (pending check, action caps, the decision itself).
_action_lock = asyncio.Lock()


def _start(investigation_id: uuid.UUID, coro, kind: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=f"{kind}-{investigation_id}")
    _tasks[investigation_id] = task
    task.add_done_callback(lambda t, k=investigation_id: _tasks.pop(k) if _tasks.get(k) is t else None)
    return task


def _active_investigations() -> int:
    return sum(not t.done() and t.get_name().startswith("investigation-") for t in _tasks.values())


async def recover_on_startup(app: FastAPI) -> None:
    """Take over what no live process runs any more (see recover_if_stale). An investigation another live process
    is running (heartbeat younger than 60 s) is left alone; 'awaiting_approval' needs nothing: it waits for the user."""
    for inv in await repo.list_investigations_by_status(list(TAKEOVER_STATUSES)):
        await recover_if_stale(app, inv)


async def recover_if_stale(app: FastAPI, inv: dict) -> bool:
    """If no live process holds this investigation's lease (heartbeat older than 60 s, or released):
    'queued'/'running' → 'interrupted' (the UI offers Resume); 'waiting_ci' → claim it and resume the CI polling
    from the last checkpoint here. Both are atomic, so of several processes (or streams) only one acts.
    True if something changed."""
    if not inv.get("lease_stale") or inv["status"] not in TAKEOVER_STATUSES or inv["id"] in _tasks:
        return False
    if inv["status"] == "waiting_ci":
        if await repo.claim_lease(inv["id"], lease.OWNER_ID, ["waiting_ci"]) is None:
            return False
        _start(inv["id"], resume_investigation(inv["id"], app.state.deps_provider, app.state.checkpointer), "action")
        return True
    return await repo.mark_interrupted(inv["id"], RESTART_MESSAGE)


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
            await recover_on_startup(app)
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
            if cached:  # replay the diagnosis (zero LLM calls); the action stage runs fresh
                inv = await repo.create_investigation(run_url, owner, repo_name, run_id, mode, cache_key=cache_key,
                                                      client_ip_hash=client,
                                                      cached_from=cached["investigation_id"],
                                                      owner_id=lease.OWNER_ID)
                await replay(inv["id"], cached["investigation_id"], cached["created_at"])
                await repo.set_status(inv["id"], "running")
                _start(inv["id"], run_investigation(inv["id"], request.app.state.deps_provider,
                                                    request.app.state.checkpointer, cached=cached), "investigation")
                return {"id": inv["id"], "mode": mode, "status": "running", "cache_hit": True}
            running = await repo.find_inflight(cache_key)
            if running:  # the same question is being answered right now: join it
                response.status_code = 200
                inv = await repo.get_investigation(running)
                return {"id": running, "mode": inv["mode"], "status": inv["status"], "deduplicated": True}
        # 4. concurrency
        active = _active_investigations()
        if active >= limits.max_concurrent_investigations:
            raise HTTPException(429, budget.BUSY_MESSAGE.format(n=active))
        inv = await repo.create_investigation(run_url, owner, repo_name, run_id, mode, cache_key=cache_key,
                                              client_ip_hash=client, owner_id=lease.OWNER_ID)
        _start(inv["id"], run_investigation(inv["id"], request.app.state.deps_provider,
                                            request.app.state.checkpointer), "investigation")
    return {"id": inv["id"], "mode": inv["mode"], "status": inv["status"], "cache_hit": False}


@app.get("/investigations/{investigation_id}")
async def get_investigation(investigation_id: uuid.UUID, request: Request) -> dict:
    inv = await repo.get_investigation(investigation_id)
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found.")
    if await recover_if_stale(request.app, inv):
        inv = await repo.get_investigation(investigation_id) or inv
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
    if (task is None or task.done()) and inv["status"] in TAKEOVER_STATUSES and not inv.get("lease_stale", True):
        # another process's task can't be cancelled from here; marking it 'stopped' would be untrue
        raise HTTPException(409, RUNNING_ELSEWHERE[:-1] + ", so it can't be stopped from here.")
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


class RejectBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


STALE_ACTION = "This action is no longer pending or no longer matches what was proposed (stale or changed). Reload the page."


@app.post("/investigations/{investigation_id}/actions/{action_id}/approve")
async def approve_action(investigation_id: uuid.UUID, action_id: str, request: Request) -> dict:
    """Approve the pending action: the graph resumes and executes it. 409 if it is stale or changed,
    429 over the action caps."""
    return await _decide(investigation_id, action_id, "approve", request)


@app.post("/investigations/{investigation_id}/actions/{action_id}/reject")
async def reject_action(investigation_id: uuid.UUID, action_id: str, request: Request,
                        body: RejectBody | None = None) -> dict:
    """Reject the pending action: nothing is executed; the investigation completes ('rejected by user')."""
    return await _decide(investigation_id, action_id, "reject", request, (body.reason or "").strip() if body else None)


async def _decide(investigation_id: uuid.UUID, action_id: str, decision: str, request: Request,
                  reason: str | None = None) -> dict:
    async with _action_lock:
        inv = await repo.get_investigation(investigation_id)
        if inv is None:
            raise HTTPException(404, "Investigation not found.")
        if inv["mode"] != "actionable":
            raise HTTPException(409, "Actions are disabled for this repository.")
        task = _tasks.get(investigation_id)
        if task is not None and not task.done():  # the graph is still pausing at the approval
            await asyncio.wait({task}, timeout=SETTLE_WAIT_SECONDS)
            if not task.done():
                raise HTTPException(409, "The investigation is busy; try again in a moment.")
        inv = await repo.get_investigation(investigation_id)
        action = await repo.get_action(investigation_id, action_id)
        if action is None or action["status"] != "pending" or inv["status"] != "awaiting_approval" \
                or action_id_of(action["kind"], action["payload"]) != action_id:
            raise HTTPException(409, STALE_ACTION)
        client = budget.ip_hash(budget.client_ip(request))
        if not inv.get("lease_stale", True):  # waiting for approval holds no lease: someone else is acting on it
            raise HTTPException(409, RUNNING_ELSEWHERE)
        if decision == "approve":
            limits = budget.BudgetLimits.from_settings(request.app.state.settings)
            now = datetime.now(UTC)
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            if await repo.count_approved_actions_since(midnight) >= limits.max_actions_per_day:
                raise HTTPException(429, budget.ACTIONS_DAY_MESSAGE.format(n=limits.max_actions_per_day))
            if await repo.count_approved_actions_since(now - timedelta(days=1), client) >= \
                    limits.max_actions_per_ip_per_day:
                raise HTTPException(429, budget.ACTIONS_IP_MESSAGE.format(n=limits.max_actions_per_ip_per_day))
        # The graph resumes in this process: take the lease first, atomically (another process may be deciding too).
        if await repo.claim_lease(investigation_id, lease.OWNER_ID, ["awaiting_approval"]) is None:
            inv = await repo.get_investigation(investigation_id)
            raise HTTPException(409, STALE_ACTION if inv["status"] != "awaiting_approval" else RUNNING_ELSEWHERE)
        decided = await repo.decide_action(investigation_id, action_id,
                                           "approved" if decision == "approve" else "rejected", client)
        if decided is None:
            await repo.release_lease(investigation_id, lease.OWNER_ID)
            raise HTTPException(409, STALE_ACTION)
        await repo.set_status(investigation_id, "running")
        answer = {"decision": decision, "action_id": action_id, "reason": reason or None}
        _start(investigation_id, resume_investigation(investigation_id, request.app.state.deps_provider,
                                                      request.app.state.checkpointer, answer), "action")
    return {"id": investigation_id, "action_id": action_id,
            "status": "approved" if decision == "approve" else "rejected"}


@app.post("/investigations/{investigation_id}/resume")
async def resume(investigation_id: uuid.UUID, request: Request) -> dict:
    """Continue an interrupted investigation from its last LangGraph checkpoint. The lease is claimed with the same
    atomic update as any takeover: 409 "still running elsewhere" while another process's heartbeat is alive."""
    async with _admission_lock:
        inv = await repo.get_investigation(investigation_id)
        if inv is None:
            raise HTTPException(404, "Investigation not found.")
        if inv["status"] in TAKEOVER_STATUSES and not inv.get("lease_stale", True):
            raise HTTPException(409, RUNNING_ELSEWHERE)
        if inv["status"] != "interrupted":
            raise HTTPException(409, f"Only an interrupted investigation can be resumed (status: {inv['status']}).")
        limits = budget.BudgetLimits.from_settings(request.app.state.settings)
        active = _active_investigations()
        if active >= limits.max_concurrent_investigations:
            raise HTTPException(429, budget.BUSY_MESSAGE.format(n=active))
        # interrupted → running and the lease to this process, in one statement: of two clicks (or two
        # processes) only one gets the row.
        if await repo.claim_lease(investigation_id, lease.OWNER_ID, ["interrupted"], new_status="running") is None:
            inv = await repo.get_investigation(investigation_id)
            if inv["status"] != "interrupted":
                raise HTTPException(409, RUNNING_ELSEWHERE if inv["status"] in TAKEOVER_STATUSES else
                                    f"Only an interrupted investigation can be resumed (status: {inv['status']}).")
            raise HTTPException(409, RUNNING_ELSEWHERE)
        await repo.append_event(investigation_id, "resumed", {"message": "Resumed from the last checkpoint."})
        _start(investigation_id, resume_investigation(investigation_id, request.app.state.deps_provider,
                                                      request.app.state.checkpointer), "investigation")
    return {"id": investigation_id, "status": "running"}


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
        if inv is not None and await recover_if_stale(app, inv):  # its process died: interrupted, or CI resumed
            inv = await repo.get_investigation(investigation_id)
        for event in await repo.list_events_after(investigation_id, last_seq):
            last_seq = event["seq"]
            envelope = {"seq": event["seq"], "type": event["type"], "payload": event["payload"],
                        "created_at": event.get("created_at")}
            yield {"id": str(event["seq"]), "data": json.dumps(envelope, default=str)}
        if inv is None or inv["status"] in STREAM_CLOSE_STATUSES:
            return
        await asyncio.sleep(POLL_SECONDS)
