"""Four of the agent's read-only investigation tools (get_test_history is in history.py),
without any MCP plumbing.

Each tool is ``async (gh, args, cache) -> dict`` and builds its result with
make_result(): structured fields under "data", repository text under
"untrusted_content". registry.run_tool() validates the raw arguments, maps
errors to error results and serializes (redacted, size-capped) JSON.
"""

import ast
from typing import Any

from app.github.log_extract import (
    cut_line,
    extract_error_excerpt,
    extract_test_section,
    has_pytest_output,
    parse_pytest_results,
    redact,
    step_log_lines,
)
from app.github.client import GitHubError
from app.github.models import WorkflowRun
from app.mcp_server.log_cache import LogCache
from app.mcp_server.output import make_result
from app.mcp_server.schemas import CompareInput, FileSnippetInput, LogExcerptInput, RunSummaryInput
from app.pipeline.ingest import FAILED_CONCLUSIONS, first_failed_step

MAX_FAILED_JOBS = 10
MAX_TESTS_LISTED = 50
RUN_LIST_SIZE = 100            # one page of workflow runs (GitHub's maximum)
MAX_SKIPPED_LISTED = 20
MAX_COMMITS_LISTED = 50
MAX_FILES_LISTED = 50
MAX_PATCH_LINES = 80
MAX_COMMIT_MESSAGE_CHARS = 1_000
MAX_SNIPPET_LINES = 150


# ------------------------------------------------------------------ helpers

def run_info(run: WorkflowRun) -> dict:
    return {
        "run_id": run.id,
        "workflow_name": run.name,
        "workflow_id": run.workflow_id,
        "branch": run.head_branch,
        "event": run.event,
        "head_sha": run.head_sha,
        "run_attempt": run.run_attempt,
        "status": run.status,
        "conclusion": run.conclusion,
        "created_at": run.created_at.isoformat(),
        "html_url": run.html_url,
    }


async def workflow_runs_before(gh, owner: str, repo: str, run: WorkflowRun) -> list[WorkflowRun]:
    """Completed runs of the same workflow and branch created before ``run``, newest first.

    One page of RUN_LIST_SIZE runs. Each listed run shows only its LATEST attempt's conclusion.
    """
    runs = await gh.list_workflow_runs(owner, repo, run.workflow_id, run.head_branch, per_page=RUN_LIST_SIZE)
    before = [r for r in runs if r.id != run.id and r.created_at < run.created_at]
    return sorted(before, key=lambda r: r.created_at, reverse=True)


def _step_info(step) -> dict | None:
    return {"name": step.name, "number": step.number} if step else None


# ------------------------------------------------------------------ 1. get_failed_run_summary

async def get_failed_run_summary(gh, args: RunSummaryInput, cache: LogCache) -> dict:
    run = await gh.get_run(args.owner, args.repo, args.run_id)
    jobs = await gh.list_jobs(args.owner, args.repo, args.run_id)
    failed = [j for j in jobs if j.conclusion in FAILED_CONCLUSIONS]
    notes: list[str] = []
    if len(failed) > MAX_FAILED_JOBS:
        notes.append(f"{len(failed)} failed jobs; only the first {MAX_FAILED_JOBS} were read")

    failed_jobs: list[dict] = []
    all_failing: list[str] = []
    for job in failed[:MAX_FAILED_JOBS]:
        step = first_failed_step(job)
        log_text = await cache.get(gh, args.owner, args.repo, job.id)
        lines, scoped = step_log_lines(log_text, step.started_at if step else None,
                                       step.completed_at if step else None)
        results = parse_pytest_results(lines)
        failing = list(dict.fromkeys(r["test_id"] for r in results if r["outcome"] in ("FAILED", "ERROR")))
        all_failing += [t for t in failing if t not in all_failing]
        tests_ran = has_pytest_output(lines)
        if len(failing) > MAX_TESTS_LISTED:
            notes.append(f"job {job.id}: {len(failing)} failing tests; the first {MAX_TESTS_LISTED} are listed")
        failed_jobs.append({
            "job_id": job.id,
            "job_name": job.name,
            "conclusion": job.conclusion,
            "html_url": job.html_url,
            "failed_step": _step_info(step),
            "log_scoped_to_step": scoped,
            "tests_ran": tests_ran,
            # No pytest output in the failed step: it broke before tests (setup, install...).
            "failed_before_tests": None if step is None else not tests_ran,
            "test_counts": {
                "failed": sum(r["outcome"] == "FAILED" for r in results),
                "error": sum(r["outcome"] == "ERROR" for r in results),
                "passed": sum(r["outcome"] == "PASSED" for r in results),
            },
            "failing_tests": failing[:MAX_TESTS_LISTED],
        })

    data = {
        "run": run_info(run),
        "jobs_total": len(jobs),
        "failed_job_count": len(failed),
        "failed_jobs": failed_jobs,
        "failing_tests": all_failing[:MAX_TESTS_LISTED],
        "any_job_failed_before_tests": any(j["failed_before_tests"] for j in failed_jobs),
    }
    if not failed:
        data["message"] = "The latest attempt of this run has no failed jobs."
    return make_result(data, {"commit_title": run.commit_title}, notes)


# ------------------------------------------------------------------ 2. get_log_excerpt

async def get_log_excerpt(gh, args: LogExcerptInput, cache: LogCache) -> dict:
    job = await gh.get_job(args.owner, args.repo, args.job_id)
    step = first_failed_step(job)
    log_text = await cache.get(gh, args.owner, args.repo, job.id)
    lines, scoped = step_log_lines(log_text, step.started_at if step else None,
                                   step.completed_at if step else None)
    data: dict[str, Any] = {
        "job_id": job.id,
        "job_name": job.name,
        "job_conclusion": job.conclusion,
        "failed_step": _step_info(step),
        "log_scoped_to_step": scoped,
        "test_id": args.test_id,
    }
    notes: list[str] = []

    if args.test_id is None:
        excerpt = extract_error_excerpt(lines, max_lines=args.max_lines)
        out = excerpt.lines
        if excerpt.truncated:
            notes.append(f"excerpt shortened to at most {args.max_lines} lines, long lines cut")
    else:
        section = extract_test_section(lines, args.test_id)
        data["test_section_found"] = bool(section.block)
        data["summary_line_found"] = bool(section.summary)
        if not section.block and not section.summary:
            data["message"] = "This test has no failure section and no short-summary line in this log."
        summary = section.summary[: max(1, args.max_lines // 2)]
        block = section.block
        room = args.max_lines - len(summary)
        if len(block) > room:
            dropped = len(block) - (room - 1)
            block = block[: room - 1] + [f"... [{dropped} lines omitted] ..."]
            notes.append(f"test section shortened to {args.max_lines} lines")
        out = []
        for line in block + summary:
            line, was_cut = cut_line(line)
            out.append(line)
            if was_cut and "long lines cut" not in notes:
                notes.append("long lines cut")
    data["lines_returned"] = len(out)
    return make_result(data, {"log_excerpt": "\n".join(out)}, notes)


# ------------------------------------------------------------------ 3. compare_commits

async def compare_commits(gh, args: CompareInput, cache: LogCache) -> dict:
    run = await gh.get_run(args.owner, args.repo, args.run_id)
    earlier = await workflow_runs_before(gh, args.owner, args.repo, run)
    skipped: list[WorkflowRun] = []
    green: WorkflowRun | None = None
    for candidate in earlier:  # newest first
        if candidate.conclusion == "success":  # the latest attempt concluded success
            green = candidate
            break
        skipped.append(candidate)

    data: dict[str, Any] = {
        "run": run_info(run),
        "red_runs_skipped": len(skipped),
        "skipped_runs": [{"run_id": r.id, "conclusion": r.conclusion, "head_sha": r.head_sha}
                         for r in skipped[:MAX_SKIPPED_LISTED]],
    }
    notes: list[str] = []
    if len(skipped) > MAX_SKIPPED_LISTED:
        notes.append(f"skipped_runs lists the {MAX_SKIPPED_LISTED} most recent of {len(skipped)}")
    if green is None:
        data["last_green_run"] = None
        data["message"] = (
            f"No green run: none of the {len(earlier)} completed run(s) of this workflow on branch "
            f"{run.head_branch!r} created before this run (out of the {RUN_LIST_SIZE} most recent) "
            "concluded success on its latest attempt. There is no window to compare."
        )
        fallback = await _compare_with_default_branch(gh, args, run, notes)
        if fallback is None:
            return make_result(data, {}, notes)
        data["default_branch_comparison"], untrusted = fallback
        data["message"] += (f" Instead, the failing commit was {data['default_branch_comparison']['label']}: "
                            "default_branch_comparison lists what this branch changed (it is not a green run).")
        return make_result(data, untrusted, notes)

    data["last_green_run"] = {"run_id": green.id, "head_sha": green.head_sha, "run_attempt": green.run_attempt,
                              "created_at": green.created_at.isoformat(), "html_url": green.html_url}
    if green.head_sha == run.head_sha:
        data["message"] = ("The last green run is on the same commit as this run: no code changed "
                           "between them.")
        data["window"] = {"base_sha": green.head_sha, "head_sha": run.head_sha, "total_commits": 0,
                          "files_changed": 0}
        data["commits"], data["files"] = [], []
        return make_result(data, {"commit_messages": [], "patches": []}, notes)

    cmp = await gh.compare_commits(args.owner, args.repo, green.head_sha, run.head_sha)
    data["window"] = {"base_sha": green.head_sha, "head_sha": run.head_sha, "status": cmp.status,
                      "ahead_by": cmp.ahead_by, "total_commits": cmp.total_commits,
                      "files_changed": len(cmp.files)}
    data["commits"], data["files"], untrusted = _comparison(cmp, notes)
    return make_result(data, untrusted, notes)


async def _compare_with_default_branch(gh, args: CompareInput, run: WorkflowRun,
                                       notes: list[str]) -> tuple[dict, dict] | None:
    """No green run on the failing branch: what the branch changed compared with the repository's default
    branch (base = the default branch, head = the failing commit). None if that can't be compared."""
    try:
        default = (await gh.get_repo_info(args.owner, args.repo)).default_branch
        if not default or default == run.head_branch:
            return None
        cmp = await gh.compare_commits(args.owner, args.repo, default, run.head_sha)
    except GitHubError:
        return None
    commits, files, untrusted = _comparison(cmp, notes)
    return ({"base_branch": default, "head_sha": run.head_sha, "label": f"compared with {default} (this branch has "
             "no passing run)", "status": cmp.status, "ahead_by": cmp.ahead_by, "total_commits": cmp.total_commits,
             "files_changed": len(cmp.files), "commits": commits, "files": files}, untrusted)


def _comparison(cmp, notes: list[str]) -> tuple[list[dict], list[dict], dict]:
    """(commits newest first, file rows, untrusted commit messages and patches) of one compare result."""
    commits = cmp.commits
    if len(commits) > MAX_COMMITS_LISTED:
        notes.append(f"{len(commits)} commits in the window; the {MAX_COMMITS_LISTED} most recent are listed")
        commits = commits[-MAX_COMMITS_LISTED:]
    commits = list(reversed(commits))  # newest first
    files = cmp.files
    if len(files) > MAX_FILES_LISTED:
        notes.append(f"{len(files)} files changed; the first {MAX_FILES_LISTED} are listed")
        files = files[:MAX_FILES_LISTED]
    patches: list[dict] = []
    file_rows: list[dict] = []
    for f in files:
        patch_lines = (f.patch or "").splitlines()
        cut = len(patch_lines) > MAX_PATCH_LINES
        file_rows.append({"filename": f.filename, "status": f.status, "additions": f.additions,
                          "deletions": f.deletions, "patch_lines": len(patch_lines),
                          "patch_truncated": cut, "patch_available": f.patch is not None})
        if f.patch is not None:
            # Redact line by line before capping, so a cut can't split a token.
            kept = [redact(line) for line in patch_lines[:MAX_PATCH_LINES]]
            if cut:
                kept.append(f"... [{len(patch_lines) - MAX_PATCH_LINES} more patch lines not shown]")
            patches.append({"filename": f.filename, "patch": "\n".join(kept)})
    if any(row["patch_truncated"] for row in file_rows):
        notes.append(f"patches longer than {MAX_PATCH_LINES} lines were cut (see files[].patch_truncated)")
    messages = []
    for c in commits:
        message = c.message.strip()
        if len(message) > MAX_COMMIT_MESSAGE_CHARS:
            message = message[:MAX_COMMIT_MESSAGE_CHARS] + " …[message truncated]"
        messages.append({"sha": c.sha, "message": message})
    return ([{"sha": c.sha, "author": c.author} for c in commits], file_rows,
            {"commit_messages": messages, "patches": patches})


# ------------------------------------------------------------------ 4. get_file_snippet

class ToolFailure(Exception):
    """A readable reason the tool cannot answer (becomes an error result)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _find_symbol(tree: ast.Module, symbol: str) -> tuple[ast.AST | None, int]:
    """(definition node, how many definitions matched). Dotted names walk class bodies."""
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    parts = symbol.split(".")
    scope: list[ast.stmt] = tree.body
    node = None
    for part in parts:
        node = next((n for n in scope if isinstance(n, defs) and n.name == part), None)
        if node is None:
            break
        scope = node.body
    if node is not None:
        return node, 1
    if len(parts) == 1:  # e.g. a method or a nested function, named without its class
        matches = sorted((n for n in ast.walk(tree) if isinstance(n, defs) and n.name == symbol),
                         key=lambda n: n.lineno)
        if matches:
            return matches[0], len(matches)
    return None, 0


def _top_level_names(tree: ast.Module) -> list[str]:
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    return [n.name for n in tree.body if isinstance(n, defs)][:50]


async def get_file_snippet(gh, args: FileSnippetInput, cache: LogCache) -> dict:
    fc = await gh.get_file(args.owner, args.repo, args.path, args.ref)
    lines = [redact(line) for line in fc.text.splitlines()]
    total = len(lines)
    data: dict[str, Any] = {"path": fc.path, "ref": args.ref, "blob_sha": fc.sha, "total_lines": total}
    notes: list[str] = []

    if args.symbol is not None:
        if not args.path.endswith((".py", ".pyi")):
            raise ToolFailure("invalid_input", "symbol lookup works only for Python files (.py).")
        try:
            tree = ast.parse(fc.text)
        except SyntaxError as exc:
            raise ToolFailure("parse_error", f"{args.path} at {args.ref} is not valid Python "
                                             f"(line {exc.lineno}); use start_line/end_line instead.") from None
        node, count = _find_symbol(tree, args.symbol)
        if node is None:
            raise ToolFailure("symbol_not_found",
                              f"No function or class named {args.symbol!r} in {args.path} at {args.ref}. "
                              f"Top-level definitions: {', '.join(_top_level_names(tree)) or 'none'}.")
        decorators = getattr(node, "decorator_list", [])
        start = min([node.lineno] + [d.lineno for d in decorators])
        end = node.end_lineno or node.lineno
        data["symbol"] = {"name": args.symbol, "kind": type(node).__name__, "start_line": start, "end_line": end}
        if count > 1:
            notes.append(f"{count} definitions named {args.symbol!r}; returned the first, at line {start}")
    else:
        start = args.start_line or 1
        end = args.end_line or (start + MAX_SNIPPET_LINES - 1)
        data["symbol"] = None
        if total == 0:
            start, end = 1, 0
        elif start > total:
            raise ToolFailure("invalid_input", f"start_line {start} is past the end of the file ({total} lines).")

    end = min(end, total)
    if end - start + 1 > MAX_SNIPPET_LINES:
        notes.append(f"lines {start}-{end} requested; only the first {MAX_SNIPPET_LINES} are returned")
        end = start + MAX_SNIPPET_LINES - 1
    width = len(str(max(end, 1)))
    numbered = []
    for number in range(start, end + 1):
        line, was_cut = cut_line(lines[number - 1])
        numbered.append(f"{number:>{width}} | {line}")
        if was_cut and "long lines cut" not in notes:
            notes.append("long lines cut")
    data["start_line"], data["end_line"] = start, end
    return make_result(data, {"code": "\n".join(numbered)}, notes)
