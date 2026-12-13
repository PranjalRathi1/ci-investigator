"""The investigation lease (app/agent/lease.py): one process runs an investigation; another may take it over only
when the heartbeat is older than 60 s. Found live: a Render redeploy and a local server on one database both
resumed the same investigation at startup and ran it twice. No database: the store is tests/fake_store.py, whose
lease functions follow the SQL conditions in app/db/repo.py (test_lease_postgres.py runs the real SQL)."""

import asyncio
import uuid

import pytest

import app.pipeline.ingest as ingest
from app.agent import lease
from tests.agent_harness import DEMO_RUN_18, run
from tests.api_harness import finish
from tests.fake_github import OWNER, REPO
from tests.test_actions import GREEN, api, call, decide, demo_harness, payload, start, until_approval  # noqa: F401

OTHER = "another-live-process"
LIVE, STALE = 5, 61  # heartbeat ages in seconds (the lease goes stale after 60)


def investigation(store, status: str, owner_id: str | None = None, age: float = 0) -> uuid.UUID:
    inv = run(store.create_investigation("u", OWNER, REPO, DEMO_RUN_18, "actionable"))
    run(store.set_status(inv["id"], status))
    store.lease(inv["id"], owner_id, age)
    return inv["id"]


@pytest.fixture
def resumed(main, monkeypatch):
    """Record CI-polling resumes instead of running the graph."""
    calls: list = []

    async def fake_resume(investigation_id, provider, checkpointer, answer=None):
        calls.append(investigation_id)
    monkeypatch.setattr(main, "resume_investigation", fake_resume)
    return calls


def recover(main):
    async def startup():
        await main.recover_on_startup(main.app)
        await finish(main)
    run(startup())


# ---------------------------------------------------------------- startup takeover

def test_a_live_lease_blocks_takeover_at_startup(main, store, api, resumed):
    running = investigation(store, "running", OTHER, LIVE)
    waiting = investigation(store, "waiting_ci", OTHER, LIVE)
    recover(main)
    assert store.status(running) == "running" and store.types(running) == []  # not "interrupted"
    assert store.status(waiting) == "waiting_ci" and resumed == []  # its owner is still polling CI
    assert store.investigations[running]["owner_id"] == OTHER and store.claims == []


def test_a_stale_lease_allows_takeover_at_startup(main, store, api, resumed):
    running = investigation(store, "running", OTHER, STALE)
    waiting = investigation(store, "waiting_ci", OTHER, STALE)
    released = investigation(store, "queued", None)  # released or never held: free at once
    recover(main)
    assert store.status(running) == "interrupted" and store.types(running) == ["interrupted"]
    assert store.investigations[running]["owner_id"] is None  # interrupted means nobody holds it
    assert store.status(released) == "interrupted"
    assert resumed == [waiting] and store.investigations[waiting]["owner_id"] == lease.OWNER_ID


def test_the_lease_goes_stale_after_60_seconds_not_before(main, store, api, resumed):
    almost = investigation(store, "running", OTHER, 59)
    recover(main)
    assert store.status(almost) == "running"
    store.lease(almost, OTHER, 60.5)
    recover(main)
    assert store.status(almost) == "interrupted"


def test_two_processes_claiming_one_investigation_only_one_wins(store):
    inv_id = investigation(store, "waiting_ci", OTHER, STALE)
    first = run(store.claim_lease(inv_id, "process-a", ["waiting_ci"]))
    second = run(store.claim_lease(inv_id, "process-b", ["waiting_ci"]))
    assert first is not None and second is None
    assert store.investigations[inv_id]["owner_id"] == "process-a"


# ---------------------------------------------------------------- reading an investigation (GET, stream)

def test_get_marks_interrupted_only_once_the_lease_is_stale(main, store, api, resumed):
    inv_id = investigation(store, "running", OTHER, LIVE)
    body = run(call(main, "GET", f"/investigations/{inv_id}")).json()
    assert body["status"] == "running" and body["lease_stale"] is False and "owner_id" not in body
    assert store.types(inv_id) == []

    store.lease(inv_id, OTHER, STALE)  # its process died: no heartbeat for over 60 s
    body = run(call(main, "GET", f"/investigations/{inv_id}")).json()
    assert body["status"] == "interrupted" and body["lease_stale"] is True
    run(call(main, "GET", f"/investigations/{inv_id}"))
    assert store.types(inv_id) == ["interrupted"]  # marked once


def test_the_stream_of_a_dead_investigation_ends_with_interrupted(main, store, api, monkeypatch):
    monkeypatch.setattr(main, "POLL_SECONDS", 0)
    inv_id = investigation(store, "running", OTHER, STALE)
    run(store.append_event(inv_id, "started", {}))

    async def collect():
        return [m async for m in main.event_stream(inv_id, 0)]
    messages = run(asyncio.wait_for(collect(), timeout=5))
    assert [m["id"] for m in messages] == ["1", "2"] and '"interrupted"' in messages[-1]["data"]


def test_the_stream_takes_over_ci_polling_whose_owner_died(main, store, api, resumed):
    inv_id = investigation(store, "waiting_ci", OTHER, STALE)

    async def one_poll():
        stream = main.event_stream(inv_id, 0)
        task = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await stream.aclose()
        await finish(main)
    run(one_poll())
    assert resumed == [inv_id] and store.investigations[inv_id]["owner_id"] == lease.OWNER_ID


# ---------------------------------------------------------------- resume, approve, cancel

def test_resume_answers_409_while_the_lease_is_alive(main, store, api, resumed):
    inv_id = investigation(store, "running", OTHER, LIVE)
    response = run(call(main, "POST", f"/investigations/{inv_id}/resume"))
    assert response.status_code == 409 and "still running elsewhere" in response.json()["detail"]

    store.investigations[inv_id]["status"] = "interrupted"  # even if the row says interrupted
    response = run(call(main, "POST", f"/investigations/{inv_id}/resume"))
    assert response.status_code == 409 and "still running elsewhere" in response.json()["detail"]
    assert store.types(inv_id) == [] and store.claims == []


def test_resume_claims_a_stale_lease_atomically(main, store, api, monkeypatch):
    inv_id = investigation(store, "interrupted", OTHER, STALE)
    started: list = []

    async def fake_resume(investigation_id, provider, checkpointer, answer=None):
        started.append(investigation_id)
    monkeypatch.setattr(main, "resume_investigation", fake_resume)

    async def two_clicks():
        first = await call(main, "POST", f"/investigations/{inv_id}/resume")
        second = await call(main, "POST", f"/investigations/{inv_id}/resume")
        await finish(main)
        return first, second
    first, second = run(two_clicks())
    assert first.status_code == 200 and second.status_code == 409
    assert "still running elsewhere" in second.json()["detail"]  # the first click's process holds it now
    assert started == [inv_id] and store.types(inv_id) == ["resumed"]
    assert store.investigations[inv_id]["owner_id"] == lease.OWNER_ID


def test_approve_answers_409_while_another_process_holds_the_lease(main, store, api):
    inv_id = start(main, api)
    action_id = payload(store, inv_id, "approval_requested")["action_id"]
    assert store.investigations[inv_id]["owner_id"] is None  # paused for approval: no lease held
    store.lease(inv_id, OTHER, LIVE)
    response = decide(main, api, inv_id, action_id)
    assert response.status_code == 409 and "still running elsewhere" in response.json()["detail"]
    assert store.actions[(inv_id, action_id)]["status"] == "pending"

    store.lease(inv_id, OTHER, STALE)
    assert decide(main, api, inv_id, action_id).status_code == 200
    assert store.status(inv_id) == "completed" and store.investigations[inv_id]["owner_id"] is None


def test_cancel_does_not_claim_to_stop_another_process_s_investigation(main, store, api):
    inv_id = investigation(store, "running", OTHER, LIVE)
    response = run(call(main, "POST", f"/investigations/{inv_id}/cancel"))
    assert response.status_code == 409 and store.status(inv_id) == "running"


# ---------------------------------------------------------------- the owner: heartbeat, release, lost lease

def test_heartbeat_runs_while_polling_ci_and_the_lease_is_released_after(store, monkeypatch):
    monkeypatch.setattr(lease, "HEARTBEAT_SECONDS", 0.01)
    h = demo_harness()
    h.fake.pr_ci_plans = [GREEN]
    inv_id = until_approval(store, h)
    assert store.investigations[inv_id]["owner_id"] is None  # waiting for approval holds no lease
    seen: dict = {}

    async def slow_ci_wait(seconds):  # a CI poll wait that takes real time
        h.polls.append(seconds)
        if "beats" not in seen:
            before = len(store.beats)
            await asyncio.sleep(0.1)
            seen.update(beats=len(store.beats) - before, owner=store.investigations[inv_id]["owner_id"],
                        status=store.status(inv_id))

    async def approve():
        async with h.serving():
            h._poll_sleep = slow_ci_wait
            await h.answer(store, inv_id)
    run(approve())
    assert seen["status"] == "waiting_ci" and seen["owner"] == lease.OWNER_ID
    assert seen["beats"] >= 3  # refreshed during the wait
    assert store.status(inv_id) == "completed" and store.investigations[inv_id]["owner_id"] is None


def test_hold_does_not_run_an_investigation_another_process_holds(store):
    inv_id = investigation(store, "waiting_ci", OTHER, LIVE)

    async def scenario():
        async with lease.hold(inv_id) as held:
            return held
    assert run(scenario()) is False
    assert store.investigations[inv_id]["owner_id"] == OTHER  # untouched, not released


def test_a_taken_over_owner_stops_and_does_not_overwrite_the_new_owner(store, monkeypatch):
    """This process stalled for over 60 s and another one took over: the next heartbeat cancels the work here,
    and the cancellation neither marks the investigation interrupted nor releases the new owner's lease."""
    monkeypatch.setattr(lease, "HEARTBEAT_SECONDS", 0.01)
    inv_id = investigation(store, "running", lease.OWNER_ID, 0)

    async def work():
        store.lease(inv_id, OTHER, 0)  # the takeover
        await asyncio.Event().wait()

    async def scenario():
        async with lease.hold(inv_id) as held:
            assert held
            await ingest.run_guarded(inv_id, work)
    with pytest.raises(asyncio.CancelledError):
        run(scenario())
    assert store.status(inv_id) == "running" and store.types(inv_id) == []
    assert store.investigations[inv_id]["owner_id"] == OTHER


def test_shutdown_marks_its_own_investigation_interrupted_and_releases_it(store):
    inv_id = investigation(store, "running", lease.OWNER_ID, 0)
    started = asyncio.Event()

    async def work():
        started.set()
        await asyncio.Event().wait()

    async def scenario():
        async def body():
            async with lease.hold(inv_id):
                await ingest.run_guarded(inv_id, work)
        task = asyncio.create_task(body())
        await started.wait()
        task.cancel()  # what a server shutdown does
        await asyncio.gather(task, return_exceptions=True)
    run(scenario())
    assert store.status(inv_id) == "interrupted" and store.types(inv_id) == ["interrupted"]
    assert store.investigations[inv_id]["owner_id"] is None and store.lease_free(store.investigations[inv_id])
