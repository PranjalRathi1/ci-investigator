"""Prove that every GitHub call the investigator needs works, against one real failed run.

Run from backend/:
    python -m scripts.check_github <run_url> [--rerun] [--test-pr]
"""

import argparse
import asyncio
import sys
import time
from datetime import datetime, timezone

from app.config import ConfigError, get_settings
from app.github.client import (
    GitHubClient,
    GitHubError,
    GitHubNotFound,
    GitHubPermissionDenied,
    GitHubRateLimited,
    parse_run_url,
)
from app.github.models import WorkflowRun

LOG_TAIL_LINES = 40
HISTORY_SIZE = 30
SNIPPET_PATH = "shop/pricing.py"
SNIPPET_LINES = 30
POLL_INTERVAL_SECONDS = 10
POLL_TIMEOUT_SECONDS = 300
FAILED = {"failure", "timed_out"}


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def first_line(text: str | None) -> str:
    text = (text or "").strip()
    return text.splitlines()[0] if text else ""


async def run_checks(gh: GitHubClient, owner: str, repo: str, run_id: int, job_id: int | None) -> WorkflowRun:
    section("1. Run summary")
    run = await gh.get_run(owner, repo, run_id)
    print(f"  repo:        {owner}/{repo}")
    print(f"  run_id:      {run.id}  ({run.name})")
    print(f"  status:      {run.status}")
    print(f"  conclusion:  {run.conclusion}")
    print(f"  branch:      {run.head_branch}")
    print(f"  event:       {run.event}")
    print(f"  head_sha:    {run.head_sha}")
    print(f"  run_attempt: {run.run_attempt}")
    print(f"  html_url:    {run.html_url}")
    if run.conclusion != "failure":
        print(f"  note: this run's conclusion is {run.conclusion!r}, not 'failure'.")

    section("2. Failed jobs and steps (latest attempt)")
    jobs = await gh.list_jobs(owner, repo, run_id)
    if job_id is not None:
        jobs = [j for j in jobs if j.id == job_id]
        if not jobs:
            print(f"  job {job_id} is not in the latest attempt of this run.")
    failed_jobs = [j for j in jobs if j.conclusion in FAILED]
    if not failed_jobs:
        print("  no failed jobs.")
    for job in failed_jobs:
        print(f"  job {job.id}: {job.name} ({job.conclusion})")
        failed_steps = [s for s in job.steps if s.conclusion in FAILED]
        for step in failed_steps:
            print(f"    failed step #{step.number}: {step.name}")
        if not failed_steps:
            print("    (no failed step recorded)")

    section(f"3. Job log (last {LOG_TAIL_LINES} lines)")
    log_jobs = failed_jobs or jobs[:1]
    if not log_jobs:
        print("  no job to fetch a log for.")
    for job in log_jobs:
        lines = (await gh.get_job_logs(owner, repo, job.id)).splitlines()
        print(f"  job {job.id} ({job.name}): {len(lines)} lines")
        for line in lines[-LOG_TAIL_LINES:]:
            print(f"  | {line}")

    section(f"4. Last {HISTORY_SIZE} completed runs (same workflow, branch {run.head_branch})")
    runs = await gh.list_workflow_runs(owner, repo, run.workflow_id, run.head_branch, per_page=HISTORY_SIZE)
    for r in runs:
        marker = "   <-- this run" if r.id == run.id else ""
        print(f"  {r.id}  {r.head_sha[:7]}  {(r.conclusion or '-'):<12} {r.commit_title}{marker}")
    if not runs:
        print("  no completed runs.")

    section("5. Last green run before this one, and what changed since")
    last_green = next((r for r in runs if r.conclusion == "success" and r.created_at < run.created_at), None)
    if last_green is None:
        print(f"  no successful run before this one among the last {HISTORY_SIZE} completed runs.")
    else:
        print(f"  last green: run {last_green.id} at {last_green.head_sha[:7]} ({last_green.created_at:%Y-%m-%d %H:%M} UTC)")
        if last_green.head_sha == run.head_sha:
            print("  same commit as the failed run: no code changed between them.")
        cmp = await gh.compare_commits(owner, repo, last_green.head_sha, run.head_sha)
        print(f"  compare: {cmp.status}, {cmp.total_commits} commit(s), {len(cmp.files)} file(s) changed")
        print("  commits:")
        for c in cmp.commits:
            print(f"    {c.sha[:7]}  {c.author}: {c.title}")
        print("  files:")
        for f in cmp.files:
            print(f"    {f.status:<9} +{f.additions:<4} -{f.deletions:<4} {f.filename}")

    section(f"6. {SNIPPET_PATH} at {run.head_sha[:7]} (first {SNIPPET_LINES} lines)")
    try:
        content = await gh.get_file(owner, repo, SNIPPET_PATH, run.head_sha)
        print(f"  blob sha: {content.sha}")
        for number, line in enumerate(content.text.splitlines()[:SNIPPET_LINES], start=1):
            print(f"  {number:>3} | {line}")
    except GitHubNotFound:
        print(f"  {SNIPPET_PATH} does not exist in {owner}/{repo} at this commit.")

    section("7. Rate limit (read token)")
    limit = await gh.get_rate_limit()
    print(f"  {limit.remaining}/{limit.limit} requests remaining (resets {limit.reset:%H:%M:%S} UTC)")
    return run


async def do_rerun(gh: GitHubClient, owner: str, repo: str, run: WorkflowRun) -> None:
    section("--rerun: re-run failed jobs")
    before = run.run_attempt
    await gh.rerun_failed_jobs(owner, repo, run.id)
    print(f"  rerun requested (current attempt: {before}). Polling every {POLL_INTERVAL_SECONDS} s, "
          f"for up to {POLL_TIMEOUT_SECONDS // 60} min...")
    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    last_state = None
    while True:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        current = await gh.get_run(owner, repo, run.id)
        state = (current.run_attempt, current.status, current.conclusion)
        if state != last_state:
            print(f"  attempt {current.run_attempt}: status={current.status}, conclusion={current.conclusion}")
            last_state = state
        if current.run_attempt > before and current.status == "completed":
            print(f"  done: new run_attempt={current.run_attempt}, final conclusion={current.conclusion}")
            return
        if time.monotonic() >= deadline:
            print(f"  timed out after {POLL_TIMEOUT_SECONDS // 60} min; the rerun may still be going: {current.html_url}")
            return


async def do_test_pr(gh: GitHubClient, demo_repo: str) -> None:
    section(f"--test-pr: draft PR on {demo_repo}")
    owner, repo = demo_repo.split("/")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    branch = f"ci-fix/check-{stamp}"

    main = await gh.get_ref(owner, repo, "main")
    if main is None:
        raise GitHubNotFound(f"branch 'main' not found in {demo_repo}")
    await gh.create_branch(owner, repo, branch, main.sha)
    print(f"  branch:  {branch} (from main @ {main.sha[:7]})")

    readme = await gh.get_file(owner, repo, "README.md", main.sha)
    lines = readme.text.splitlines(keepends=True)
    if not lines:
        raise GitHubError("README.md is empty; nothing to change")
    first = lines[0]
    body = first.rstrip("\r\n")
    lines[0] = f"{body} (API check {stamp}){first[len(body):] or chr(10)}"
    update = await gh.update_file(owner, repo, "README.md", "".join(lines), readme.sha, branch,
                                  f"[check] API test {stamp}")
    print(f"  commit:  {update.commit_sha[:7]} (README.md, 1 line changed)")

    pr = await gh.create_draft_pr(
        owner, repo, branch, "main",
        "[check] API test — safe to close",
        "Opened by `backend/scripts/check_github.py --test-pr` to prove the write path works. "
        "Safe to close; `scripts/reset_demo.ps1` cleans these up.",
    )
    print(f"  PR #{pr.number} (draft={pr.draft}): {pr.html_url}")


async def run_all(args: argparse.Namespace) -> int:
    try:
        owner, repo, run_id, job_id = parse_run_url(args.run_url)
        required = ["GITHUB_READ_TOKEN", "DEMO_REPO"]
        if args.rerun or args.test_pr:
            required.append("GITHUB_WRITE_TOKEN")
        settings = get_settings(*required)
    except (ValueError, ConfigError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    async with GitHubClient(settings) as gh:
        try:
            run = await run_checks(gh, owner, repo, run_id, job_id)
            if args.rerun:
                await do_rerun(gh, owner, repo, run)
            if args.test_pr:
                await do_test_pr(gh, settings.demo_repo)
        except GitHubNotFound as exc:
            print(f"\nERROR (not found): {exc}", file=sys.stderr)
        except GitHubPermissionDenied as exc:
            print(f"\nERROR (permission): {exc}", file=sys.stderr)
        except GitHubRateLimited as exc:
            print(f"\nERROR (rate limited): {exc}", file=sys.stderr)
        except PermissionError as exc:  # the client's write guard
            print(f"\nERROR (refused): {exc}", file=sys.stderr)
        except (GitHubError, ConfigError) as exc:
            print(f"\nERROR: {exc}", file=sys.stderr)
        else:
            print("\nAll requested checks completed.")
            return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # log lines can hold characters the console can't show
    parser = argparse.ArgumentParser(prog="python -m scripts.check_github", description=__doc__.splitlines()[0])
    parser.add_argument("run_url", help="URL of a failed GitHub Actions run")
    parser.add_argument("--rerun", action="store_true", help="re-run failed jobs and wait for the result (DEMO_REPO only)")
    parser.add_argument("--test-pr", action="store_true", help="open a throwaway draft PR on DEMO_REPO")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(run_all(args))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
