"""Executing an approved action on GitHub (demo repo only: the client's write guard enforces it) and reading
the REAL CI result. Plain code, never an LLM tool. Every step is idempotent, so a resumed run can repeat it:

- fix_pr: the branch ci-fix/<investigation id[:8]>-<attempt> and its open draft PR are reused if they exist;
  a file already patched on that branch is not committed again. Before anything is pushed, the approved
  edits are applied again to the target branch's head: if they no longer apply, or would give a different
  diff than the one approved, nothing is pushed.
- rerun_failed_jobs: the run's attempt is saved before triggering; if GitHub already shows a later attempt,
  the re-run is not triggered again.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.actions.fix import apply_edits, unified_diff
from app.github.client import GitHubError, GitHubNotFound
from app.github.log_extract import extract_test_section, parse_pytest_results, redact, step_log_lines
from app.github.models import WorkflowRun
from app.pipeline.ingest import FAILED_CONCLUSIONS, first_failed_step

log = logging.getLogger(__name__)

BRANCH_MOVED = "branch changed since the investigation; the patch doesn't apply"
SECTION_MAX_LINES = 40
_OUTCOMES = {"FAILED": "failed", "ERROR": "failed", "PASSED": "passed", "XPASS": "passed", "XFAIL": "passed",
             "SKIPPED": "skipped"}


class PatchDoesNotApply(Exception):
    """The approved patch can't be pushed as approved. Nothing was pushed."""


def fix_branch_name(investigation_id: str, attempt: int) -> str:
    return f"ci-fix/{investigation_id[:8]}-{attempt}"


async def execute_fix_pr(gh: Any, *, owner: str, repo: str, base_branch: str, branch: str, edits: list[dict],
                         approved_diff: str, title: str, body: str, message: str) -> dict:
    head = await gh.get_ref(owner, repo, base_branch)
    if head is None:
        raise PatchDoesNotApply(f"the branch {base_branch} no longer exists")
    paths = list(dict.fromkeys(e["path"] for e in edits))
    try:
        current = {p: await gh.get_file(owner, repo, p, head.sha) for p in paths}
    except GitHubNotFound:
        raise PatchDoesNotApply(BRANCH_MOVED) from None
    patched, problems = apply_edits({p: f.text for p, f in current.items()}, edits)
    if problems:
        raise PatchDoesNotApply(BRANCH_MOVED)
    diff = "".join(unified_diff(p, current[p].text, patched[p]) for p in paths if patched[p] != current[p].text)
    if diff != approved_diff:
        raise PatchDoesNotApply(f"{BRANCH_MOVED} as approved (the diff would differ)")

    await gh.create_branch(owner, repo, branch, head.sha)  # returns the branch if it already exists
    commits = []
    for path in paths:
        if patched[path] == current[path].text:
            continue
        on_branch = await gh.get_file(owner, repo, path, branch)
        if on_branch.text == patched[path]:
            continue  # committed before (a resumed run)
        if on_branch.text != current[path].text:
            raise PatchDoesNotApply(f"the branch {branch} already exists with other changes to {path}")
        update = await gh.update_file(owner, repo, path, patched[path], on_branch.sha, branch, message)
        commits.append(update.commit_sha)
    pr = await gh.create_draft_pr(owner, repo, branch, base_branch, title, body)  # reused if already open
    fix_head = await gh.get_ref(owner, repo, branch)
    return {"branch": branch, "base_branch": base_branch, "base_sha": head.sha, "head_sha": fix_head.sha,
            "pr_url": pr.html_url, "pr_number": pr.number, "commits": commits, "reused": not commits}


async def execute_rerun(gh: Any, *, owner: str, repo: str, run_id: int, saved_attempt: int) -> dict:
    run = await gh.get_run(owner, repo, run_id)
    triggered = run.run_attempt <= saved_attempt
    if triggered:
        await gh.rerun_failed_jobs(owner, repo, run_id)
    return {"run_id": run_id, "run_url": run.html_url, "saved_attempt": saved_attempt,
            "expected_attempt": saved_attempt + 1, "triggered": triggered}


# ---------------------------------------------------------------- waiting for CI

RunLookup = Callable[[], Awaitable[WorkflowRun | None]]


def pr_run_lookup(gh_factory: Callable[[], Any], owner: str, repo: str, head_sha: str,
                  workflow_id: int | None) -> RunLookup:
    """The workflow run for the fix branch's head commit (None until GitHub has started it)."""
    async def lookup() -> WorkflowRun | None:
        async with gh_factory() as gh:
            runs = await gh.list_runs_for_sha(owner, repo, head_sha)
        same = [r for r in runs if workflow_id is None or r.workflow_id == workflow_id]
        return (same or [None])[0]
    return lookup


def rerun_lookup(gh_factory: Callable[[], Any], owner: str, repo: str, run_id: int, attempt: int) -> RunLookup:
    """The expected new attempt of a re-run run (None until GitHub shows it)."""
    async def lookup() -> WorkflowRun | None:
        async with gh_factory() as gh:
            run = await gh.get_run(owner, repo, run_id)
            if run.run_attempt < attempt:
                return None
            return run if run.run_attempt == attempt else await gh.get_run_attempt(owner, repo, run_id, attempt)
    return lookup


async def wait_for_run(lookup: RunLookup, on_change: Callable[[WorkflowRun | None], Awaitable[None]],
                       sleep: Callable[[float], Awaitable[None]], poll_seconds: float,
                       timeout_seconds: float) -> WorkflowRun | None:
    """Poll until the run completes (returned) or the timeout passes (None). ``on_change`` gets every new
    (status, conclusion), starting with None while the run doesn't exist yet. A GitHub error is a missed poll."""
    unseen = object()
    elapsed, last, last_run = 0.0, unseen, None
    while True:
        try:
            run = await lookup()
        except GitHubError as exc:
            log.warning("CI poll failed: %s", type(exc).__name__)
            run = last_run
        state = (run.status, run.conclusion) if run else None
        if state != last:
            await on_change(run)
            last = state
        last_run = run
        if run is not None and run.status == "completed":
            return run
        if elapsed >= timeout_seconds:
            return None
        await sleep(poll_seconds)
        elapsed += poll_seconds


async def read_outcomes(gh: Any, owner: str, repo: str, run: WorkflowRun) -> dict:
    """Per-test outcomes of a completed run (its attempt), read from each job's step-scoped log with
    parse_pytest_results. {per_test: {id: passed|failed|skipped}, failed_jobs_without_tests, sections}."""
    jobs = await gh.list_jobs(owner, repo, run.id, run.run_attempt)
    per_test: dict[str, str] = {}
    sections: dict[str, list[str]] = {}
    without_tests: list[str] = []
    for job in jobs:
        failed = job.conclusion in FAILED_CONCLUSIONS
        if job.conclusion not in ("success", *FAILED_CONCLUSIONS):
            continue
        step = first_failed_step(job)
        try:
            text = await gh.get_job_logs(owner, repo, job.id)
        except GitHubError:
            if failed:
                without_tests.append(f"{job.name} (log unavailable)")
            continue
        lines, _ = step_log_lines(text, step.started_at if step else None, step.completed_at if step else None)
        failed_here = False
        for result in parse_pytest_results(lines):
            outcome = _OUTCOMES.get(result["outcome"])
            test = redact(result["test_id"])
            if outcome is None or per_test.get(test) == "failed":
                continue  # a failure in any job wins
            per_test[test] = outcome
            if outcome == "failed":
                failed_here = True
                section = extract_test_section(lines, test)
                sections[test] = (section.block or section.summary)[:SECTION_MAX_LINES]
        if failed and not failed_here:
            without_tests.append(f"{job.name}: {step.name if step else 'no failed step'}")
    return {"per_test": per_test, "failed_jobs_without_tests": without_tests, "sections": sections}
