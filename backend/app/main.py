"""FastAPI app: create investigations, run the ingest in the background, stream events over SSE.

Run from backend/:
    python run_dev.py
(it uses a SelectorEventLoop on Windows, which async psycopg needs).
"""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from app.config import get_settings
from app.db import repo
from app.db.pool import apply_schema, close_pool, open_pool
from app.github.client import parse_run_url
from app.pipeline.ingest import run_ingest

REQUIRED_SETTINGS = ("GITHUB_READ_TOKEN", "GITHUB_WRITE_TOKEN", "DEMO_REPO", "DATABASE_URL")
DEFAULT_FRONTEND_ORIGIN = "http://localhost:3000"
# 'interrupted' closes the stream too: nothing more will happen until a resume, which
# the frontend offers. Without it the stream would poll forever.
STREAM_CLOSE_STATUSES = {"completed", "failed", "stopped", "interrupted"}
POLL_SECONDS = 1.0
PING_SECONDS = 15

# Running ingest tasks, keyed by investigation id. Holding the reference stops the
# event loop from garbage-collecting a task while it runs.
_tasks: dict[uuid.UUID, asyncio.Task] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings(*REQUIRED_SETTINGS)
    app.state.settings = settings
    await open_pool(settings.database_url.get_secret_value())
    try:
        await apply_schema()
        yield
    finally:
        tasks = list(_tasks.values())
        for task in tasks:
            task.cancel()  # run_ingest marks the investigation 'interrupted'
        await asyncio.gather(*tasks, return_exceptions=True)
        await close_pool()


app = FastAPI(title="CI Failure Investigator", lifespan=lifespan)

_origins = [o.strip() for o in (get_settings().frontend_origin or DEFAULT_FRONTEND_ORIGIN).split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Last-Event-ID"],
)


class CreateInvestigation(BaseModel):
    run_url: str


@app.get("/health")
async def health() -> dict:
    return {"ok": True}


@app.post("/investigations", status_code=201)
async def create_investigation(body: CreateInvestigation, request: Request) -> dict:
    try:
        owner, repo_name, run_id, _job_id = parse_run_url(body.run_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    demo_repo = request.app.state.settings.demo_repo
    mode = "actionable" if f"{owner}/{repo_name}" == demo_repo else "read_only"
    inv = await repo.create_investigation(body.run_url.strip(), owner, repo_name, run_id, mode)

    task = asyncio.create_task(run_ingest(inv["id"]), name=f"ingest-{inv['id']}")
    _tasks[inv["id"]] = task
    task.add_done_callback(lambda _t, key=inv["id"]: _tasks.pop(key, None))
    return {"id": inv["id"], "mode": inv["mode"], "status": inv["status"]}


@app.get("/investigations/{investigation_id}")
async def get_investigation(investigation_id: uuid.UUID) -> dict:
    inv = await repo.get_investigation(investigation_id)
    if inv is None:
        raise HTTPException(status_code=404, detail="Investigation not found.")
    return inv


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
    """Yield SSE messages for events with seq > last_seq, polling until a closing status."""
    while True:
        # Status first, then events: the ingest appends its final event before it
        # sets a final status, so a closing status here means nothing is left unread.
        inv = await repo.get_investigation(investigation_id)
        for event in await repo.list_events_after(investigation_id, last_seq):
            last_seq = event["seq"]
            yield {"id": str(event["seq"]), "event": event["type"],
                   "data": json.dumps(event["payload"], default=str)}
        if inv is None or inv["status"] in STREAM_CLOSE_STATUSES:
            return
        await asyncio.sleep(POLL_SECONDS)
