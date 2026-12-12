"""Async GitHub REST client, shared by the check script and (later) the agent.

- Reads use GITHUB_READ_TOKEN; writes use GITHUB_WRITE_TOKEN.
- WRITE GUARD: every write method raises PermissionError unless owner/repo is
  exactly DEMO_REPO. The check lives here so no caller can skip it.
- Retries (max 3, exponential backoff) happen only on 5xx, 429 and rate-limit
  403s. Other 4xx responses fail at once.
- Job logs: the API answers with a 302 to a temporary signed URL. We follow it
  on a separate HTTP client that never sends our Authorization header.
"""

import asyncio
import base64
import re
import time
from urllib.parse import quote, urlparse

import httpx

from app.config import ConfigError, Settings
from app.github.models import (
    ChangedFile,
    CompareCommit,
    CompareResult,
    FileContent,
    FileUpdate,
    Job,
    PullRequest,
    RateLimit,
    Ref,
    RepoInfo,
    WorkflowRun,
)

API_URL = "https://api.github.com"
DEFAULT_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "ci-failure-investigator",
}
DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
LOG_DOWNLOAD_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 1.0
# Never sleep longer than this for one retry; past it, raise GitHubRateLimited instead.
MAX_RETRY_WAIT_SECONDS = 60.0


class GitHubError(Exception):
    """Any GitHub API failure. Messages never contain tokens or signed URLs."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class GitHubNotFound(GitHubError):
    pass


class GitHubPermissionDenied(GitHubError):
    pass


class GitHubRateLimited(GitHubError):
    def __init__(self, message: str, status_code: int | None = None, retry_after: float | None = None):
        super().__init__(message, status_code)
        self.retry_after = retry_after


# ---------------------------------------------------------------- URL parsing

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RUN_PATH_RE = re.compile(
    r"^/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+)"
    r"/actions/runs/(?P<run_id>\d+)"
    r"(?:/job/(?P<job_id>\d+)|/attempts/(?P<attempt>\d+))?/?$"
)


def parse_run_url(url: str) -> tuple[str, str, int, int | None]:
    """Parse a GitHub Actions run URL into (owner, repo, run_id, job_id | None).

    Accepts .../actions/runs/{id}, .../actions/runs/{id}/job/{job_id} and
    .../actions/runs/{id}/attempts/{n} (the attempt number is accepted but not
    returned). Query strings and fragments are ignored. Raises ValueError otherwise.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Empty run URL.")
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in ("github.com", "www.github.com"):
        raise ValueError(f"Not a github.com URL: {url!r}")
    match = _RUN_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError(
            f"Not a GitHub Actions run URL: {url!r}. Expected "
            "https://github.com/<owner>/<repo>/actions/runs/<run_id>[/job/<job_id>|/attempts/<n>]"
        )
    _check_names(match["owner"], match["repo"])  # rejects '.' and '..' as repo names
    job_id = int(match["job_id"]) if match["job_id"] else None
    return match["owner"], match["repo"], int(match["run_id"]), job_id


# ------------------------------------------------------------ response helpers

def _github_message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.reason_phrase
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    return resp.reason_phrase


def _is_rate_limited(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    if resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers:
        return True
    return "rate limit" in _github_message(resp).lower()  # secondary rate limits


def _rate_limit_wait(resp: httpx.Response) -> float | None:
    """Seconds GitHub asks us to wait, from Retry-After or x-ratelimit-reset."""
    retry_after = resp.headers.get("retry-after", "")
    if retry_after.isdigit():
        return float(retry_after)
    reset = resp.headers.get("x-ratelimit-reset", "")
    if resp.headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
        return max(0.0, int(reset) - time.time()) + 1.0
    return None


def _retry_delay(resp: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait before retrying, or None if this response must not be retried."""
    backoff = BACKOFF_BASE_SECONDS * (2**attempt)
    if resp.status_code >= 500:
        return backoff
    if _is_rate_limited(resp):
        wait = _rate_limit_wait(resp)
        return wait if wait is not None else backoff
    return None


def _raise_for_status(resp: httpx.Response, what: str) -> None:
    code = resp.status_code
    msg = _github_message(resp)
    if code == 404:
        raise GitHubNotFound(
            f"{what}: not found (404). GitHub also returns 404 when the token cannot see a private repo.",
            code,
        )
    if code == 410:
        raise GitHubNotFound(f"{what}: gone (410): {msg}", code)
    if _is_rate_limited(resp):
        raise GitHubRateLimited(f"{what}: rate limited ({code}): {msg}", code, _rate_limit_wait(resp))
    if code == 401:
        raise GitHubPermissionDenied(f"{what}: token rejected (401). Check it is valid and not expired.", code)
    if code == 403:
        raise GitHubPermissionDenied(f"{what}: token lacks permission (403): {msg}", code)
    raise GitHubError(f"{what}: GitHub returned {code}: {msg}", code)


def _check_names(owner: str, repo: str) -> None:
    if not _NAME_RE.match(owner or "") or not _REPO_RE.match(repo or "") or repo in (".", ".."):
        raise ValueError(f"Invalid owner/repo: {owner!r}/{repo!r}")


def _repo_path(owner: str, repo: str) -> str:
    _check_names(owner, repo)
    return f"/repos/{owner}/{repo}"


def _pr_from(data: dict) -> PullRequest:
    return PullRequest(
        number=data["number"],
        title=data["title"],
        html_url=data["html_url"],
        state=data["state"],
        draft=bool(data.get("draft")),
        head_branch=data["head"]["ref"],
        base_branch=data["base"]["ref"],
    )


def _ref_from(data: dict) -> Ref:
    return Ref(ref=data["ref"], sha=data["object"]["sha"])


# ---------------------------------------------------------------- the client

class GitHubClient:
    """Use as ``async with GitHubClient(settings) as gh: ...``."""

    def __init__(
        self,
        settings: Settings,
        *,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._settings = settings
        self._api = httpx.AsyncClient(
            base_url=API_URL,
            headers=DEFAULT_HEADERS,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )
        # Only for following log-download redirects: no GitHub headers and never
        # an Authorization header.
        self._download = httpx.AsyncClient(
            headers={"User-Agent": DEFAULT_HEADERS["User-Agent"]},
            timeout=LOG_DOWNLOAD_TIMEOUT,
            follow_redirects=True,
            transport=transport,
        )

    async def __aenter__(self) -> "GitHubClient":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._api.aclose()
        await self._download.aclose()

    # ------------------------------------------------------------ internals

    def _auth_header(self, write: bool) -> dict[str, str]:
        name = "GITHUB_WRITE_TOKEN" if write else "GITHUB_READ_TOKEN"
        secret = self._settings.github_write_token if write else self._settings.github_read_token
        if secret is None:
            raise ConfigError(f"{name} is not set in backend/.env.")
        return {"Authorization": f"Bearer {secret.get_secret_value()}"}

    def _guard_write(self, owner: str, repo: str) -> None:
        target = f"{owner}/{repo}"
        demo = self._settings.demo_repo
        if not demo or target != demo:
            raise PermissionError(
                f"Write refused: {target} is not the demo repo ({demo or 'DEMO_REPO not set'}). "
                "Writes are only allowed on DEMO_REPO."
            )

    async def _send(self, http: httpx.AsyncClient, method: str, url: str, *, what: str,
                    headers: dict | None = None, params: dict | None = None,
                    json: dict | None = None) -> httpx.Response:
        """Send with retries. Returns the final response; the caller checks the status."""
        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = await http.request(method, url, headers=headers, params=params, json=json)
            except httpx.TimeoutException:
                raise GitHubError(f"{what}: request timed out") from None
            except httpx.HTTPError as exc:
                # Only the exception type: its text could contain a signed URL.
                raise GitHubError(f"{what}: network error ({type(exc).__name__})") from None
            delay = _retry_delay(resp, attempt)
            if delay is None or attempt == MAX_RETRIES or delay > MAX_RETRY_WAIT_SECONDS:
                return resp
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _request(self, method: str, path: str, *, write: bool = False,
                       params: dict | None = None, json: dict | None = None,
                       ok: tuple[int, ...] = (200,)) -> httpx.Response:
        what = f"{method} {path}"
        resp = await self._send(self._api, method, path, what=what, headers=self._auth_header(write),
                                params=params, json=json)
        if resp.status_code not in ok:
            _raise_for_status(resp, what)
        return resp

    # ------------------------------------------------------------ reads

    async def get_run(self, owner: str, repo: str, run_id: int) -> WorkflowRun:
        resp = await self._request("GET", f"{_repo_path(owner, repo)}/actions/runs/{int(run_id)}")
        return WorkflowRun.model_validate(resp.json())

    async def get_run_attempt(self, owner: str, repo: str, run_id: int, attempt: int) -> WorkflowRun:
        path = f"{_repo_path(owner, repo)}/actions/runs/{int(run_id)}/attempts/{int(attempt)}"
        resp = await self._request("GET", path)
        return WorkflowRun.model_validate(resp.json())

    async def list_jobs(self, owner: str, repo: str, run_id: int, attempt: int | None = None) -> list[Job]:
        """Jobs (with steps) of the latest attempt, or of ``attempt`` if given."""
        base = f"{_repo_path(owner, repo)}/actions/runs/{int(run_id)}"
        if attempt is None:
            resp = await self._request("GET", f"{base}/jobs", params={"filter": "latest", "per_page": 100})
        else:
            resp = await self._request("GET", f"{base}/attempts/{int(attempt)}/jobs", params={"per_page": 100})
        return [Job.model_validate(job) for job in resp.json()["jobs"]]

    async def get_job(self, owner: str, repo: str, job_id: int) -> Job:
        """One job (with steps), any attempt."""
        resp = await self._request("GET", f"{_repo_path(owner, repo)}/actions/jobs/{int(job_id)}")
        return Job.model_validate(resp.json())

    async def get_job_logs(self, owner: str, repo: str, job_id: int) -> str:
        """Plain-text log of one job."""
        resp = await self._request("GET", f"{_repo_path(owner, repo)}/actions/jobs/{int(job_id)}/logs",
                                   ok=(200, 302))
        if resp.status_code == 302:
            location = resp.headers.get("location")
            if not location:
                raise GitHubError("Job log redirect had no Location header")
            # The temporary URL is signed. Fetch it without our token and keep it out of messages.
            resp = await self._send(self._download, "GET", location, what="download job log")
            if resp.status_code != 200:
                _raise_for_status(resp, "download job log")
        return resp.content.decode("utf-8", errors="replace").lstrip("﻿")

    async def list_workflow_runs(self, owner: str, repo: str, workflow_id: int, branch: str | None,
                                 per_page: int = 30) -> list[WorkflowRun]:
        """Completed runs of one workflow (optionally on one branch), newest first."""
        params: dict = {"status": "completed", "per_page": max(1, min(per_page, 100))}
        if branch:
            params["branch"] = branch
        path = f"{_repo_path(owner, repo)}/actions/workflows/{int(workflow_id)}/runs"
        resp = await self._request("GET", path, params=params)
        runs = [WorkflowRun.model_validate(r) for r in resp.json()["workflow_runs"]]
        return sorted(runs, key=lambda r: r.created_at, reverse=True)

    async def compare_commits(self, owner: str, repo: str, base_sha: str, head_sha: str) -> CompareResult:
        path = f"{_repo_path(owner, repo)}/compare/{quote(base_sha, safe='')}...{quote(head_sha, safe='')}"
        data = (await self._request("GET", path)).json()
        commits = [
            CompareCommit(
                sha=c["sha"],
                message=c["commit"]["message"],
                author=(c["commit"].get("author") or {}).get("name") or (c.get("author") or {}).get("login") or "?",
            )
            for c in data.get("commits", [])
        ]
        files = [ChangedFile.model_validate(f) for f in data.get("files", [])]
        return CompareResult(status=data["status"], ahead_by=data["ahead_by"],
                             total_commits=data["total_commits"], commits=commits, files=files)

    async def get_file(self, owner: str, repo: str, path: str, ref: str) -> FileContent:
        """Decoded UTF-8 text of a file at ``ref``, plus its blob sha."""
        url = f"{_repo_path(owner, repo)}/contents/{quote(path.lstrip('/'), safe='/')}"
        data = (await self._request("GET", url, params={"ref": ref})).json()
        if not isinstance(data, dict) or data.get("type") != "file":
            raise GitHubError(f"{path} at {ref} is not a file")
        if data.get("encoding") != "base64":
            raise GitHubError(f"{path} at {ref} is too large for the contents API")
        try:
            text = base64.b64decode(data["content"]).decode("utf-8")
        except UnicodeDecodeError:
            raise GitHubError(f"{path} at {ref} is not UTF-8 text") from None
        return FileContent(path=data["path"], ref=ref, sha=data["sha"], text=text)

    async def get_branch_head(self, owner: str, repo: str, branch: str) -> str:
        """The commit sha a branch points at now (read token)."""
        path = f"{_repo_path(owner, repo)}/git/ref/heads/{quote(branch, safe='/')}"
        return (await self._request("GET", path)).json()["object"]["sha"]

    async def list_runs_for_sha(self, owner: str, repo: str, head_sha: str) -> list[WorkflowRun]:
        """Workflow runs (any status) for one commit, newest first."""
        resp = await self._request("GET", f"{_repo_path(owner, repo)}/actions/runs",
                                   params={"head_sha": head_sha, "per_page": 30})
        runs = [WorkflowRun.model_validate(r) for r in resp.json()["workflow_runs"]]
        return sorted(runs, key=lambda r: r.created_at, reverse=True)

    async def get_repo_info(self, owner: str, repo: str) -> RepoInfo:
        """Description and topics of a repository (read token)."""
        data = (await self._request("GET", _repo_path(owner, repo))).json()
        return RepoInfo(full_name=data["full_name"], description=data.get("description"),
                        topics=list(data.get("topics") or []), default_branch=data.get("default_branch"))

    async def get_rate_limit(self) -> RateLimit:
        """Core REST rate limit of the read token."""
        data = (await self._request("GET", "/rate_limit")).json()
        return RateLimit.model_validate(data["resources"]["core"])

    # ------------------------------------------------------------ writes (DEMO_REPO only)

    async def rerun_failed_jobs(self, owner: str, repo: str, run_id: int) -> None:
        self._guard_write(owner, repo)
        path = f"{_repo_path(owner, repo)}/actions/runs/{int(run_id)}/rerun-failed-jobs"
        await self._request("POST", path, write=True, ok=(201,))

    async def get_ref(self, owner: str, repo: str, branch: str) -> Ref | None:
        """The branch's ref, or None if it does not exist."""
        self._guard_write(owner, repo)
        path = f"{_repo_path(owner, repo)}/git/ref/heads/{quote(branch, safe='/')}"
        resp = await self._request("GET", path, write=True, ok=(200, 404))
        return None if resp.status_code == 404 else _ref_from(resp.json())

    async def create_branch(self, owner: str, repo: str, branch_name: str, from_sha: str) -> Ref:
        """Create a branch at ``from_sha``. If it already exists, return it as it is."""
        self._guard_write(owner, repo)
        existing = await self.get_ref(owner, repo, branch_name)
        if existing:
            return existing
        resp = await self._request("POST", f"{_repo_path(owner, repo)}/git/refs", write=True,
                                   json={"ref": f"refs/heads/{branch_name}", "sha": from_sha}, ok=(201, 422))
        if resp.status_code == 422:  # created by someone else in the meantime?
            existing = await self.get_ref(owner, repo, branch_name)
            if existing:
                return existing
            _raise_for_status(resp, f"create branch {branch_name}")
        return _ref_from(resp.json())

    async def update_file(self, owner: str, repo: str, path: str, new_content: str, blob_sha: str,
                          branch: str, message: str) -> FileUpdate:
        """Commit new text for an existing file. ``blob_sha`` must be its current sha on ``branch``."""
        self._guard_write(owner, repo)
        url = f"{_repo_path(owner, repo)}/contents/{quote(path.lstrip('/'), safe='/')}"
        body = {
            "message": message,
            "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
            "sha": blob_sha,
            "branch": branch,
        }
        data = (await self._request("PUT", url, write=True, json=body, ok=(200, 201))).json()
        return FileUpdate(commit_sha=data["commit"]["sha"], blob_sha=data["content"]["sha"])

    async def find_open_pr(self, owner: str, repo: str, head_branch: str) -> PullRequest | None:
        self._guard_write(owner, repo)
        resp = await self._request("GET", f"{_repo_path(owner, repo)}/pulls", write=True,
                                   params={"state": "open", "head": f"{owner}:{head_branch}", "per_page": 1})
        prs = resp.json()
        return _pr_from(prs[0]) if prs else None

    async def create_draft_pr(self, owner: str, repo: str, head_branch: str, base: str,
                              title: str, body: str) -> PullRequest:
        """Open a draft PR. If an open PR for ``head_branch`` already exists, return it."""
        self._guard_write(owner, repo)
        existing = await self.find_open_pr(owner, repo, head_branch)
        if existing:
            return existing
        resp = await self._request("POST", f"{_repo_path(owner, repo)}/pulls", write=True,
                                   json={"title": title, "head": head_branch, "base": base,
                                         "body": body, "draft": True},
                                   ok=(201, 422))
        if resp.status_code == 422:  # "A pull request already exists" after a race
            existing = await self.find_open_pr(owner, repo, head_branch)
            if existing:
                return existing
            _raise_for_status(resp, f"create draft PR from {head_branch}")
        return _pr_from(resp.json())
