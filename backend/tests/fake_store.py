"""An in-memory stand-in for every function in app/db/repo.py (no database in tests)."""

import uuid
from datetime import UTC, datetime, timedelta

import app.db.repo as repo_module

LEASE_STALE = timedelta(seconds=repo_module.LEASE_STALE_SECONDS)


class FakeStore:
    FUNCTIONS = ("create_investigation", "set_status", "append_event", "list_events_after", "list_events",
                 "get_investigation", "replay_events", "record_llm_usage", "tokens_used_today",
                 "count_investigations_since", "find_inflight", "get_investigation_cache",
                 "put_investigation_cache", "tool_cache_get", "tool_cache_put", "create_action", "get_action",
                 "decide_action", "update_action", "count_approved_actions_since", "list_investigations_by_status",
                 "claim_lease", "heartbeat", "release_lease", "mark_interrupted")

    def __init__(self):
        self.investigations: dict[uuid.UUID, dict] = {}
        self.events: dict[uuid.UUID, list[dict]] = {}
        self.usage: list[dict] = []
        self.inv_cache: dict[str, dict] = {}
        self.tools: dict[str, tuple[str, int | None]] = {}
        self.actions: dict[tuple[uuid.UUID, str], dict] = {}
        self.claims: list[tuple[uuid.UUID, str]] = []  # successful claim_lease calls
        self.beats: list[uuid.UUID] = []  # successful heartbeats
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

    def lease_free(self, inv: dict) -> bool:
        return inv["heartbeat_at"] is None or inv["heartbeat_at"] < self.now() - LEASE_STALE

    def _row(self, inv: dict) -> dict:
        return {**inv, "lease_stale": self.lease_free(inv)}

    def lease(self, investigation_id, owner_id: str | None, age_seconds: float = 0) -> None:
        """Test helper: give the lease to ``owner_id`` with a heartbeat ``age_seconds`` old (None: released)."""
        self.investigations[investigation_id].update(
            owner_id=owner_id, heartbeat_at=None if owner_id is None else self.now() - timedelta(seconds=age_seconds))

    # repo functions
    async def create_investigation(self, run_url, owner, repo, run_id, mode, *, cache_key=None,
                                   client_ip_hash=None, cached_from=None, owner_id=None):
        inv = {"id": uuid.uuid4(), "run_url": run_url, "owner": owner, "repo": repo, "run_id": run_id,
               "mode": mode, "status": "queued", "error": None, "cache_key": cache_key,
               "client_ip_hash": client_ip_hash, "cached_from": cached_from, "created_at": self.now(),
               "updated_at": self.now(), "owner_id": owner_id,
               "heartbeat_at": self.now() if owner_id is not None else None}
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
        return self._row(inv) if inv else None

    async def replay_events(self, source_id, target_id, events):
        self.events[target_id] = [{"seq": i, "type": t, "payload": p, "created_at": self.now()}
                                  for i, (t, p) in enumerate(events, 1)]

    async def record_llm_usage(self, investigation_id, node, model, input_tokens, cached_input_tokens, output_tokens,
                               reasoning_tokens=0):
        self.usage.append({"investigation_id": investigation_id, "node": node, "model": model,
                           "input_tokens": input_tokens, "cached_input_tokens": cached_input_tokens,
                           "output_tokens": output_tokens, "reasoning_tokens": reasoning_tokens,
                           "created_at": self.now()})

    async def tokens_used_today(self):
        midnight = self.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return sum(u["input_tokens"] + u["output_tokens"] for u in self.usage if u["created_at"] >= midnight)

    async def count_investigations_since(self, client_ip_hash, since):
        return sum(1 for i in self.investigations.values()
                   if i["client_ip_hash"] == client_ip_hash and i["created_at"] >= since and i["cached_from"] is None)

    async def find_inflight(self, cache_key):
        for inv in sorted(self.investigations.values(), key=lambda i: i["created_at"], reverse=True):
            if inv["cache_key"] == cache_key and inv["status"] in ("queued", "running") and inv["cached_from"] is None \
                    and not self.lease_free(inv):
                return inv["id"]
        return None

    async def get_investigation_cache(self, cache_key, max_age_seconds):
        entry = self.inv_cache.get(cache_key)
        if entry is None or self.now() - entry["created_at"] > timedelta(seconds=max_age_seconds):
            return None
        return dict(entry)

    async def put_investigation_cache(self, cache_key, investigation_id, diagnosis):
        self.inv_cache[cache_key] = {"investigation_id": investigation_id, "created_at": self.now(),
                                     "diagnosis": diagnosis}

    async def tool_cache_get(self, cache_key):
        entry = self.tools.get(cache_key)
        return entry[0] if entry else None

    async def tool_cache_put(self, cache_key, tool, result, ttl_seconds):
        self.tools[cache_key] = (result, ttl_seconds)

    # actions
    async def create_action(self, investigation_id, action_id, kind, payload):
        self.actions.setdefault((investigation_id, action_id), {
            "investigation_id": investigation_id, "action_id": action_id, "kind": kind, "payload": payload,
            "status": "pending", "approver_ip_hash": None, "decided_at": None, "result": None,
            "created_at": self.now()})
        return dict(self.actions[(investigation_id, action_id)])

    async def get_action(self, investigation_id, action_id):
        row = self.actions.get((investigation_id, action_id))
        return dict(row) if row else None

    async def decide_action(self, investigation_id, action_id, status, approver_ip_hash):
        row = self.actions.get((investigation_id, action_id))
        if row is None or row["status"] != "pending":
            return None
        row.update(status=status, approver_ip_hash=approver_ip_hash, decided_at=self.now())
        return dict(row)

    async def update_action(self, investigation_id, action_id, status, result=None):
        row = self.actions[(investigation_id, action_id)]
        row["status"] = status
        if result is not None:
            row["result"] = result

    async def count_approved_actions_since(self, since, approver_ip_hash=None):
        return sum(1 for a in self.actions.values()
                   if a["status"] in ("approved", "executed", "failed") and a["decided_at"] and a["decided_at"] >= since
                   and (approver_ip_hash is None or a["approver_ip_hash"] == approver_ip_hash))

    async def list_investigations_by_status(self, statuses):
        return [self._row(i) for i in sorted(self.investigations.values(), key=lambda i: i["created_at"])
                if i["status"] in statuses]

    # lease (the same conditions as the SQL in app/db/repo.py)
    async def claim_lease(self, investigation_id, owner_id, statuses=None, new_status=None):
        inv = self.investigations.get(investigation_id)
        if inv is None or not self.lease_free(inv) or (statuses is not None and inv["status"] not in statuses):
            return None
        inv.update(owner_id=owner_id, heartbeat_at=self.now(), status=new_status or inv["status"])
        self.claims.append((investigation_id, owner_id))
        return {**inv, "lease_stale": False}

    async def heartbeat(self, investigation_id, owner_id):
        inv = self.investigations.get(investigation_id)
        if inv is None or inv["owner_id"] != owner_id:
            return False
        inv["heartbeat_at"] = self.now()
        self.beats.append(investigation_id)
        return True

    async def release_lease(self, investigation_id, owner_id):
        inv = self.investigations.get(investigation_id)
        if inv is not None and inv["owner_id"] == owner_id:
            inv.update(owner_id=None, heartbeat_at=None)

    async def mark_interrupted(self, investigation_id, message, owner_id=None):
        inv = self.investigations.get(investigation_id)
        if inv is None or inv["status"] not in ("queued", "running") or \
                not (self.lease_free(inv) or (owner_id is not None and inv["owner_id"] == owner_id)):
            return False
        await self.append_event(investigation_id, "interrupted", {"message": message})
        inv.update(status="interrupted", error=message, owner_id=None, heartbeat_at=None)
        return True
