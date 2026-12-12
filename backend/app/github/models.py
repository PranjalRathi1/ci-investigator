"""Small Pydantic models for the GitHub objects we use. Unknown fields are ignored."""

from datetime import datetime

from pydantic import BaseModel


def _first_line(text: str | None) -> str:
    text = (text or "").strip()
    return text.splitlines()[0] if text else ""


class HeadCommit(BaseModel):
    message: str = ""


class WorkflowRun(BaseModel):
    id: int
    name: str | None = None
    status: str | None = None
    conclusion: str | None = None
    head_sha: str
    head_branch: str | None = None
    event: str
    run_attempt: int = 1
    workflow_id: int
    created_at: datetime
    html_url: str
    head_commit: HeadCommit | None = None

    @property
    def commit_title(self) -> str:
        """First line of the head commit message ('' if GitHub did not send it)."""
        return _first_line(self.head_commit.message if self.head_commit else "")


class Step(BaseModel):
    name: str
    number: int
    status: str | None = None
    conclusion: str | None = None
    started_at: datetime | None = None  # used to scope the job log to this step
    completed_at: datetime | None = None


class Job(BaseModel):
    id: int
    name: str
    status: str | None = None
    conclusion: str | None = None
    run_attempt: int | None = None
    html_url: str | None = None
    steps: list[Step] = []


class CompareCommit(BaseModel):
    sha: str
    message: str
    author: str

    @property
    def title(self) -> str:
        return _first_line(self.message)


class ChangedFile(BaseModel):
    filename: str
    status: str
    additions: int
    deletions: int
    patch: str | None = None  # GitHub omits it for binary or very large diffs


class CompareResult(BaseModel):
    status: str
    ahead_by: int
    total_commits: int
    commits: list[CompareCommit]
    files: list[ChangedFile]


class FileContent(BaseModel):
    path: str
    ref: str
    sha: str  # blob sha, needed later for update_file
    text: str


class RateLimit(BaseModel):
    limit: int
    remaining: int
    used: int
    reset: datetime


class Ref(BaseModel):
    ref: str  # e.g. refs/heads/main
    sha: str


class FileUpdate(BaseModel):
    commit_sha: str
    blob_sha: str


class PullRequest(BaseModel):
    number: int
    title: str
    html_url: str
    state: str
    draft: bool
    head_branch: str
    base_branch: str


class RepoInfo(BaseModel):
    full_name: str
    description: str | None = None
    topics: list[str] = []
    default_branch: str | None = None
