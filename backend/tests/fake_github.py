"""An in-memory stand-in for GitHubClient, plus builders for runs, jobs and timestamped logs.

It also simulates the write side and CI: branches, commits (update_file), draft PRs, re-runs, and the
workflow runs they start, which go queued → in_progress → completed as they are polled. Writes are refused
outside ``demo_repo``, like the real client's write guard, and every write is recorded in ``writes``.
"""

import hashlib
from datetime import datetime, timedelta, timezone

from app.github.client import GitHubError, GitHubNotFound
from app.github.models import (
    ChangedFile,
    CompareCommit,
    CompareResult,
    FileContent,
    FileUpdate,
    Job,
    PullRequest,
    Ref,
    RepoInfo,
    Step,
    WorkflowRun,
)

T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
OWNER, REPO = "octo", "demo"


def make_run(run_id: int, sha: str, conclusion: str | None, minutes: int, *, run_attempt: int = 1,
             workflow_id: int = 7, branch: str = "main", event: str = "push",
             title: str = "Commit title") -> WorkflowRun:
    return WorkflowRun(
        id=run_id, name="CI", status="completed", conclusion=conclusion, head_sha=sha, head_branch=branch,
        event=event, run_attempt=run_attempt, workflow_id=workflow_id,
        created_at=T0 + timedelta(minutes=minutes),
        html_url=f"https://github.com/{OWNER}/{REPO}/actions/runs/{run_id}",
        head_commit={"message": title},
    )


def steps_for(base: datetime, failed_step: str | None) -> list[Step]:
    """Set up job (0-5 s), Install (5-20 s), Run tests (20-40 s); ``failed_step`` failed, later ones skipped."""
    spans = [("Set up job", 0, 5), ("Install", 5, 20), ("Run tests", 20, 40)]
    steps, failed_seen = [], False
    for number, (name, start, end) in enumerate(spans, 1):
        if failed_seen:
            conclusion = "skipped"
        elif name == failed_step:
            conclusion, failed_seen = "failure", True
        else:
            conclusion = "success"
        steps.append(Step(name=name, number=number, status="completed", conclusion=conclusion,
                          started_at=base + timedelta(seconds=start), completed_at=base + timedelta(seconds=end)))
    return steps


def make_job(job_id: int, conclusion: str, *, name: str = "test (3.13)", failed_step: str | None = None,
             base: datetime = T0) -> Job:
    if conclusion in ("failure", "timed_out") and failed_step is None:
        failed_step = "Run tests"
    return Job(id=job_id, name=name, status="completed", conclusion=conclusion,
               html_url=f"https://github.com/{OWNER}/{REPO}/actions/runs/1/job/{job_id}",
               steps=steps_for(base, failed_step))


def stamp(lines_by_second: list[tuple[int, str]], base: datetime = T0) -> str:
    out = []
    for second, line in lines_by_second:
        ts = (base + timedelta(seconds=second)).strftime("%Y-%m-%dT%H:%M:%S.1234567Z")
        out.append(f"{ts} {line}")
    return "\n".join(out)


def pytest_log(*, failed: list[tuple] = (), passed: list[str] = (), extra_body: list[str] = (),
               base: datetime = T0) -> str:
    """A job log whose "Run tests" step (20-40 s) holds pytest -rA output.

    ``failed`` is [(test_id, message)] or [(test_id, message, body lines of that test only)];
    ``extra_body`` goes into every failed test's section. Setup noise sits in earlier steps, cleanup after.
    """
    lines = [(1, "Current runner version: '2.330.0'"), (6, "pip install -r requirements.txt"),
             (7, "Successfully installed pytest-9.2.0"),
             (21, "============================= test session starts =============================="),
             (21, f"collected {len(failed) + len(passed)} items")]
    if failed:
        lines.append((22, "=================================== FAILURES ==================================="))
        for test_id, message, *own_body in failed:
            name = test_id.split("::", 1)[1].replace("::", ".")
            path = test_id.split("::", 1)[0]
            lines += [(22, f"_____________________________ {name} _____________________________"),
                      (22, f"    def {name.split('.')[-1].split('[')[0]}():"),
                      (22, f">       {message}"),
                      (22, f"E       {message}")]
            lines += [(22, line) for line in [*extra_body, *(own_body[0] if own_body else [])]]
            lines.append((22, f"{path}:12: AssertionError"))
    lines.append((23, "=========================== short test summary info ============================"))
    lines += [(23, f"PASSED {t}") for t in passed]
    lines += [(23, f"FAILED {t} - {m}") for t, m, *_ in failed]
    lines.append((24, f"========================= {len(failed)} failed, {len(passed)} passed in 0.12s ========================="))
    lines.append((41, "Post job cleanup."))
    return stamp(lines, base)


def setup_failure_log(base: datetime = T0) -> str:
    return stamp([(1, "Current runner version: '2.330.0'"), (6, "pip install -r requirements.txt"),
                  (7, "ERROR: Could not find a version that satisfies the requirement nopkg==9.9"),
                  (8, "##[error]Process completed with exit code 1."), (41, "Post job cleanup.")], base)


def ci_plan(*, failed: list[tuple] = (), passed: list[str] = (), appear_after: int = 1,
            ticks: int = 2, conclusion: str | None = None) -> dict:
    """How one simulated CI run (a fix PR's run, or a re-run) ends. It is invisible for ``appear_after`` polls,
    then queued for one poll, in_progress until poll ``ticks``, and completed at the next one."""
    return {"failed": list(failed), "passed": list(passed), "appear_after": appear_after, "ticks": ticks,
            "conclusion": conclusion or ("failure" if failed else "success")}


def blob_sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


class FakeGitHub:
    """Duck-types the GitHubClient methods the tools and the action stage use. Counts log downloads."""

    def __init__(self):
        self.runs: dict[int, WorkflowRun] = {}                       # latest attempt
        self.attempts: dict[tuple[int, int], WorkflowRun] = {}       # earlier attempts
        self.jobs: dict[tuple[int, int], list[Job]] = {}             # (run_id, attempt) -> jobs
        self.logs: dict[int, str] = {}
        self.compares: dict[tuple[str, str], CompareResult] = {}
        self.files: dict[tuple[str, str], str] = {}
        self.log_downloads: list[int] = []
        self.calls: list[str] = []
        # the write side and simulated CI
        self.demo_repo = f"{OWNER}/{REPO}"
        self.branches: dict[str, str] = {}
        self.prs: dict[str, PullRequest] = {}
        self.writes: list[tuple] = []
        self.pr_ci_plans: list[dict] = []  # one per pushed fix commit, in order
        self.rerun_plans: list[dict] = []  # one per re-run, in order
        self._ci: dict[int, dict] = {}  # run id -> {"plan", "polls", "attempt"} while it is not completed
        self.repo_info = RepoInfo(full_name=f"{OWNER}/{REPO}", description="A small shop app.",
                                  topics=["shop", "demo"], default_branch="main")
        self.repo_info_calls = 0
        self.file_reads: list[tuple[str, str]] = []

    # builders
    def add_run(self, run: WorkflowRun, jobs: list[Job] | None = None) -> WorkflowRun:
        self.runs[run.id] = run
        self.jobs[(run.id, run.run_attempt)] = jobs or []
        return run

    def add_attempt(self, run_id: int, attempt: int, conclusion: str, jobs: list[Job]) -> None:
        latest = self.runs[run_id]
        self.attempts[(run_id, attempt)] = latest.model_copy(update={"run_attempt": attempt, "conclusion": conclusion})
        self.jobs[(run_id, attempt)] = jobs

    def add_compare(self, base: str, head: str, commits: list[tuple[str, str]], files: list[dict]) -> None:
        self.compares[(base, head)] = CompareResult(
            status="ahead", ahead_by=len(commits), total_commits=len(commits),
            commits=[CompareCommit(sha=sha, message=msg, author="Dev") for sha, msg in commits],
            files=[ChangedFile(**f) for f in files])

    # context manager
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    # reads
    async def get_run(self, owner, repo, run_id):
        self.calls.append(f"get_run {run_id}")
        if run_id not in self.runs or self._hidden(run_id):
            raise GitHubNotFound(f"GET /repos/{owner}/{repo}/actions/runs/{run_id}: not found (404).", 404)
        self._tick(run_id)
        return self.runs[run_id]

    async def get_run_attempt(self, owner, repo, run_id, attempt):
        self.calls.append(f"get_run_attempt {run_id} {attempt}")
        self._tick(run_id)
        if (run_id, attempt) in self.attempts:
            return self.attempts[(run_id, attempt)]
        run = self.runs[run_id]
        if run.run_attempt == attempt:
            return run
        raise GitHubNotFound("attempt not found (404).", 404)

    async def list_jobs(self, owner, repo, run_id, attempt=None):
        self.calls.append(f"list_jobs {run_id} {attempt}")
        attempt = attempt or self.runs[run_id].run_attempt
        return self.jobs.get((run_id, attempt), [])

    async def get_job(self, owner, repo, job_id):
        for jobs in self.jobs.values():
            for job in jobs:
                if job.id == job_id:
                    return job
        raise GitHubNotFound(f"job {job_id}: not found (404).", 404)

    async def get_job_logs(self, owner, repo, job_id):
        self.log_downloads.append(job_id)
        if job_id not in self.logs:
            raise GitHubNotFound(f"logs of job {job_id}: gone (410).", 410)
        return self.logs[job_id]

    async def list_workflow_runs(self, owner, repo, workflow_id, branch, per_page=30):
        runs = [r for r in self.runs.values()
                if r.workflow_id == workflow_id and (branch is None or r.head_branch == branch)
                and r.status == "completed"]
        return sorted(runs, key=lambda r: r.created_at, reverse=True)[:per_page]

    async def compare_commits(self, owner, repo, base_sha, head_sha):
        if (base_sha, head_sha) not in self.compares:
            raise GitHubNotFound("compare: not found (404).", 404)
        return self.compares[(base_sha, head_sha)]

    async def get_file(self, owner, repo, path, ref):
        self.file_reads.append((path, ref))
        sha = self.branches.get(ref, ref)
        if (path, sha) not in self.files:
            raise GitHubNotFound(f"{path} at {ref}: not found (404).", 404)
        text = self.files[(path, sha)]
        return FileContent(path=path, ref=ref, sha=blob_sha(text), text=text)

    async def get_branch_head(self, owner, repo, branch):
        if branch not in self.branches:
            raise GitHubNotFound(f"branch {branch}: not found (404).", 404)
        return self.branches[branch]

    async def list_runs_for_sha(self, owner, repo, head_sha):
        self.calls.append(f"list_runs_for_sha {head_sha[:7]}")
        found = []
        for run_id, run in list(self.runs.items()):
            if run.head_sha == head_sha and not self._hidden(run_id):
                self._tick(run_id)
                found.append(self.runs[run_id])
        return sorted(found, key=lambda r: r.created_at, reverse=True)

    async def get_repo_info(self, owner, repo):
        self.repo_info_calls += 1
        return self.repo_info

    # writes (refused outside demo_repo, like GitHubClient._guard_write)
    def _guard(self, owner, repo):
        if f"{owner}/{repo}" != self.demo_repo:
            raise PermissionError(f"Write refused: {owner}/{repo} is not the demo repo.")

    async def rerun_failed_jobs(self, owner, repo, run_id):
        self._guard(owner, repo)
        self.writes.append(("rerun_failed_jobs", run_id))
        run = self.runs[run_id]
        self.attempts[(run_id, run.run_attempt)] = run
        attempt = run.run_attempt + 1
        self.runs[run_id] = run.model_copy(update={"run_attempt": attempt, "status": "queued", "conclusion": None})
        self._ci[run_id] = {"plan": self.rerun_plans.pop(0), "polls": 0, "attempt": attempt, "visible": True}

    async def get_ref(self, owner, repo, branch):
        self._guard(owner, repo)
        sha = self.branches.get(branch)
        return Ref(ref=f"refs/heads/{branch}", sha=sha) if sha else None

    async def create_branch(self, owner, repo, branch_name, from_sha):
        self._guard(owner, repo)
        if branch_name not in self.branches:
            self.writes.append(("create_branch", branch_name, from_sha))
            self.branches[branch_name] = from_sha
        return Ref(ref=f"refs/heads/{branch_name}", sha=self.branches[branch_name])

    async def update_file(self, owner, repo, path, new_content, blob, branch, message):
        self._guard(owner, repo)
        old_sha = self.branches[branch]
        if blob_sha(self.files[(path, old_sha)]) != blob:
            raise GitHubError(f"update {path}: sha does not match (409).", 409)
        new_sha = hashlib.sha1(f"{old_sha}{path}{new_content}".encode()).hexdigest()
        for (file_path, ref), text in list(self.files.items()):
            if ref == old_sha:
                self.files[(file_path, new_sha)] = text
        self.files[(path, new_sha)] = new_content
        self.branches[branch] = new_sha
        self.writes.append(("update_file", path, branch, new_sha))
        if self.pr_ci_plans:  # the push starts the workflow on the new commit
            self._start_run(new_sha, branch, self.pr_ci_plans.pop(0))
        return FileUpdate(commit_sha=new_sha, blob_sha=blob_sha(new_content))

    async def find_open_pr(self, owner, repo, head_branch):
        self._guard(owner, repo)
        return self.prs.get(head_branch)

    async def create_draft_pr(self, owner, repo, head_branch, base, title, body):
        self._guard(owner, repo)
        if head_branch not in self.prs:
            number = len(self.prs) + 1
            self.writes.append(("create_draft_pr", head_branch, base, title))
            self.prs[head_branch] = PullRequest(number=number, title=title, state="open", draft=True,
                                                html_url=f"https://github.com/{owner}/{repo}/pull/{number}",
                                                head_branch=head_branch, base_branch=base)
            self.pr_bodies = {**getattr(self, "pr_bodies", {}), head_branch: body}
        return self.prs[head_branch]

    # simulated CI
    def _start_run(self, sha: str, branch: str, plan: dict) -> None:
        run_id = 900 + len([r for r in self.runs if r >= 900])
        workflow_id = next(iter(self.runs.values())).workflow_id if self.runs else 7
        self.runs[run_id] = make_run(run_id, sha, None, 500 + run_id, workflow_id=workflow_id, branch=branch,
                                     event="push", title="Fix").model_copy(update={"status": "queued"})
        self._ci[run_id] = {"plan": plan, "polls": 0, "attempt": 1, "visible": False}

    def _hidden(self, run_id: int) -> bool:
        ci = self._ci.get(run_id)
        if ci is None or ci["visible"]:
            return False
        ci["polls"] += 1
        if ci["polls"] > ci["plan"]["appear_after"]:
            ci.update(visible=True, polls=0)
            return False
        return True

    def _tick(self, run_id: int) -> None:
        ci = self._ci.get(run_id)
        if ci is None or not ci["visible"]:
            return
        ci["polls"] += 1
        run, plan = self.runs[run_id], ci["plan"]
        if ci["polls"] == 1:
            return  # queued
        if ci["polls"] <= plan["ticks"]:
            self.runs[run_id] = run.model_copy(update={"status": "in_progress"})
            return
        job_id = run_id * 10 + ci["attempt"]
        failed = bool(plan["failed"])
        self.jobs[(run_id, ci["attempt"])] = [make_job(job_id, "failure" if failed else "success")]
        self.logs[job_id] = pytest_log(failed=plan["failed"], passed=plan["passed"])
        self.runs[run_id] = run.model_copy(update={"status": "completed", "conclusion": plan["conclusion"]})
        del self._ci[run_id]
