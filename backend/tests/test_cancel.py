"""POST /investigations/{id}/cancel and cancellation handling in run_guarded. No DB: repo is faked."""

import asyncio
import uuid

import httpx
import pytest

import app.pipeline.ingest as ingest

INV_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


class FakeRepo:
    def __init__(self):
        self.investigations: dict[uuid.UUID, dict] = {}
        self.events: dict[uuid.UUID, list[dict]] = {}

    def add(self, investigation_id: uuid.UUID, status: str) -> None:
        self.investigations[investigation_id] = {"id": investigation_id, "status": status, "error": None}
        self.events[investigation_id] = []

    def status(self, investigation_id: uuid.UUID) -> str:
        return self.investigations[investigation_id]["status"]

    def types(self, investigation_id: uuid.UUID) -> list[str]:
        return [e["type"] for e in self.events[investigation_id]]

    async def get_investigation(self, investigation_id):
        inv = self.investigations.get(investigation_id)
        return dict(inv) if inv else None

    async def set_status(self, investigation_id, status, error=None):
        self.investigations[investigation_id].update(status=status, error=error)

    async def append_event(self, investigation_id, type_, payload=None):
        seq = len(self.events[investigation_id]) + 1
        self.events[investigation_id].append({"seq": seq, "type": type_, "payload": payload or {}})
        return seq

    async def mark_interrupted(self, investigation_id, message, owner_id=None):
        """No lease here: the cancelled process is the owner."""
        if self.investigations[investigation_id]["status"] not in ("queued", "running"):
            return False
        await self.append_event(investigation_id, "interrupted", {"message": message})
        await self.set_status(investigation_id, "interrupted", error=message)
        return True


@pytest.fixture
def fake(monkeypatch, main):
    fake = FakeRepo()
    for name in ("get_investigation", "set_status", "append_event", "mark_interrupted"):
        monkeypatch.setattr(main.repo, name, getattr(fake, name))
    monkeypatch.setattr(main, "_tasks", {})
    return fake


def post_cancel(main):
    async def call():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(f"/investigations/{INV_ID}/cancel")
    return call()


def blocking_work(investigation_id, started: asyncio.Event):
    """An investigation that starts, then runs until cancelled."""
    async def work():
        await ingest.repo.set_status(investigation_id, "running")
        await ingest.repo.append_event(investigation_id, "started", {})
        started.set()
        await asyncio.Event().wait()
    return work


def test_cancel_running_investigation_stops_it_and_is_idempotent(monkeypatch, main, fake):
    fake.add(INV_ID, "queued")

    async def scenario():
        started = asyncio.Event()
        task = asyncio.create_task(ingest.run_guarded(INV_ID, blocking_work(INV_ID, started)))
        main._tasks[INV_ID] = task
        await started.wait()
        assert fake.status(INV_ID) == "running"

        first = await post_cancel(main)
        assert task.cancelled()
        second = await post_cancel(main)
        return first, second

    first, second = asyncio.run(scenario())
    assert first.status_code == 200 and first.json()["status"] == "stopped"
    assert second.status_code == 200 and second.json()["status"] == "stopped"
    assert fake.status(INV_ID) == "stopped"
    assert fake.investigations[INV_ID]["error"] is None
    assert fake.types(INV_ID) == ["started", "stopped"]  # exactly one 'stopped' event
    assert ingest._stop_requested == set()


def test_cancel_task_that_never_ran_its_handler_still_sets_stopped(main, fake):
    """A task cancelled before it starts never runs run_ingest's except block."""
    fake.add(INV_ID, "running")

    async def scenario():
        main._tasks[INV_ID] = asyncio.create_task(asyncio.sleep(3600))
        return await post_cancel(main)

    response = asyncio.run(scenario())
    assert response.status_code == 200
    assert fake.status(INV_ID) == "stopped"
    assert fake.types(INV_ID) == ["stopped"]
    # The Stop mark must not outlive the request, or a later shutdown would look like a Stop.
    assert ingest._stop_requested == set()


@pytest.mark.parametrize("status", ["queued", "running"])
def test_cancel_without_a_task_still_sets_stopped(main, fake, status):
    """After a server restart there is no task, but the row may still say queued/running."""
    fake.add(INV_ID, status)
    response = asyncio.run(post_cancel(main))
    assert response.status_code == 200
    assert fake.status(INV_ID) == "stopped"
    assert fake.types(INV_ID) == ["stopped"]


@pytest.mark.parametrize("status", ["completed", "failed", "interrupted"])
def test_cancel_finished_investigation_returns_409(main, fake, status):
    fake.add(INV_ID, status)
    response = asyncio.run(post_cancel(main))
    assert response.status_code == 409
    assert "already finished" in response.json()["detail"] and status in response.json()["detail"]
    assert fake.status(INV_ID) == status
    assert fake.types(INV_ID) == []


def test_cancel_unknown_investigation_returns_404(main, fake):
    assert asyncio.run(post_cancel(main)).status_code == 404


def test_shutdown_cancellation_marks_interrupted_not_running(monkeypatch, main, fake):
    fake.add(INV_ID, "queued")

    async def scenario():
        started = asyncio.Event()
        task = asyncio.create_task(ingest.run_guarded(INV_ID, blocking_work(INV_ID, started)))
        await started.wait()
        task.cancel()  # no request_stop(): this is a server shutdown
        await asyncio.gather(task, return_exceptions=True)
        return task

    task = asyncio.run(scenario())
    assert task.cancelled()
    assert fake.status(INV_ID) == "interrupted"
    assert fake.types(INV_ID) == ["started", "interrupted"]
