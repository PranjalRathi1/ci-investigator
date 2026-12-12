"""The tool registry and run_tool(): validate, run, map errors, serialize.

run_tool() never raises: invalid input, GitHub errors and crashes all become an
error result (JSON), never a traceback. The MCP server and the unit tests both
call it.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app.config import ConfigError
from app.github.client import GitHubError, GitHubNotFound, GitHubPermissionDenied, GitHubRateLimited
from app.mcp_server.history import get_test_history
from app.mcp_server.log_cache import LogCache
from app.mcp_server.output import error_result, finalize, validation_error_result
from app.mcp_server.schemas import (
    CompareInput,
    FileSnippetInput,
    LogExcerptInput,
    RunSummaryInput,
    TestHistoryInput,
)
from app.mcp_server.tools import (
    ToolFailure,
    compare_commits,
    get_failed_run_summary,
    get_file_snippet,
    get_log_excerpt,
)

log = logging.getLogger(__name__)

GitHubFactory = Callable[[], AbstractAsyncContextManager[Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    input_model: type[BaseModel]
    impl: Callable[[Any, Any, LogCache], Awaitable[dict]]
    description: str


TOOLS: dict[str, ToolSpec] = {spec.name: spec for spec in [
    ToolSpec("get_failed_run_summary", RunSummaryInput, get_failed_run_summary,
             "Summarize a failed GitHub Actions run: branch, event, head sha, attempt, workflow, "
             "the failed jobs with their failed step, the failing pytest ids (from the step-scoped "
             "log), and whether each job failed before tests ran (setup/install)."),
    ToolSpec("get_log_excerpt", LogExcerptInput, get_log_excerpt,
             "Error excerpt of one job's failed step. With test_id, only that test's failure "
             "section plus its short-summary line."),
    ToolSpec("compare_commits", CompareInput, compare_commits,
             "Find the last green run of the same workflow and branch before this run, then list "
             "the commits and changed files (patches capped at 80 lines each) between them, and how "
             "many red runs were skipped."),
    ToolSpec("get_file_snippet", FileSnippetInput, get_file_snippet,
             "Numbered lines of a file at a ref (max 150). With symbol (Python only), the whole "
             "function or class with its line numbers."),
    ToolSpec("get_test_history", TestHistoryInput, get_test_history,
             "Outcome of one test in the last N completed runs of the same workflow and branch, "
             "every attempt included, with per-commit failure rate, commits where it both passed "
             "and failed, whether the test file changed in that window, and for each commit where it "
             "failed the Python files changed since it last passed."),
]}


def _github_error(exc: GitHubError) -> dict:
    if isinstance(exc, GitHubNotFound):
        code = "not_found"
    elif isinstance(exc, GitHubRateLimited):
        code = "rate_limited"
    elif isinstance(exc, GitHubPermissionDenied):
        code = "permission_denied"
    else:
        code = "github_error"
    return error_result(code, str(exc))


async def run_tool(name: str, raw_args: dict, github_factory: GitHubFactory, cache: LogCache) -> tuple[str, bool]:
    """Validate, run and serialize one tool call. Returns (json_text, is_error). Never raises."""
    spec = TOOLS.get(name)
    if spec is None:
        return finalize(error_result("unknown_tool", f"No tool named {name!r}.")), True
    try:
        args = spec.input_model.model_validate(raw_args)
    except ValidationError as exc:
        return finalize(validation_error_result(exc)), True
    try:
        async with github_factory() as gh:
            result = await spec.impl(gh, args, cache)
    except ToolFailure as exc:
        result = error_result(exc.code, str(exc))
    except GitHubError as exc:
        result = _github_error(exc)
    except ConfigError as exc:
        result = error_result("config_error", str(exc))
    except Exception as exc:  # never a traceback to the caller
        log.exception("tool %s failed", name)
        result = error_result("internal_error", f"Internal error ({type(exc).__name__}). See the server log.")
    return finalize(result), "error" in result
