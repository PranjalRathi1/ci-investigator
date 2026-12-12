"""get_test_history: one test's outcome across recent runs, every attempt included.

GitHub's workflow-runs list shows only each run's LATEST attempt. A run that
failed on attempt 1 and passed on a rerun looks green, which hides exactly the
flaky evidence we need. So for every run with run_attempt > 1 the earlier
attempts are fetched too (GET .../runs/{id}/attempts/{n} and its jobs).

Outcome of the test in one attempt, from its jobs:
- a successful job counts as "passed" (no log download);
- a failed job's log IS downloaded (cached by job id) and read: FAILED/ERROR ->
  "failed", PASSED -> "passed", other tests listed but not this one -> "not_run",
  pytest ran but lists no passing tests -> "unknown", no pytest output -> "not_run";
- cancelled/skipped jobs -> "not_run".
Once some job's log has shown the test, only jobs with those names (job names
carry the matrix values) count for "passed": a green lint job says nothing about it.

For every commit where the test failed (its per-commit observation), the Python
files changed since the previous attempt where it passed are listed
(changes_before_failures). The evidence gate calls a failure "explained" when one
of them is the test file or a file the test imports.
"""

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from app.github.client import GitHubError
from app.github.log_extract import extract_test_section, has_pytest_output, parse_pytest_results, step_log_lines
from app.github.models import Job, WorkflowRun
from app.mcp_server.log_cache import LogCache
from app.mcp_server.output import make_result
from app.mcp_server.schemas import TestHistoryInput
from app.mcp_server.tools import run_info, workflow_runs_before
from app.pipeline.ingest import FAILED_CONCLUSIONS, first_failed_step

CONCURRENCY = 4
MAX_FAILURE_LINES = 15
COMPARE_FILE_CAP = 300  # GitHub's compare lists at most 300 files
MAX_FAILURES_COMPARED = 10  # one compare per failed commit, newest first
MAX_CHANGED_PY_FILES = 25   # per failure
_NOT_RUN_CONCLUSIONS = {"cancelled", "skipped"}
_PASSED_OUTCOMES = {"PASSED", "XPASS", "XFAIL"}  # xfail: the test ran and behaved as expected


@dataclass
class JobEvidence:
    outcome: str                # passed | failed | not_run | unknown
    test_seen: bool             # the log mentions this test's outcome
    failure_line: str | None = None


@dataclass
class Attempt:
    run: WorkflowRun            # the run as listed (latest attempt); created_at/event are per run
    number: int
    sha: str
    conclusion: str | None
    jobs: list[Job]
    evidence: dict[int, JobEvidence] = field(default_factory=dict)   # failed jobs only
    outcome: str = "unknown"
    deciding_jobs: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.run.id}#{self.number}"


def evidence_from_log(log_text: str, job: Job, test_id: str) -> JobEvidence:
    step = first_failed_step(job)
    lines, _ = step_log_lines(log_text, step.started_at if step else None, step.completed_at if step else None)
    if not has_pytest_output(lines):
        # The failed step ran no tests (e.g. a later upload step failed): the job's
        # earlier steps may have. Outcome lines are unambiguous, so read the whole log.
        lines, _ = step_log_lines(log_text, None, None)
    results = parse_pytest_results(lines)
    outcomes = {r["outcome"] for r in results if r["test_id"] == test_id}
    if outcomes & {"FAILED", "ERROR"}:
        summary = extract_test_section(lines, test_id).summary
        return JobEvidence("failed", True, summary[0] if summary else None)
    if outcomes & _PASSED_OUTCOMES:
        return JobEvidence("passed", True)
    if "SKIPPED" in outcomes:
        return JobEvidence("not_run", True)
    if any(r["outcome"] == "PASSED" for r in results):
        return JobEvidence("not_run", False)   # -rA lists passing tests, and not this one
    if has_pytest_output(lines):
        return JobEvidence("unknown", False)   # pytest ran but passing tests are not listed
    return JobEvidence("not_run", False)       # failed before tests ran


async def _load_attempts(gh, args: TestHistoryInput, runs: list[WorkflowRun], cache: LogCache) -> list[Attempt]:
    gate = asyncio.Semaphore(CONCURRENCY)

    async def load(run: WorkflowRun, number: int) -> Attempt:
        async with gate:
            if number == run.run_attempt:
                conclusion, sha = run.conclusion, run.head_sha
            else:
                earlier = await gh.get_run_attempt(args.owner, args.repo, run.id, number)
                conclusion, sha = earlier.conclusion, earlier.head_sha
            jobs = await gh.list_jobs(args.owner, args.repo, run.id, attempt=number)
            attempt = Attempt(run, number, sha, conclusion, jobs)
            for job in jobs:
                if job.conclusion in FAILED_CONCLUSIONS:  # logs only for failures
                    log_text = await cache.get(gh, args.owner, args.repo, job.id)
                    attempt.evidence[job.id] = evidence_from_log(log_text, job, args.test_id)
            return attempt

    tasks = [load(run, n) for run in runs for n in range(run.run_attempt, 0, -1)]
    return list(await asyncio.gather(*tasks))  # newest run first, latest attempt first


def decide(attempt: Attempt, known_jobs: set[str]) -> None:
    """Set attempt.outcome and deciding_jobs. Priority: failed > passed > unknown > not_run."""
    relevant: dict[str, list[str]] = defaultdict(list)
    fallback: list[str] = []   # successful jobs not known to run this test
    for job in attempt.jobs:
        if job.id in attempt.evidence:
            relevant[attempt.evidence[job.id].outcome].append(job.name)
            continue
        is_relevant = not known_jobs or job.name in known_jobs
        if job.conclusion == "success":
            (relevant["passed"] if is_relevant else fallback).append(job.name)
        elif is_relevant:
            outcome = "not_run" if job.conclusion in _NOT_RUN_CONCLUSIONS else "unknown"
            relevant[outcome].append(job.name)
    for outcome in ("failed", "passed", "unknown", "not_run"):
        if relevant[outcome]:
            attempt.outcome, attempt.deciding_jobs = outcome, sorted(set(relevant[outcome]))
            return
    if fallback:  # only jobs that never showed this test, all green
        attempt.outcome, attempt.deciding_jobs = "passed", sorted(set(fallback))
    else:
        attempt.outcome, attempt.deciding_jobs = "unknown", []


def first_per_sha(attempts: list[Attempt]) -> dict[str, Attempt]:
    """One observation per sha: the first attempt of the earliest run on that sha."""
    first: dict[str, Attempt] = {}
    for a in attempts:
        current = first.get(a.sha)
        if current is None or (a.run.created_at, a.number) < (current.run.created_at, current.number):
            first[a.sha] = a
    return first


def per_commit_failure_rate(attempts: list[Attempt]) -> dict:
    """One observation per sha: the first attempt of the earliest run on that sha."""
    first = first_per_sha(attempts)
    passed = [a for a in first.values() if a.outcome == "passed"]
    failed = [a for a in first.values() if a.outcome == "failed"]
    counted = len(passed) + len(failed)
    return {
        "commits_observed": len(first),
        "commits_counted": counted,
        "commits_failed": len(failed),
        "commits_passed": len(passed),
        "commits_excluded_not_run_or_unknown": len(first) - counted,
        "failure_rate": round(len(failed) / counted, 3) if counted else None,
        "failed_shas": [a.sha for a in sorted(failed, key=lambda a: a.run.created_at, reverse=True)],
    }


def same_sha_pass_and_fail(attempts: list[Attempt]) -> list[dict]:
    by_sha: dict[str, list[Attempt]] = defaultdict(list)
    for a in attempts:
        by_sha[a.sha].append(a)
    out = []
    for sha, group in by_sha.items():
        passed = [a for a in group if a.outcome == "passed"]
        failed = [a for a in group if a.outcome == "failed"]
        if not passed or not failed:
            continue
        common = sorted({name for f in failed for p in passed for name in set(f.deciding_jobs) & set(p.deciding_jobs)})
        out.append({
            "sha": sha,
            "passed_attempts": [a.label for a in passed],
            "failed_attempts": [a.label for a in failed],
            # Same workflow by construction; comparable when a failing and a passing
            # attempt share a job name (job names include the matrix values).
            "comparable": bool(common),
            "same_job_names": common,
        })
    return out


async def changes_before_failures(gh, args: TestHistoryInput, attempts: list[Attempt]) -> list[dict]:
    """For each commit where the test failed (newest first): the Python files changed between the
    previous attempt where this test passed and the failing commit.

    ``changed_py_files`` is None when it could not be compared (no earlier pass in the window, the
    compare limit, a GitHub error). ``complete`` is False when the list is capped (ours or GitHub's).
    """
    ordered = sorted(attempts, key=lambda a: (a.run.created_at, a.run.id, a.number))  # oldest first
    position = {id(a): i for i, a in enumerate(ordered)}
    failed = sorted((a for a in first_per_sha(attempts).values() if a.outcome == "failed"),
                    key=lambda a: (a.run.created_at, a.run.id, a.number), reverse=True)
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(index: int, a: Attempt) -> dict:
        prev = next((p for p in reversed(ordered[:position[id(a)]]) if p.outcome == "passed"), None)
        entry: dict[str, Any] = {
            "sha": a.sha, "run_id": a.run.id, "attempt": a.number,
            "previous_pass": None if prev is None else {"run_id": prev.run.id, "attempt": prev.number,
                                                        "sha": prev.sha},
            "changed_py_files": None, "changed_py_files_total": None, "complete": False,
        }
        if prev is None:
            entry["note"] = "no earlier attempt in the window where this test passed"
            return entry
        if index >= MAX_FAILURES_COMPARED:
            entry["note"] = f"not compared: only the {MAX_FAILURES_COMPARED} most recent failures are"
            return entry
        if prev.sha == a.sha:
            entry.update(changed_py_files=[], changed_py_files_total=0, complete=True)
            return entry
        try:
            async with gate:
                cmp = await gh.compare_commits(args.owner, args.repo, prev.sha, a.sha)
        except GitHubError as exc:
            entry["note"] = f"compare failed: {exc}"
            return entry
        py = sorted({f.filename for f in cmp.files if f.filename.endswith(".py")})
        entry.update(changed_py_files=py[:MAX_CHANGED_PY_FILES], changed_py_files_total=len(py),
                     complete=len(py) <= MAX_CHANGED_PY_FILES and len(cmp.files) < COMPARE_FILE_CAP)
        return entry

    return list(await asyncio.gather(*(one(i, a) for i, a in enumerate(failed))))


async def file_change_in_window(gh, args: TestHistoryInput, base_sha: str, head_sha: str) -> dict:
    path = args.test_id.partition("::")[0]
    info: dict[str, Any] = {"path": path, "base_sha": base_sha, "head_sha": head_sha}
    if base_sha == head_sha:
        return {**info, "changed": False, "note": "the window covers a single commit"}
    try:
        cmp = await gh.compare_commits(args.owner, args.repo, base_sha, head_sha)
    except GitHubError as exc:
        return {**info, "changed": None, "note": f"compare failed: {exc}"}
    match = next((f for f in cmp.files if f.filename == path), None)
    if match is not None:
        return {**info, "changed": True, "status": match.status, "additions": match.additions,
                "deletions": match.deletions}
    if len(cmp.files) >= COMPARE_FILE_CAP:
        return {**info, "changed": None, "note": f"compare lists only {COMPARE_FILE_CAP} files; not among them"}
    return {**info, "changed": False}


async def get_test_history(gh, args: TestHistoryInput, cache: LogCache) -> dict:
    run = await gh.get_run(args.owner, args.repo, args.run_id)
    earlier = await workflow_runs_before(gh, args.owner, args.repo, run)
    runs = [run] + earlier[: args.limit - 1]   # newest first, this run included
    downloads_before = cache.downloads

    attempts = await _load_attempts(gh, args, runs, cache)
    known_jobs = {
        job.name for a in attempts for job in a.jobs
        if job.id in a.evidence and a.evidence[job.id].test_seen
    }
    for a in attempts:
        decide(a, known_jobs)

    counts: dict[str, int] = defaultdict(int)
    for a in attempts:
        counts[a.outcome] += 1
    failure_lines = [
        {"run_id": a.run.id, "attempt": a.number, "job": job.name, "line": ev.failure_line}
        for a in attempts for job in a.jobs
        if (ev := a.evidence.get(job.id)) and ev.outcome == "failed" and ev.failure_line
    ][:MAX_FAILURE_LINES]

    data = {
        "run": run_info(run),
        "test_id": args.test_id,
        "window": {
            "runs": len(runs),
            "attempts": len(attempts),
            "runs_with_reruns": sum(r.run_attempt > 1 for r in runs),
            "newest_sha": run.head_sha,
            "oldest_sha": runs[-1].head_sha,
            "logs_downloaded": cache.downloads - downloads_before,
        },
        "outcome_counts": dict(counts),
        "jobs_known_to_run_test": sorted(known_jobs),
        "per_commit": per_commit_failure_rate(attempts),
        "same_sha_pass_and_fail": same_sha_pass_and_fail(attempts),
        "test_file_change_in_window": await file_change_in_window(gh, args, runs[-1].head_sha, run.head_sha),
        "changes_before_failures": await changes_before_failures(gh, args, attempts),
        # Newest first; if the output limit bites, the oldest attempts are dropped from this list only.
        "attempts": [
            {"run_id": a.run.id, "attempt": a.number, "sha": a.sha, "created_at": a.run.created_at.isoformat(),
             "event": a.run.event, "conclusion": a.conclusion, "outcome": a.outcome, "jobs": a.deciding_jobs}
            for a in attempts
        ],
    }
    return make_result(data, {"failure_lines": failure_lines})
