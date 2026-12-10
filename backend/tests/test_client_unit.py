"""Unit tests for the GitHub client. No network: a mock transport fails the test if called."""

import asyncio

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.github.client import GitHubClient, parse_run_url

DEMO = "PranjalRathi1/ci-investigator-demo"


# ------------------------------------------------------------ parse_run_url

@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/octo/demo/actions/runs/123", ("octo", "demo", 123, None)),
        ("https://github.com/octo/demo/actions/runs/123/", ("octo", "demo", 123, None)),
        ("https://github.com/octo/demo/actions/runs/123/job/456", ("octo", "demo", 123, 456)),
        ("https://github.com/octo/demo/actions/runs/123/attempts/2", ("octo", "demo", 123, None)),
        ("https://github.com/octo/demo/actions/runs/123/job/456?pr=7#step:4:12", ("octo", "demo", 123, 456)),
        ("https://www.github.com/my-org/repo.name_x/actions/runs/9", ("my-org", "repo.name_x", 9, None)),
        ("  https://github.com/octo/demo/actions/runs/123  ", ("octo", "demo", 123, None)),
    ],
)
def test_parse_run_url_valid(url, expected):
    assert parse_run_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "https://gitlab.com/octo/demo/actions/runs/123",
        "https://github.com.evil.com/octo/demo/actions/runs/123",
        "ftp://github.com/octo/demo/actions/runs/123",
        "https://github.com/octo/demo",
        "https://github.com/octo/demo/pull/5",
        "https://github.com/octo/demo/actions/runs/abc",
        "https://github.com/octo/demo/actions/runs/",
        "https://github.com/octo/demo/actions/runs/123/job/",
        "https://github.com/octo/demo/actions/runs/123/attempts/x",
        "https://github.com/octo/demo/actions/runs/123/logs",
        "https://github.com/octo/../actions/runs/123",
    ],
)
def test_parse_run_url_invalid(url):
    with pytest.raises(ValueError):
        parse_run_url(url)


# ------------------------------------------------------------ write guard

def _no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected network call: {request.method} {request.url}")


def _client() -> GitHubClient:
    settings = Settings(
        github_read_token=SecretStr("read-token"),
        github_write_token=SecretStr("write-token"),
        demo_repo=DEMO,
    )
    return GitHubClient(settings, transport=httpx.MockTransport(_no_network))


WRITE_CALLS = [
    ("rerun_failed_jobs", (1,)),
    ("get_ref", ("main",)),
    ("create_branch", ("ci-fix/x", "abc123")),
    ("update_file", ("README.md", "text", "blobsha", "ci-fix/x", "msg")),
    ("find_open_pr", ("ci-fix/x",)),
    ("create_draft_pr", ("ci-fix/x", "main", "title", "body")),
]


@pytest.mark.parametrize("method, args", WRITE_CALLS)
@pytest.mark.parametrize(
    "owner, repo",
    [
        ("someone", "other-repo"),
        ("PranjalRathi1", "other-repo"),
        ("pranjalrathi1", "ci-investigator-demo"),  # must match exactly, case included
    ],
)
def test_write_on_non_demo_repo_raises_permission_error(method, args, owner, repo):
    async def call():
        async with _client() as gh:
            await getattr(gh, method)(owner, repo, *args)

    with pytest.raises(PermissionError):
        asyncio.run(call())


def test_write_guard_refuses_when_demo_repo_unset():
    async def call():
        async with GitHubClient(Settings(github_write_token=SecretStr("w")),
                                transport=httpx.MockTransport(_no_network)) as gh:
            await gh.rerun_failed_jobs("PranjalRathi1", "ci-investigator-demo", 1)

    with pytest.raises(PermissionError):
        asyncio.run(call())


def test_tokens_are_not_in_settings_repr():
    settings = Settings(github_read_token=SecretStr("read-token"), github_write_token=SecretStr("write-token"))
    assert "read-token" not in repr(settings)
    assert "write-token" not in repr(settings)
