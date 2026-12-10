"""Ingest: fetch the failed run, find the failed step of each failed job, and extract
a redacted error excerpt plus the failing test ids. Every step appends an event.

Terminal events are appended BEFORE the terminal status is set. The SSE endpoint
reads the status before the events, so once it sees a terminal status it is
guaranteed to also see the last event.
"""

import asyncio
import logging
import uuid

from app.config import ConfigError, get_settings
from app.db import repo
from app.github.client import GitHubClient, GitHubError, parse_run_url
from app.github.log_extract import extract_error_excerpt, parse_pytest_results, redact, scope_to_step
from app.github.models import Job, Step

log = logging.getLogger(__name__)

FAILED_CONCLUSIONS = {"failure", "timed_out"}
EXCERPT_MAX_LINES = 200


class IngestError(Exception):
    """A readable reason the ingest could not continue."""


def first_failed_step(job: Job) -> Step | None:
    failed = [s for s in job.steps if s.conclusion in FAILED_CONCLUSIONS]
    return min(failed, key=lambda s: s.number) if failed else None


async def run_ingest(investigation_id: uuid.UUID) -> None:
    try:
        await _ingest(investigation_id)
    except asyncio.CancelledError:  # server shutting down
        await _finish_quietly(investigation_id, "interrupted", "error",
                              "The server stopped before the investigation finished.")
        raise
    except _EXPECTED_ERRORS as exc:
        log.warning("ingest %s failed: %s", investigation_id, _readable(exc))
        await _finish_quietly(investigation_id, "failed", "error", _readable(exc))
    except Exception as exc:
        log.exception("ingest %s failed", investigation_id)
        await _finish_quietly(investigation_id, "failed", "error", _readable(exc))


async def _ingest(investigation_id: uuid.UUID) -> None:
    inv = await repo.get_investigation(investigation_id)
    if inv is None:
        raise IngestError("Investigation not found.")
    owner, repo_name, run_id, job_id = parse_run_url(inv["run_url"])
    settings = get_settings("GITHUB_READ_TOKEN", "DEMO_REPO")

    # 1. started
    await repo.set_status(investigation_id, "running")
    await repo.append_event(investigation_id, "started",
                            {"run_url": inv["run_url"], "owner": owner, "repo": repo_name,
                             "run_id": run_id, "mode": inv["mode"]})

    async with GitHubClient(settings) as gh:
        # 2. run summary
        run = await gh.get_run(owner, repo_name, run_id)
        await repo.append_event(investigation_id, "run_summary", {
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
        })

        # 3. failed jobs and their first failed step (latest attempt)
        jobs = await gh.list_jobs(owner, repo_name, run_id)
        if job_id is not None:
            jobs = [j for j in jobs if j.id == job_id]
            if not jobs:
                raise IngestError(f"Job {job_id} is not part of the latest attempt of run {run_id}.")
        failed_jobs = [j for j in jobs if j.conclusion in FAILED_CONCLUSIONS]

        all_failing: list[str] = []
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
            log_text = await gh.get_job_logs(owner, repo_name, job.id)
            started = step.started_at if step else None
            completed = step.completed_at if step else None
            scoped = started is not None or completed is not None
            step_lines = scope_to_step(log_text, started, completed)
            if scoped and not step_lines:  # clock mismatch: better the whole log than nothing
                step_lines = scope_to_step(log_text, None, None)
                scoped = False
            excerpt = extract_error_excerpt(step_lines, max_lines=EXCERPT_MAX_LINES)
            results = parse_pytest_results(step_lines)
            failing = [r["test_id"] for r in results if r["outcome"] in ("FAILED", "ERROR")]
            failing = list(dict.fromkeys(redact(t) for t in failing))
            all_failing.extend(t for t in failing if t not in all_failing)
            await repo.append_event(investigation_id, "log_excerpt", {
                "job_id": job.id,
                "job_name": job.name,
                "step_name": step.name if step else None,
                "scoped_to_step": scoped,
                "lines": [redact(line) for line in excerpt.lines],
                "truncated": excerpt.truncated,
                "failing_tests": failing,
            })

    # 5. done (event first, then status: see module docstring)
    await repo.append_event(investigation_id, "ingest_done", {
        "failed_jobs": len(failed_jobs),
        "failing_tests": all_failing,
    })
    await repo.set_status(investigation_id, "completed")


async def _finish_quietly(investigation_id: uuid.UUID, status: str, event_type: str, message: str) -> None:
    """Record the end state; never raise (the DB itself may be the problem)."""
    try:
        await repo.append_event(investigation_id, event_type, {"message": message})
        await repo.set_status(investigation_id, status, error=message)
    except Exception:
        log.exception("could not record %s for investigation %s", status, investigation_id)


_EXPECTED_ERRORS = (GitHubError, ConfigError, IngestError, ValueError)


def _readable(exc: Exception) -> str:
    """A short message for the UI. Unknown exceptions show only their type, never their text."""
    if isinstance(exc, _EXPECTED_ERRORS):
        return redact(str(exc))
    return f"Internal error ({type(exc).__name__}). See the server log."
