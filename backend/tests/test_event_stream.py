"""Unit tests for the SSE event stream: replay and closing. No database: repo calls are faked."""

import asyncio
import importlib
import uuid

import pytest

import app.config as config

INV_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


@pytest.fixture
def main(monkeypatch, tmp_path):
    # Importing app.main reads settings for CORS; never let a test read the real .env.
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "missing.env")
    module = importlib.import_module("app.main")
    monkeypatch.setattr(module, "POLL_SECONDS", 0)
    return module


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
    return {"seq": seq, "type": type_, "payload": {"n": seq}}


@pytest.mark.parametrize("status", ["completed", "failed", "stopped", "interrupted"])
def test_stream_sends_remaining_events_then_closes(monkeypatch, main, status):
    fake_repo(monkeypatch, main, [status], [event(1, "started"), event(2, "run_summary"), event(3, "error")])
    messages = collect(main, last_seq=1)
    assert [(m["id"], m["event"]) for m in messages] == [("2", "run_summary"), ("3", "error")]
    assert messages[0]["data"] == '{"n": 2}'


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
