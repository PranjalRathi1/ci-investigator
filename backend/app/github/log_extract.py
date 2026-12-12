"""Turn a raw GitHub Actions job log into a small, safe excerpt. Pure functions, no I/O.

GitHub prefixes every log line with an ISO timestamp, e.g.
    2026-12-10T10:15:32.1234567Z FAILED tests/test_cart.py::test_total - assert 10 == 11
The jobs API gives each step's started_at/completed_at, so we scope the log to the
failed step by timestamp (the ##[group] header shows the command, not the step name).
"""

import re
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

# ------------------------------------------------------------------ timestamps

_TS_RE = re.compile(r"^﻿?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z ?")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _parse_line_ts(line: str) -> tuple[datetime | None, str]:
    """(timestamp or None, line without the timestamp)."""
    match = _TS_RE.match(line)
    if not match:
        return None, line
    base, fraction = match.groups()
    ts = datetime.fromisoformat(base).replace(tzinfo=timezone.utc)
    if fraction:  # GitHub sends 7 digits; datetime holds 6
        ts = ts.replace(microsecond=int(fraction[:6].ljust(6, "0")))
    return ts, line[match.end():]


def strip_timestamp(line: str) -> str:
    """Remove the leading ISO timestamp GitHub adds to each log line."""
    return _parse_line_ts(line)[1]


def _to_utc(value: datetime | str | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def scope_to_step(log_text: str, step_started_at: datetime | str | None,
                  step_completed_at: datetime | str | None) -> list[str]:
    """Lines of the failed step only, with timestamps and ANSI colour codes removed.

    The jobs API reports step times in whole seconds, so the window is
    [started_at, completed_at + 1 s). A line without a timestamp belongs to the
    same side of the window as the line before it. A missing bound is open.
    """
    start = _to_utc(step_started_at)
    end = _to_utc(step_completed_at)
    if start is not None:
        start = start.replace(microsecond=0)
    if end is not None:
        end = end.replace(microsecond=0) + timedelta(seconds=1)

    kept: list[str] = []
    inside = start is None  # untimestamped lines before the first timestamp
    for raw in log_text.splitlines():
        ts, text = _parse_line_ts(raw)
        if ts is not None:
            inside = (start is None or ts >= start) and (end is None or ts < end)
        if inside:
            kept.append(_ANSI_RE.sub("", text))
    return kept


def step_log_lines(log_text: str, step_started_at: datetime | str | None,
                   step_completed_at: datetime | str | None) -> tuple[list[str], bool]:
    """(redacted lines of the step, scoped_to_step).

    Falls back to the whole log when the step has no time bounds, or when the
    window matches no line (clock mismatch: better the whole log than nothing).
    Lines are redacted here, before anything cuts them: a token cut in half would
    no longer match the redaction patterns.
    """
    scoped = step_started_at is not None or step_completed_at is not None
    lines = scope_to_step(log_text, step_started_at, step_completed_at)
    if scoped and not lines:
        lines = scope_to_step(log_text, None, None)
        scoped = False
    return [redact(line) for line in lines], scoped


# ------------------------------------------------------------------ excerpt

_SECTION_RE = re.compile(r"^=+ (.+?) =+$")  # pytest: "===== FAILURES ====="
_RESULT_LINE_RE = re.compile(r"\b\d+ (failed|passed|errors?|skipped)\b.* in [\d.]+s")
_FAILURE_SECTIONS = {"FAILURES", "ERRORS"}
_SUMMARY_SECTION = "short test summary info"
# Passing tests are never part of the excerpt (parse_pytest_results reads them separately):
# "-rA" summary lines ("PASSED tests/a.py::t") and "-v" progress lines ("tests/a.py::t PASSED").
_PASSED_RE = re.compile(r"^PASSED |^\S+::\S.*? PASSED\b")
MAX_LINE_CHARS = 300
LINE_TRUNCATED_SUFFIX = " …[line truncated]"
# "^\s*error:" catches pip's "error: subprocess-exited-with-error".
_ERROR_RE = re.compile(r"\bFAILED\b|\bERROR\b|Error:|^\s*error:")


_PIP_VERSIONS = re.compile(r"\(from versions: ([^)]*)\)")
PIP_VERSIONS_KEPT_HEAD, PIP_VERSIONS_KEPT_TAIL = 2, 6


def shorten_pip_versions(line: str) -> str:
    """pip's "(from versions: …)" list can run to thousands of characters, and the newest versions are at its
    END, where a plain cut would drop them. Keep its first and last versions, with "…" between."""
    match = _PIP_VERSIONS.search(line)
    if not match:
        return line
    versions = [v.strip() for v in match.group(1).split(",")]
    if len(versions) <= PIP_VERSIONS_KEPT_HEAD + PIP_VERSIONS_KEPT_TAIL:
        return line
    kept = versions[:PIP_VERSIONS_KEPT_HEAD] + ["…"] + versions[-PIP_VERSIONS_KEPT_TAIL:]
    return line[:match.start(1)] + ", ".join(kept) + line[match.end(1):]


def cut_line(line: str) -> tuple[str, bool]:
    """(line, was_cut): a line longer than MAX_LINE_CHARS ends with LINE_TRUNCATED_SUFFIX (pip's version
    list is shortened in the middle first, so the latest versions survive)."""
    if len(line) > MAX_LINE_CHARS:
        line = shorten_pip_versions(line)
    if len(line) <= MAX_LINE_CHARS:
        return line, False
    return line[: MAX_LINE_CHARS - len(LINE_TRUNCATED_SUFFIX)] + LINE_TRUNCATED_SUFFIX, True


class Excerpt(NamedTuple):
    lines: list[str]
    truncated: bool


def extract_error_excerpt(step_lines: list[str], max_lines: int = 200) -> Excerpt:
    """Keep only the lines that explain the failure.

    Kept: pytest FAILURES/ERRORS sections (the "____ test_name ____" blocks), the
    "short test summary info" section, the final "N failed, M passed" line, and
    any other line with FAILED / ERROR / Traceback / "Error:" (pip install errors
    included). A loose Traceback keeps its indented lines and the exception line.
    PASSED lines are never kept. Lines outside the failure blocks are deduplicated;
    blank runs are collapsed. A line longer than MAX_LINE_CHARS is cut to that
    length, ending with LINE_TRUNCATED_SUFFIX. If more than ``max_lines`` remain,
    the start of the excerpt and the summary at the end are kept, with one marker
    line saying how many lines were dropped. ``truncated`` is True if any line or
    any part of the excerpt was cut.
    """
    body: list[str] = []   # failure blocks and loose error lines, in log order
    tail: list[str] = []   # short test summary, result line, ##[error] lines
    seen: set[str] = set()
    section: str | None = None
    in_traceback = False
    line_cut = False

    def add(line: str, *, dedupe: bool, to_tail: bool = False) -> None:
        nonlocal line_cut
        target = tail if to_tail else body
        line, was_cut = cut_line(line)
        line_cut = line_cut or was_cut
        key = line.strip()
        if not key:
            if target and target[-1].strip():
                target.append("")
            return
        if dedupe:
            if key in seen:
                return
            seen.add(key)
        target.append(line)

    for line in step_lines:
        header = _SECTION_RE.match(line.strip())
        if header:
            title = header.group(1).strip()
            if _RESULT_LINE_RE.search(title):
                add(line, dedupe=True, to_tail=True)
                section = None
                continue
            section = title
            in_traceback = False
            if section in _FAILURE_SECTIONS:
                add(line, dedupe=True)
            elif section == _SUMMARY_SECTION:
                add(line, dedupe=True, to_tail=True)
            continue

        if section in _FAILURE_SECTIONS:
            add(line, dedupe=False)
            continue
        if _PASSED_RE.match(line.strip()):
            continue
        if section == _SUMMARY_SECTION:
            add(line, dedupe=True, to_tail=True)
            continue

        if in_traceback:
            add(line, dedupe=True)
            if line and not line[0].isspace():
                in_traceback = False  # the exception line ends a traceback
            continue
        if "Traceback (most recent call last)" in line:
            in_traceback = True
            add(line, dedupe=True)
            continue
        if "##[error]" in line:
            add(line, dedupe=True, to_tail=True)
        elif _ERROR_RE.search(line):
            add(line, dedupe=True)

    lines = _trim_blanks(body) + _trim_blanks(tail)
    if len(lines) <= max_lines:
        return Excerpt(lines, line_cut)

    tail = _trim_blanks(tail)[: max_lines // 2]
    head_budget = max(0, max_lines - len(tail) - 1)
    head = lines[:head_budget]
    dropped = len(lines) - len(head) - len(tail)
    return Excerpt(head + [f"... [{dropped} lines omitted] ..."] + tail, True)


# pytest block header inside FAILURES/ERRORS: "_____ TestCart.test_total[2-3] _____"
_BLOCK_HEADER_RE = re.compile(r"^_{3,} (.+?) _{3,}$")
_ERROR_BLOCK_RE = re.compile(r"^ERROR at (?:setup|teardown|call) of (.+)$")


class FailureSection(NamedTuple):
    block: list[str]          # the test's FAILURES/ERRORS block(s), header included
    summary: list[str]        # its "FAILED <id> - ..." / "ERROR <id> - ..." short-summary line(s)


def _block_names(test_id: str) -> tuple[str, str]:
    """(file path, name as pytest prints it in a block header) for a node id."""
    path, _, rest = test_id.partition("::")
    return path, rest.replace("::", ".")


def extract_test_section(step_lines: list[str], test_id: str) -> FailureSection:
    """The lines that belong to one test: its failure block and its short-summary line.

    pytest headers name the test without its file ("____ test_total ____", or
    "____ ERROR at setup of test_total ____"; "____ ERROR collecting tests/a.py ____"
    for a module id). When several blocks share that name, the ones that mention
    the test's file are kept.
    """
    path, name = _block_names(test_id)
    blocks: list[list[str]] = []
    summary: list[str] = []
    section: str | None = None
    current: list[str] | None = None

    for line in step_lines:
        stripped = line.strip()
        header = _SECTION_RE.match(stripped)
        if header:
            section = header.group(1).strip()
            current = None
            continue
        if section in _FAILURE_SECTIONS:
            block_header = _BLOCK_HEADER_RE.match(stripped)
            if block_header:
                title = block_header.group(1).strip()
                if error_of := _ERROR_BLOCK_RE.match(title):
                    title = error_of.group(1).strip()
                matches = title == name if name else title == f"ERROR collecting {path}"
                current = [line] if matches else None
                if current is not None:
                    blocks.append(current)
            elif current is not None:
                current.append(line)
        elif section == _SUMMARY_SECTION:
            for outcome in ("FAILED", "ERROR"):
                prefix = f"{outcome} {test_id}"
                if stripped == prefix or stripped.startswith(prefix + " - "):
                    summary.append(stripped)

    if len(blocks) > 1 and path:
        with_path = [b for b in blocks if any(path in line for line in b)]
        blocks = with_path or blocks
    return FailureSection([line for block in blocks for line in _trim_blanks(block)], summary)


def has_pytest_output(step_lines: list[str]) -> bool:
    """True if pytest started in these lines (its session header, or any test outcome)."""
    if any("test session starts" in line for line in step_lines):
        return True
    return bool(parse_pytest_results(step_lines))


def _trim_blanks(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


# ------------------------------------------------------------------ pytest results

# -rA summary line: "FAILED tests/test_cart.py::test_total - assert 10 == 11"
_SUMMARY_RESULT_RE = re.compile(r"^(PASSED|FAILED|ERROR|XFAIL|XPASS) (.+?)(?: - .*)?$")
# -rA skip line: "SKIPPED [1] tests/test_cart.py:42: needs network" (no test id, only file:line)
_SUMMARY_SKIP_RE = re.compile(r"^SKIPPED \[\d+\] (.+?:\d+): ")
# -v progress line: "tests/test_cart.py::test_total FAILED   [ 50%]"
_VERBOSE_RESULT_RE = re.compile(r"^(\S+::\S.*?) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")


def parse_pytest_results(step_lines: list[str]) -> list[dict[str, str]]:
    """[{test_id, outcome}] from pytest output, in first-seen order.

    Reads the "short test summary info" section that ``-rA`` prints, and ``-v``
    progress lines if present. For a skip in the -rA summary pytest gives only
    "path:line", which is used as the test_id. A test that fails and then errors
    in teardown appears twice, once per outcome.
    """
    results: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    section: str | None = None

    def add(test_id: str, outcome: str) -> None:
        key = (test_id.strip(), outcome)
        if key[0] and key not in seen:
            seen.add(key)
            results.append({"test_id": key[0], "outcome": outcome})

    for line in step_lines:
        stripped = line.strip()
        header = _SECTION_RE.match(stripped)
        if header:
            section = header.group(1).strip()
            continue
        if section == _SUMMARY_SECTION:
            if match := _SUMMARY_RESULT_RE.match(stripped):
                add(match.group(2), match.group(1))
            elif match := _SUMMARY_SKIP_RE.match(stripped):
                add(match.group(1), "SKIPPED")
        elif match := _VERBOSE_RESULT_RE.match(stripped):
            add(match.group(1), match.group(2))
    return results


# ------------------------------------------------------------------ redaction

REDACTED = "[REDACTED]"
_SECRET_PATTERNS = [
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(r"\bpostgres(?:ql)?://\S+", re.IGNORECASE),
]


def redact(text: str) -> str:
    """Replace token-like strings and postgres URLs with [REDACTED]."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text
