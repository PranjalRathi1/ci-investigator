"""An in-memory stand-in for every function in app/db/repo.py (no database in tests)."""

import uuid
from datetime import UTC, datetime, timedelta

import app.db.repo as repo_module


class FakeStore:
    FUNCTIONS = ("create_investigation", "set_status", "append_event", "list_events_after", "list_events",
                 "get_investigation", "replay_events", "record_llm_usage", "tokens_used_today",
                 "count_investigations_since", "find_inflight", "get_investigation_cache",
                 "put_investigation_cache", "tool_cache_get", "tool_cache_put")

    def __init__(self):
        self.investigations: dict[uuid.UUID, dict] = {}
        self.events: dict[uuid.UUID, list[dict]] = {}
        self.usage: list[dict] = []
        self.inv_cache: dict[str, dict] = {}
        self.tools: dict[str, tuple[str, int | None]] = {}
        self.now = lambda: datetime.now(UTC)

    def install(self, monkeypatch) -> None:
        for name in self.FUNCTIONS:
            monkeypatch.setattr(repo_module, name, getattr(self, name))

    # helpers for assertions
    def types(self, investigation_id) -> list[str]:
        return [e["type"] for e in self.events[investigation_id]]

    def payloads(self, investigation_id, type_: str) -> list[dict]:
        return [e["payload"] for e in self.events[investigation_id] if e["type"] == type_]

    def status(self, investigation_id) -> str:
        return self.investigations[investigation_id]["status"]

    def llm_calls(self, investigation_id=None) -> int:
        return sum(1 for u in self.usage if investigation_id is None or u["investigation_id"] == investigation_id)

    # repo functions
    async def create_investigation(self, run_url, owner, repo, run_id, mode, *, cache_key=None,
                                   client_ip_hash=None, cached_from=None):
        inv = {"id": uuid.uuid4(), "run_url": run_url, "owner": owner, "repo": repo, "run_id": run_id,
               "mode": mode, "status": "queued", "error": None, "cache_key": cache_key,
               "client_ip_hash": client_ip_hash, "cached_from": cached_from, "created_at": self.now(),
               "updated_at": self.now()}
        self.investigations[inv["id"]] = inv
        self.events[inv["id"]] = []
        return dict(inv)

    async def set_status(self, investigation_id, status, error=None):
        self.investigations[investigation_id].update(status=status, error=error)

    async def append_event(self, investigation_id, type_, payload=None):
        if investigation_id not in self.investigations:
            raise LookupError(f"Investigation {investigation_id} not found")
        events = self.events[investigation_id]
        events.append({"seq": len(events) + 1, "type": type_, "payload": payload or {}, "created_at": self.now()})
        return len(events)

    async def list_events_after(self, investigation_id, after_seq):
        return [dict(e) for e in self.events.get(investigation_id, []) if e["seq"] > after_seq]

    async def list_events(self, investigation_id):
        return await self.list_events_after(investigation_id, 0)

    async def get_investigation(self, investigation_id):
        inv = self.investigations.get(investigation_id)
        return dict(inv) if inv else None

    async def replay_events(self, source_id, target_id, events):
        self.events[target_id] = [{"seq": i, "type": t, "payload": p, "created_at": self.now()}
                                  for i, (t, p) in enumerate(events, 1)]

    async def record_llm_usage(self, investigation_id, node, model, input_tokens, cached_input_tokens, output_tokens):
        self.usage.append({"investigation_id": investigation_id, "node": node, "model": model,
                           "input_tokens": input_tokens, "cached_input_tokens": cached_input_tokens,
                           "output_tokens": output_tokens, "created_at": self.now()})

    async def tokens_used_today(self):
        midnight = self.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return sum(u["input_tokens"] + u["output_tokens"] for u in self.usage if u["created_at"] >= midnight)

    async def count_investigations_since(self, client_ip_hash, since):
        return sum(1 for i in self.investigations.values()
                   if i["client_ip_hash"] == client_ip_hash and i["created_at"] >= since and i["cached_from"] is None)

    async def find_inflight(self, cache_key):
        for inv in sorted(self.investigations.values(), key=lambda i: i["created_at"], reverse=True):
            if inv["cache_key"] == cache_key and inv["status"] in ("queued", "running") and inv["cached_from"] is None:
                return inv["id"]
        return None

    async def get_investigation_cache(self, cache_key, max_age_seconds):
        entry = self.inv_cache.get(cache_key)
        if entry is None or self.now() - entry["created_at"] > timedelta(seconds=max_age_seconds):
            return None
        if self.investigations[entry["investigation_id"]]["status"] != "completed":
            return None
        return dict(entry)

    async def put_investigation_cache(self, cache_key, investigation_id):
        self.inv_cache[cache_key] = {"investigation_id": investigation_id, "created_at": self.now()}

    async def tool_cache_get(self, cache_key):
        entry = self.tools.get(cache_key)
        return entry[0] if entry else None

    async def tool_cache_put(self, cache_key, tool, result, ttl_seconds):
        self.tools[cache_key] = (result, ttl_seconds)
