"""Level-2 cache: tool results, keyed by tool name + canonical JSON of the validated arguments.

Both callers go through cached_run_tool(): the MCP server (the agent's tool calls) and the
evidence gate (facts it fetches itself), so neither pays twice for the same GitHub data.

Policy (what may be cached, and for how long):
- get_failed_run_summary, compare_commits: a finished run never changes within one attempt, so the
  key also carries the run's current attempt (one cheap GET of the run). No expiry, except a
  compare_commits result that fell back to the default branch (that branch moves): 10 minutes. A run
  that is still in progress is not cached.
- get_log_excerpt: a job id belongs to one attempt, so its log is fixed once the job finished. No expiry.
- get_file_snippet: only at a full 40-character commit SHA (a branch name moves). No expiry.
- get_test_history: new runs change it, so 10 minutes.
Error results are never cached.
"""

import json
import logging
import re
from typing import Protocol

from pydantic import ValidationError

from app.db import repo
from app.mcp_server.log_cache import LogCache
from app.mcp_server.registry import TOOLS, GitHubFactory, run_tool

log = logging.getLogger(__name__)

# Bump when a tool's output format changes, so old cached results are ignored.
TOOL_OUTPUT_VERSION = "3"  # 2: get_test_history lists changes_before_failures; 3: compare fallback
HISTORY_TTL_SECONDS = 600
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_RUN_SCOPED = {"get_failed_run_summary", "compare_commits"}


class ToolCache(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def put(self, key: str, tool: str, result: str, ttl_seconds: int | None) -> None: ...


class DbToolCache:
    """The tool_cache table. A database problem never breaks a tool call: it just misses."""

    async def get(self, key: str) -> str | None:
        try:
            return await repo.tool_cache_get(key)
        except Exception:
            log.warning("tool cache read failed", exc_info=True)
            return None

    async def put(self, key: str, tool: str, result: str, ttl_seconds: int | None) -> None:
        try:
            await repo.tool_cache_put(key, tool, result, ttl_seconds)
        except Exception:
            log.warning("tool cache write failed", exc_info=True)


class MemoryToolCache:
    """In-process stand-in for tests and scripts. Records the TTL but never expires anything."""

    def __init__(self):
        self.entries: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key: str) -> str | None:
        return self.entries.get(key)

    async def put(self, key: str, tool: str, result: str, ttl_seconds: int | None) -> None:
        self.entries[key] = result
        self.ttls[key] = ttl_seconds


def canonical_args(name: str, raw_args: dict) -> dict | None:
    """The validated arguments as plain JSON values (owner/repo lowercased), or None if invalid."""
    spec = TOOLS.get(name)
    if spec is None:
        return None
    try:
        args = spec.input_model.model_validate(raw_args).model_dump(exclude_none=True)
    except ValidationError:
        return None
    args["owner"], args["repo"] = args["owner"].lower(), args["repo"].lower()
    return args


def call_key(name: str, raw_args: dict) -> str:
    """Identity of a call inside one investigation (used to refuse repeats)."""
    args = canonical_args(name, raw_args)
    return f"{name}:{json.dumps(args if args is not None else raw_args, sort_keys=True, default=str)}"


async def _policy(name: str, args: dict, github_factory: GitHubFactory) -> tuple[str, int | None] | None:
    """(key suffix, ttl seconds) if this call may be cached, else None."""
    if name in _RUN_SCOPED:
        try:
            async with github_factory() as gh:
                run = await gh.get_run(args["owner"], args["repo"], args["run_id"])
        except Exception:
            return None  # let run_tool report the error itself
        if run.status != "completed":
            return None
        return f"@attempt{run.run_attempt}", None
    if name == "get_log_excerpt":
        return "", None  # checked again on the result: the job must have finished
    if name == "get_file_snippet":
        return ("", None) if _FULL_SHA.match(args["ref"]) else None
    if name == "get_test_history":
        return "", HISTORY_TTL_SECONDS
    return None


def _cacheable_result(name: str, text: str) -> bool:
    if name != "get_log_excerpt":
        return True
    try:
        return json.loads(text)["data"].get("job_conclusion") is not None
    except (ValueError, KeyError, TypeError):
        return False


def _result_ttl(name: str, text: str, ttl: int | None) -> int | None:
    if name == "compare_commits" and '"default_branch_comparison"' in text:
        return HISTORY_TTL_SECONDS  # compared with the default branch, which moves
    return ttl


async def cached_run_tool(name: str, raw_args: dict, github_factory: GitHubFactory, log_cache: LogCache,
                          tool_cache: ToolCache | None) -> tuple[str, bool, bool]:
    """run_tool() through the cache. Returns (json_text, is_error, cache_hit). Never raises."""
    args = canonical_args(name, raw_args) if tool_cache is not None else None
    policy = await _policy(name, args, github_factory) if args is not None else None
    if policy is None:
        text, is_error = await run_tool(name, raw_args, github_factory, log_cache)
        return text, is_error, False

    suffix, ttl = policy
    key = f"v{TOOL_OUTPUT_VERSION}:{name}:{json.dumps(args, sort_keys=True)}{suffix}"
    cached = await tool_cache.get(key)
    if cached is not None:
        return cached, False, True
    text, is_error = await run_tool(name, raw_args, github_factory, log_cache)
    if not is_error and _cacheable_result(name, text):
        await tool_cache.put(key, name, text, _result_ttl(name, text, ttl))
    return text, is_error, False
