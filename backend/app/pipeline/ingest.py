"""Ingest: fetch the failed run, find the failed step of each failed job, and extract
a redacted error excerpt plus the failing test ids. Every step appends an event.
The agent graph's first node calls ingest_run() and keeps the returned facts in its state.

run_guarded() wraps a whole investigation: it records stopped / interrupted / failed,
so nothing is ever left on 'running'.

Terminal events are appended BEFORE the terminal status is set. The SSE endpoint
reads the status before the events, so once it sees a terminal status it is
guaranteed to also see the last event.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from app.agent import lease
from app.config import ConfigError, get_settings
from app.db import repo
from app.github.client import GitHubClient, GitHubError, parse_run_url
from app.github.log_extract import (
    extract_error_excerpt,
    has_pytest_output,
    parse_pytest_results,
    redact,
    step_log_lines,
)
from app.github.models import Job, Step

log = logging.getLogger(__name__)

FAILED_CONCLUSIONS = {"failure", "timed_out"}
EXCERPT_MAX_LINES = 200


STOPPED_MESSAGE = "Stopped by the user."
INTERRUPTED_MESSAGE = "The server stopped before the investigation finished."

# Investigations whose task is being cancelled because the user pressed Stop (as
# opposed to a server shutdown). Set by request_stop() just before task.cancel().
_stop_requested: set[uuid.UUID] = set()


class ReadableError(Exception):
    """An expected failure whose message is safe and useful to show in the UI."""


class IngestError(ReadableError):
    """A readable reason the ingest could not continue."""


def request_stop(investigation_id: uuid.UUID) -> None:
    """Mark the next cancellation of this investigation's task as a user Stop."""
    _stop_requested.add(investigation_id)


def clear_stop_request(investigation_id: uuid.UUID) -> None:
    """Forget a Stop request. Needed when the task was cancelled before it started,
    because then run_guarded never runs and cannot clear the mark itself."""
    _stop_requested.discard(investigation_id)


def first_failed_step(job: Job) -> Step | None:
    failed = [s for s in job.steps if s.conclusion in FAILED_CONCLUSIONS]
    return min(failed, key=lambda s: s.number) if failed else None


async def run_guarded(investigation_id: uuid.UUID, work: Callable[[], Awaitable[None]]) -> None:
    """Run one investigation's work; record how it ended if it did not complete normally."""
    try:
        await work()
    except asyncio.CancelledError:
        # Never leave the status on 'running': record why we stopped, then re-raise.
        if investigation_id in _stop_requested:
            await _finish_quietly(investigation_id, "stopped", "stopped", STOPPED_MESSAGE, error=None)
        else:  # server shutting down, or the lease was taken over by another process
            await _interrupt_quietly(investigation_id)
        raise
    except Exception as exc:
        cause = _unwrap(exc)
        if isinstance(cause, _EXPECTED_ERRORS):
            log.warning("investigation %s failed: %s", investigation_id, _readable(cause))
        else:
            log.exception("investigation %s failed", investigation_id)
        await _finish_quietly(investigation_id, "failed", "error", _readable(cause))
    finally:
        clear_stop_request(investigation_id)


def default_github() -> AbstractAsyncContextManager[GitHubClient]:
    return GitHubClient(get_settings("GITHUB_READ_TOKEN", "DEMO_REPO"))


async def ingest_run(investigation_id: uuid.UUID,
                     github_factory: Callable[[], AbstractAsyncContextManager[Any]] = default_github,
                     log_cache: Any = None) -> dict:
    """Emit started, run_summary, failed_step, log_excerpt and ingest_done; return the facts.

    With ``log_cache`` (the tools' LogCache) the job logs it downloads are kept there, so the agent's and the
    evidence gate's get_log_excerpt calls for the same job don't download them again.

    Sets the status to 'running' but never to a final status: the caller does that.
    """
    inv = await repo.get_investigation(investigation_id)
    if inv is None:
        raise IngestError("Investigation not found.")
    owner, repo_name, run_id, job_id = parse_run_url(inv["run_url"])

    # 1. started
    await repo.set_status(investigation_id, "running")
    await repo.append_event(investigation_id, "started",
                            {"run_url": inv["run_url"], "owner": owner, "repo": repo_name,
                             "run_id": run_id, "mode": inv["mode"]})

    async with github_factory() as gh:
        # 2. run summary
        run = await gh.get_run(owner, repo_name, run_id)
        run_facts = {
            "run_id": run.id,
            "name": run.name,
            "status": run.status,
            "conclusion": run.conclusion,
            "head_sha": run.head_sha,
            "head_branch": run.head_branch,
            "event": run.event,
            "run_attempt": run.run_attempt,
            "workflow_id": run.workflow_id,
            "created_at": run.created_at.isoformat(),
            "html_url": run.html_url,
            "commit_title": redact(run.commit_title),
        }
        await repo.append_event(investigation_id, "run_summary", run_facts)

        # 3. failed jobs and their first failed step (latest attempt)
        jobs = await gh.list_jobs(owner, repo_name, run_id)
        if job_id is not None:
            jobs = [j for j in jobs if j.id == job_id]
            if not jobs:
                raise IngestError(f"Job {job_id} is not part of the latest attempt of run {run_id}.")
        failed_jobs = [j for j in jobs if j.conclusion in FAILED_CONCLUSIONS]

        all_failing: list[str] = []
        job_facts: list[dict] = []
        for job in failed_jobs:
            step = first_failed_step(job)
            await repo.append_event(investigation_id, "failed_step", {
                "job_id": job.id,
                "job_name": job.name,
                "job_url": job.html_url,
                "step_name": step.name if step else None,
                "step_number": step.number if step else None,
            })

            # 4. log excerpt, scoped to the failed step by its time window
            log_text = (await log_cache.get(gh, owner, repo_name, job.id) if log_cache is not None
                        else await gh.get_job_logs(owner, repo_name, job.id))
            # Redacted, and whole-log fallback on a clock mismatch (see step_log_lines).
            step_lines, scoped = step_log_lines(log_text, step.started_at if step else None,
                                                step.completed_at if step else None)
            excerpt = extract_error_excerpt(step_lines, max_lines=EXCERPT_MAX_LINES)
            results = parse_pytest_results(step_lines)
            failing = [r["test_id"] for r in results if r["outcome"] in ("FAILED", "ERROR")]
            failing = list(dict.fromkeys(redact(t) for t in failing))
            all_failing.extend(t for t in failing if t not in all_failing)
            lines = [redact(line) for line in excerpt.lines]
            tests_ran = has_pytest_output(step_lines)
            await repo.append_event(investigation_id, "log_excerpt", {
                "job_id": job.id,
                "job_name": job.name,
                "step_name": step.name if step else None,
                "scoped_to_step": scoped,
                "lines": lines,
                "truncated": excerpt.truncated,
                "failing_tests": failing,
                "tests_ran": tests_ran,
            })
            job_facts.append({
                "job_id": job.id, "job_name": job.name, "job_url": job.html_url,
                "step_name": step.name if step else None, "step_number": step.number if step else None,
                "tests_ran": tests_ran, "failed_before_tests": None if step is None else not tests_ran,
                "failing_tests": failing, "excerpt_lines": lines,
            })

    # 5. done
    await repo.append_event(investigation_id, "ingest_done", {
        "failed_jobs": len(failed_jobs),
        "failing_tests": all_failing,
    })
    return {"owner": owner, "repo": repo_name, "run_id": run_id, "mode": inv["mode"],
            "run": run_facts, "jobs": job_facts, "failing_tests": all_failing}


_KEEP_MESSAGE = object()


async def _interrupt_quietly(investigation_id: uuid.UUID) -> None:
    """queued/running → 'interrupted' and the lease released, in one step, only while this process holds the
    lease (or nobody does): a process whose lease was taken over never overwrites the new owner's status.
    waiting_ci and awaiting_approval stay as they are: the next owner resumes the CI polling, and an approval
    has no running task."""
    try:
        await repo.mark_interrupted(investigation_id, INTERRUPTED_MESSAGE, owner_id=lease.OWNER_ID)
    except Exception:
        log.exception("could not record interrupted for investigation %s", investigation_id)


async def _finish_quietly(investigation_id: uuid.UUID, status: str, event_type: str, message: str,
                          error: str | None | object = _KEEP_MESSAGE) -> None:
    """Record the end state (event first, then status); never raise (the DB itself may be the problem).

    The investigation's ``error`` column gets ``message`` unless ``error`` is given.
    """
    try:
        await repo.append_event(investigation_id, event_type, {"message": message})
        await repo.set_status(investigation_id, status, error=message if error is _KEEP_MESSAGE else error)
    except Exception:
        log.exception("could not record %s for investigation %s", status, investigation_id)


_EXPECTED_ERRORS = (GitHubError, ConfigError, ReadableError, ValueError)


def _unwrap(exc: BaseException) -> BaseException:
    """The error that matters inside an ExceptionGroup (task groups, e.g. the MCP client session, wrap
    what was raised in their body): the first expected error, else the first leaf."""
    if not isinstance(exc, BaseExceptionGroup):
        return exc
    leaves = []
    stack = [exc]
    while stack:
        current = stack.pop(0)
        if isinstance(current, BaseExceptionGroup):
            stack[:0] = list(current.exceptions)
        else:
            leaves.append(current)
    return next((e for e in leaves if isinstance(e, _EXPECTED_ERRORS)), leaves[0] if leaves else exc)


def _readable(exc: BaseException) -> str:
    """A short message for the UI. Unknown exceptions show only their type, never their text."""
    if isinstance(exc, _EXPECTED_ERRORS):
        return redact(str(exc))
    return f"Internal error ({type(exc).__name__}). See the server log."
