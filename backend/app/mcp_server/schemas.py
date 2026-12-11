"""Strict Pydantic input models, one per MCP tool.

Every model forbids unknown fields and uses strict types (a JSON string is not
accepted where an int is expected). The tool wrapper validates the raw MCP
arguments against these models itself, so a bad input becomes a clear error
result (field + problem), never a traceback.
"""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

# GitHub: owner = 1-39 alphanumerics or single hyphens, not starting with a hyphen;
# repo = 1-100 of [A-Za-z0-9._-], and never "." or "..".
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
# A branch, tag or commit sha.
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

MAX_PATH_CHARS = 200
MAX_TEST_ID_CHARS = 300
MAX_LINE_NUMBER = 1_000_000

PositiveId = Annotated[int, Field(gt=0, le=2**63 - 1)]
LineNumber = Annotated[int, Field(ge=1, le=MAX_LINE_NUMBER)]


def check_relative_path(value: str, what: str = "path") -> str:
    if not value or len(value) > MAX_PATH_CHARS:
        raise ValueError(f"{what} must be 1-{MAX_PATH_CHARS} characters")
    if value.startswith("/"):
        raise ValueError(f"{what} must be relative (no leading '/')")
    if ".." in value:
        raise ValueError(f"{what} must not contain '..'")
    if "\\" in value or "//" in value or _CONTROL_RE.search(value):
        raise ValueError(f"{what} must use single '/' separators and no control characters")
    return value


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RepoInput(_Input):
    owner: str = Field(description="Repository owner (GitHub user or organization).", max_length=39)
    repo: str = Field(description="Repository name.", max_length=100)

    @field_validator("owner")
    @classmethod
    def _owner(cls, value: str) -> str:
        if not _OWNER_RE.match(value):
            raise ValueError("owner must be a GitHub user or organization name")
        return value

    @field_validator("repo")
    @classmethod
    def _repo(cls, value: str) -> str:
        if not _REPO_RE.match(value) or value in (".", ".."):
            raise ValueError("repo must be a GitHub repository name")
        return value


TestId = Annotated[str, StringConstraints(min_length=1, max_length=MAX_TEST_ID_CHARS)]


def check_test_id(value: str) -> str:
    if _CONTROL_RE.search(value):
        raise ValueError("test_id must not contain control characters")
    check_relative_path(value.partition("::")[0], "test_id file part")
    return value


class RunSummaryInput(RepoInput):
    run_id: PositiveId = Field(description="Workflow run id.")


class LogExcerptInput(RepoInput):
    job_id: PositiveId = Field(description="Job id (from get_failed_run_summary).")
    test_id: TestId | None = Field(None, description="pytest node id; if given, only that test's failure section.")
    max_lines: int = Field(80, ge=1, le=200, description="Maximum excerpt lines (1-200).")

    @field_validator("test_id")
    @classmethod
    def _test_id(cls, value: str | None) -> str | None:
        return None if value is None else check_test_id(value)


class CompareInput(RepoInput):
    run_id: PositiveId = Field(description="The failed workflow run id.")


class FileSnippetInput(RepoInput):
    path: str = Field(description="File path relative to the repository root.", max_length=MAX_PATH_CHARS)
    ref: str = Field(description="Commit sha, branch or tag.", max_length=200)
    start_line: LineNumber | None = Field(None, description="First line (1-based).")
    end_line: LineNumber | None = Field(None, description="Last line (inclusive). At most 150 lines are returned.")
    symbol: str | None = Field(None, max_length=200,
                               description="Python function or class name (Class.method allowed). "
                                           "Not combinable with start_line/end_line.")

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return check_relative_path(value)

    @field_validator("ref")
    @classmethod
    def _ref(cls, value: str) -> str:
        if not _REF_RE.match(value) or ".." in value or "//" in value or value.endswith(("/", ".lock")):
            raise ValueError("ref must be a commit sha, branch or tag name")
        return value

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str | None) -> str | None:
        if value is not None and not _SYMBOL_RE.match(value):
            raise ValueError("symbol must be a Python name such as calculate_tax or Cart.total")
        return value

    @model_validator(mode="after")
    def _range(self) -> "FileSnippetInput":
        if self.symbol is not None and (self.start_line is not None or self.end_line is not None):
            raise ValueError("give either symbol or start_line/end_line, not both")
        if self.start_line is not None and self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


class TestHistoryInput(RepoInput):
    __test__ = False  # not a pytest test class

    run_id: PositiveId = Field(description="The failed workflow run id.")
    test_id: TestId = Field(description="pytest node id, e.g. tests/test_cart.py::test_total.")
    limit: int = Field(25, ge=1, le=30, description="How many completed runs to look at (1-30).")

    @field_validator("test_id")
    @classmethod
    def _test_id(cls, value: str) -> str:
        return check_test_id(value)
