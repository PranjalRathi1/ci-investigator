"""Unit tests for the SSE event stream: replay and closing. No database: repo calls are faked."""

import asyncio
import json
import uuid

import pytest

INV_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


@pytest.fixture(autouse=True)
def no_poll_delay(main, monkeypatch):
    monkeypatch.setattr(main, "POLL_SECONDS", 0)


def fake_repo(monkeypatch, main, statuses: list[str], events: list[dict]):
    """get_investigation returns the statuses in turn (the last one repeats)."""
    calls = {"n": 0}

    async def get_investigation(investigation_id):
        status = statuses[min(calls["n"], len(statuses) - 1)]
        calls["n"] += 1
        return {"id": investigation_id, "status": status}

    async def list_events_after(investigation_id, after_seq):
        return [e for e in events if e["seq"] > after_seq]

    monkeypatch.setattr(main.repo, "get_investigation", get_investigation)
    monkeypatch.setattr(main.repo, "list_events_after", list_events_after)
    return calls


def collect(main, last_seq: int) -> list[dict]:
    async def run():
        return [msg async for msg in main.event_stream(INV_ID, last_seq)]
    # A stream that never closes fails here instead of hanging the test run.
    return asyncio.run(asyncio.wait_for(run(), timeout=5))


def event(seq: int, type_: str) -> dict:
    return {"seq": seq, "type": type_, "payload": {"n": seq}, "created_at": "2026-12-11T10:00:0%dZ" % seq}


def envelope(message: dict) -> dict:
    return json.loads(message["data"])


@pytest.mark.parametrize("status", ["completed", "failed", "stopped", "interrupted"])
def test_stream_sends_remaining_events_then_closes(monkeypatch, main, status):
    fake_repo(monkeypatch, main, [status], [event(1, "started"), event(2, "run_summary"), event(3, "error")])
    messages = collect(main, last_seq=1)
    assert [(m["id"], envelope(m)["type"]) for m in messages] == [("2", "run_summary"), ("3", "error")]
    assert envelope(messages[0]) == {"seq": 2, "type": "run_summary", "payload": {"n": 2},
                                     "created_at": "2026-12-11T10:00:02Z"}
    # No SSE event name: everything arrives as a default "message" event, so the
    # browser delivers event types the frontend has never seen.
    assert all("event" not in m for m in messages)


def test_stream_closes_when_running_investigation_becomes_interrupted(monkeypatch, main):
    events = [event(1, "started")]
    calls = fake_repo(monkeypatch, main, ["running", "running", "interrupted"], events)
    events.append(event(2, "error"))  # written before the status changed to interrupted
    messages = collect(main, last_seq=0)
    assert [m["id"] for m in messages] == ["1", "2"]
    assert calls["n"] == 3  # polled while running, closed on the first 'interrupted'


def test_stream_keeps_polling_while_running(monkeypatch, main):
    calls = fake_repo(monkeypatch, main, ["running"] * 5 + ["completed"], [event(1, "started")])
    messages = collect(main, last_seq=0)
    assert [m["id"] for m in messages] == ["1"]
    assert calls["n"] == 6
