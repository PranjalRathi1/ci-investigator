"""Level-1 cache: whole investigation results. Never pay twice for the same answer.

Key = owner/repo + run_id + run_attempt + the newest completed run id of the same workflow and branch
(a new run changes the test history, so it invalidates the key) + OPENAI_MODEL + AGENT_VERSION.
Computing it costs two cheap GitHub calls and no LLM call.

A gated diagnosis younger than 24 h is replayed: the new investigation gets a "cache_hit" event and copies
of the cached DIAGNOSIS events (up to its "diagnosis_report"), instantly. Actions, approvals and verification
are never replayed: the action stage then runs fresh from the stored snapshot. Failed, stopped and
budget-limited diagnoses are never stored.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any

from app.db import repo

log = logging.getLogger(__name__)

CACHE_MAX_AGE_SECONDS = 24 * 3600


async def compute_cache_key(github_factory: Callable[[], AbstractAsyncContextManager[Any]], owner: str,
                            repo_name: str, run_id: int, job_id: int | None, model: str,
                            agent_version: str) -> tuple[str, dict] | None:
    """(key, its parts), or None when the run cannot be cached (still running, or GitHub failed)."""
    try:
        async with github_factory() as gh:
            run = await gh.get_run(owner, repo_name, run_id)
            if run.status != "completed":
                return None
            newest = await gh.list_workflow_runs(owner, repo_name, run.workflow_id, run.head_branch, per_page=1)
    except Exception as exc:  # the investigation itself will report the problem
        log.info("no cache key for %s/%s run %s: %s", owner, repo_name, run_id, type(exc).__name__)
        return None
    parts = {
        "repo": f"{owner}/{repo_name}".lower(),
        "run_id": run_id,
        "job_id": job_id,  # a URL that names one job investigates only that job
        "run_attempt": run.run_attempt,
        "newest_completed_run_id": newest[0].id if newest else None,
        "model": model,
        "agent_version": agent_version,
    }
    digest = hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()
    return digest, parts


DIAGNOSIS_END = "diagnosis_report"


def _replayed(event_type: str, payload: dict, source_id: uuid.UUID) -> dict:
    if event_type not in ("report", DIAGNOSIS_END):
        return payload
    usage = dict(payload.get("usage") or {})
    zero = {k: 0 for k in ("llm_calls", "tool_calls", "verifier_tool_calls", "input_tokens",
                           "cached_input_tokens", "output_tokens")}
    return {**payload, "cached_from_investigation_id": str(source_id), "original_usage": usage,
            "usage": {**usage, **zero, "estimated_cost_usd": 0.0 if usage.get("estimated_cost_usd") is not None
                      else None}}


async def replay(target_id: uuid.UUID, source_id: uuid.UUID, cached_at: datetime) -> int:
    """Give ``target_id`` a cache_hit event plus the source's diagnosis events (up to and including its
    diagnosis_report; nothing of its action stage). Returns the number of events written."""
    events = await repo.list_events(source_id)
    end = next((i for i, e in enumerate(events) if e["type"] == DIAGNOSIS_END), len(events) - 1)
    copied = [("cache_hit", {"cached_from_investigation_id": str(source_id), "cached_at": cached_at.isoformat()})]
    copied += [(e["type"], _replayed(e["type"], e["payload"], source_id)) for e in events[:end + 1]]
    await repo.replay_events(source_id, target_id, copied)
    return len(copied)
