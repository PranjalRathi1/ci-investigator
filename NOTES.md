# Notes

## Build log

- **Step 1: GitHub client + check script** (`backend/app/github/client.py`, `backend/scripts/check_github.py`). One async httpx client wraps every GitHub call we need (runs, jobs, logs, run history, compare, file contents, rate limit, rerun, branch, file update, draft PR) and returns small Pydantic models. It retries at most 3 times with exponential backoff, and only on 5xx, 429 and rate-limit 403s (respecting Retry-After / x-ratelimit-reset). Every other 4xx becomes a typed error at once: GitHubNotFound, GitHubPermissionDenied, GitHubRateLimited or GitHubError.
- **Two tokens.** Reads use GITHUB_READ_TOKEN (works on any public repo); writes use GITHUB_WRITE_TOKEN (scoped to the demo repo only). Tokens are SecretStr in `app/config.py`, so they never show up in reprs or logs. A missing required key fails with a message naming the key.
- **Write guard.** Every write method calls `_guard_write` first. It raises PermissionError unless owner/repo is exactly DEMO_REPO (case-sensitive), so no caller can skip the check.
- **Log download.** `GET .../jobs/{id}/logs` returns a 302 to a temporary signed URL. The API client has `follow_redirects=False`; we read the Location header and fetch it with a second httpx client that has no GitHub headers and never sends our Authorization header. Errors never include the signed URL.
- Backend runs on Python 3.13 (changed from 3.12 in CLAUDE.md).

## AI-generated code I had to fix

- `parse_run_url` first accepted `..` as a repo name (the repo regex allowed dots). The unit test for invalid URLs caught it; the fix rejects `.` and `..` at parse time.
