"""Unit tests for app.github.log_extract, on small fake logs shaped like real GitHub job logs."""

from datetime import datetime, timezone

from app.github.log_extract import (
    REDACTED,
    extract_error_excerpt,
    parse_pytest_results,
    redact,
    scope_to_step,
    strip_timestamp,
)

FAILING_TEST = "tests/test_cart.py::test_total_with_tax_on_half_cent_boundary"

# Setup step, then the "Run tests" step (10:15:30 - 10:15:31), then post-job cleanup.
PYTEST_LOG = """\
2026-12-10T10:15:20.1000000Z ##[group]Run actions/setup-python@v5
2026-12-10T10:15:21.2000000Z Successfully set up CPython (3.13.1)
2026-12-10T10:15:21.3000000Z ##[endgroup]
2026-12-10T10:15:30.0000000Z ##[group]Run pytest -rA
2026-12-10T10:15:30.0100000Z pytest -rA
2026-12-10T10:15:30.0200000Z shell: /usr/bin/bash -e {0}
2026-12-10T10:15:30.0300000Z ##[endgroup]
2026-12-10T10:15:31.1000000Z ============================= test session starts ==============================
2026-12-10T10:15:31.1100000Z platform linux -- Python 3.13.1, pytest-8.3.4, pluggy-1.5.0
2026-12-10T10:15:31.1300000Z collected 4 items
2026-12-10T10:15:31.1400000Z \n\
2026-12-10T10:15:31.2000000Z tests/test_cart.py .F.s                                                    [100%]
2026-12-10T10:15:31.3000000Z \n\
2026-12-10T10:15:31.3100000Z =================================== FAILURES ===================================
2026-12-10T10:15:31.3200000Z __________________ test_total_with_tax_on_half_cent_boundary ___________________
2026-12-10T10:15:31.3300000Z \n\
2026-12-10T10:15:31.3400000Z     def test_total_with_tax_on_half_cent_boundary():
2026-12-10T10:15:31.3500000Z >       assert total_with_tax(Decimal("10.05")) == Decimal("10.86")
2026-12-10T10:15:31.3600000Z E       AssertionError: assert Decimal('10.85') == Decimal('10.86')
2026-12-10T10:15:31.3700000Z \n\
2026-12-10T10:15:31.3800000Z tests/test_cart.py:14: AssertionError
2026-12-10T10:15:31.4000000Z ==================================== PASSES ====================================
2026-12-10T10:15:31.4100000Z ________________________________ test_subtotal _________________________________
2026-12-10T10:15:31.4200000Z ----------------------------- Captured stdout call -----------------------------
2026-12-10T10:15:31.4300000Z computing subtotal
2026-12-10T10:15:31.5000000Z =========================== short test summary info ============================
2026-12-10T10:15:31.5100000Z PASSED tests/test_cart.py::test_subtotal
2026-12-10T10:15:31.5200000Z PASSED tests/test_cart.py::test_empty_cart
2026-12-10T10:15:31.5250000Z SKIPPED [1] tests/test_cart.py:30: needs network
2026-12-10T10:15:31.5300000Z FAILED tests/test_cart.py::test_total_with_tax_on_half_cent_boundary - AssertionError: assert Decimal('10.85') == Decimal('10.86')
2026-12-10T10:15:31.5400000Z ==================== 1 failed, 2 passed, 1 skipped in 0.12s ====================
2026-12-10T10:15:31.6000000Z ##[error]Process completed with exit code 1.
2026-12-10T10:15:32.0000000Z Post job cleanup.
2026-12-10T10:15:32.1000000Z [command]/usr/bin/git version
"""

PIP_LOG = """\
2026-12-10T11:00:05.0000000Z ##[group]Run pip install -r requirements.txt
2026-12-10T11:00:05.0100000Z pip install -r requirements.txt
2026-12-10T11:00:05.0200000Z ##[endgroup]
2026-12-10T11:00:06.1000000Z Collecting requests==2.31.0 (from -r requirements.txt (line 1))
2026-12-10T11:00:06.2000000Z   Downloading requests-2.31.0-py3-none-any.whl.metadata (4.6 kB)
2026-12-10T11:00:07.0000000Z ERROR: Could not find a version that satisfies the requirement nonexistent-pkg==9.9.9 (from versions: none)
2026-12-10T11:00:07.1000000Z ERROR: No matching distribution found for nonexistent-pkg==9.9.9
2026-12-10T11:00:07.2000000Z ##[error]Process completed with exit code 1.
"""


def run_tests_step() -> list[str]:
    return scope_to_step(PYTEST_LOG, "2026-12-10T10:15:30Z", "2026-12-10T10:15:31Z")


# ------------------------------------------------------------ strip_timestamp

def test_strip_timestamp_removes_github_prefix():
    assert strip_timestamp("2026-12-10T10:15:31.5300000Z FAILED tests/a.py::t") == "FAILED tests/a.py::t"
    assert strip_timestamp("﻿2026-12-10T10:15:31.1Z hello") == "hello"
    assert strip_timestamp("2026-12-10T10:15:31Z hello") == "hello"


def test_strip_timestamp_leaves_other_lines_alone():
    assert strip_timestamp("no timestamp here") == "no timestamp here"
    assert strip_timestamp("  2026-12-10T10:15:31Z indented") == "  2026-12-10T10:15:31Z indented"


# ------------------------------------------------------------ scope_to_step

def test_scope_to_step_keeps_only_the_failed_step():
    lines = run_tests_step()
    assert lines[0] == "##[group]Run pytest -rA"
    assert lines[-1] == "##[error]Process completed with exit code 1."
    assert not any("setup-python" in line or "Post job cleanup" in line for line in lines)
    assert not any(line.startswith("2026-") for line in lines)  # timestamps stripped


def test_scope_to_step_accepts_datetimes_and_open_bounds():
    start = datetime(2026, 12, 10, 10, 15, 30, tzinfo=timezone.utc)
    end = datetime(2026, 12, 10, 10, 15, 31, tzinfo=timezone.utc)
    assert scope_to_step(PYTEST_LOG, start, end) == run_tests_step()
    everything = scope_to_step(PYTEST_LOG, None, None)
    assert len(everything) == len(PYTEST_LOG.splitlines())
    assert scope_to_step(PYTEST_LOG, "2026-12-10T10:15:32Z", None) == [
        "Post job cleanup.", "[command]/usr/bin/git version"]


def test_scope_to_step_untimestamped_lines_follow_previous_line():
    log = ("2026-12-10T10:00:00.0Z before\n"
           "continuation of before\n"
           "2026-12-10T10:00:05.0Z inside\n"
           "continuation of inside\n")
    assert scope_to_step(log, "2026-12-10T10:00:05Z", "2026-12-10T10:00:06Z") == [
        "inside", "continuation of inside"]


def test_scope_to_step_strips_ansi_colours():
    log = "2026-12-10T10:00:05.0Z \x1b[31mFAILED\x1b[0m tests/a.py::t\n"
    assert scope_to_step(log, None, None) == ["FAILED tests/a.py::t"]


# ------------------------------------------------------------ extract_error_excerpt

def test_excerpt_keeps_failure_block_and_summary_not_passes():
    excerpt = extract_error_excerpt(run_tests_step())
    text = "\n".join(excerpt.lines)
    assert excerpt.truncated is False
    assert "=== FAILURES ===" in text
    assert "test_total_with_tax_on_half_cent_boundary ___" in text
    assert "E       AssertionError: assert Decimal('10.85') == Decimal('10.86')" in text
    assert "tests/test_cart.py:14: AssertionError" in text
    assert "short test summary info" in text
    assert f"FAILED {FAILING_TEST} - AssertionError" in text
    assert "1 failed, 2 passed, 1 skipped in 0.12s" in text
    assert "##[error]Process completed with exit code 1." in text
    # Noise stays out: the PASSES section, captured output of passing tests, setup lines.
    assert "PASSES" not in text
    assert "computing subtotal" not in text
    assert "test session starts" not in text
    assert "shell: /usr/bin/bash" not in text


def test_excerpt_for_pip_install_error():
    lines = scope_to_step(PIP_LOG, "2026-12-10T11:00:05Z", "2026-12-10T11:00:07Z")
    excerpt = extract_error_excerpt(lines)
    assert excerpt.lines == [
        "ERROR: Could not find a version that satisfies the requirement nonexistent-pkg==9.9.9 (from versions: none)",
        "ERROR: No matching distribution found for nonexistent-pkg==9.9.9",
        "##[error]Process completed with exit code 1.",
    ]
    assert excerpt.truncated is False


def test_excerpt_deduplicates_loose_error_lines():
    lines = ["ERROR: boom", "noise", "ERROR: boom", "##[error]exit 1", "##[error]exit 1"]
    assert extract_error_excerpt(lines).lines == ["ERROR: boom", "##[error]exit 1"]


def test_excerpt_keeps_a_loose_traceback():
    lines = [
        "starting app",
        "Traceback (most recent call last):",
        '  File "app.py", line 3, in <module>',
        "    main()",
        "KeyError: 'PORT'",
        "unrelated line",
    ]
    assert extract_error_excerpt(lines).lines == lines[1:5]


def test_excerpt_is_capped_and_keeps_the_summary():
    lines = ["=" * 10 + " FAILURES " + "=" * 10, "_" * 5 + " test_big " + "_" * 5]
    lines += [f"E   line {i}" for i in range(500)]
    lines += ["=" * 10 + " short test summary info " + "=" * 10, "FAILED tests/a.py::test_big - boom",
              "=" * 10 + " 1 failed in 0.50s " + "=" * 10]
    excerpt = extract_error_excerpt(lines, max_lines=50)
    assert excerpt.truncated is True
    assert len(excerpt.lines) == 50
    assert excerpt.lines[0].strip("= ") == "FAILURES"
    assert "FAILED tests/a.py::test_big - boom" in excerpt.lines
    assert excerpt.lines[-1].strip("= ") == "1 failed in 0.50s"
    assert any(line.startswith("... [") and "lines omitted" in line for line in excerpt.lines)


def test_excerpt_never_contains_passed_lines():
    lines = [
        "tests/test_cart.py::test_subtotal PASSED                                  [ 25%]",
        "=========================== short test summary info ============================",
        "PASSED tests/test_error_handling.py::test_raises_ValueError",
    ] + run_tests_step()
    excerpt = extract_error_excerpt(lines)
    assert not any("PASSED" in line for line in excerpt.lines), excerpt.lines
    assert f"FAILED {FAILING_TEST} - AssertionError: assert Decimal('10.85') == Decimal('10.86')" in excerpt.lines
    # The results parser still sees the passing tests.
    outcomes = {r["test_id"]: r["outcome"] for r in parse_pytest_results(lines)}
    assert outcomes["tests/test_cart.py::test_subtotal"] == "PASSED"
    assert outcomes["tests/test_error_handling.py::test_raises_ValueError"] == "PASSED"


def test_excerpt_caps_long_lines_at_300_chars():
    long_line = "E   AssertionError: " + "x" * 1000
    excerpt = extract_error_excerpt(["=== FAILURES ===", long_line, "ERROR: short", "ERROR: " + "y" * 400])
    cut = [line for line in excerpt.lines if line.endswith(" …[line truncated]")]
    assert len(cut) == 2
    assert all(len(line) == 300 for line in cut)
    assert cut[0].startswith("E   AssertionError: xxx")
    assert "ERROR: short" in excerpt.lines
    assert excerpt.truncated is True


def test_excerpt_keeps_a_line_of_exactly_300_chars():
    line = "ERROR: " + "z" * 293
    assert len(line) == 300
    excerpt = extract_error_excerpt([line])
    assert excerpt.lines == [line] and excerpt.truncated is False


# ------------------------------------------------------------ parse_pytest_results

def test_parse_pytest_results_from_rA_summary():
    assert parse_pytest_results(run_tests_step()) == [
        {"test_id": "tests/test_cart.py::test_subtotal", "outcome": "PASSED"},
        {"test_id": "tests/test_cart.py::test_empty_cart", "outcome": "PASSED"},
        {"test_id": "tests/test_cart.py:30", "outcome": "SKIPPED"},
        {"test_id": FAILING_TEST, "outcome": "FAILED"},
    ]


def test_parse_pytest_results_from_verbose_lines_and_errors():
    lines = [
        "tests/test_a.py::test_one PASSED                                         [ 33%]",
        "tests/test_a.py::test_two[1-2] FAILED                                    [ 66%]",
        "tests/test_a.py::test_two[1-2] ERROR                                     [ 66%]",
        "=========================== short test summary info ============================",
        "FAILED tests/test_a.py::test_two[1-2] - assert 1 == 2",
        "ERROR tests/test_a.py::test_two[1-2] - RuntimeError: teardown",
        "ERROR tests/test_b.py - ModuleNotFoundError: No module named 'shop'",
    ]
    assert parse_pytest_results(lines) == [
        {"test_id": "tests/test_a.py::test_one", "outcome": "PASSED"},
        {"test_id": "tests/test_a.py::test_two[1-2]", "outcome": "FAILED"},
        {"test_id": "tests/test_a.py::test_two[1-2]", "outcome": "ERROR"},
        {"test_id": "tests/test_b.py", "outcome": "ERROR"},
    ]


def test_parse_pytest_results_ignores_pip_errors():
    assert parse_pytest_results(PIP_LOG.splitlines()) == []


# ------------------------------------------------------------ redact

def test_redact_tokens_and_database_urls():
    secrets = [
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
        "ghp_" + "a1B2" * 9,
        "gho_" + "Z9y8" * 9,
        "ghs_" + "x" * 36,
        "sk-proj-" + "q" * 40,
        "postgresql://user:hunter2@ep-cool-name.eu-central-1.aws.neon.tech/db?sslmode=require",
    ]
    for secret in secrets:
        out = redact(f"before {secret} after")
        assert secret not in out and REDACTED in out, secret
        assert out.startswith("before ") and out.endswith(" after")
    out = redact("Authorization: Bearer abc.DEF-123_xyz")
    assert "abc.DEF" not in out and REDACTED in out


def test_redact_leaves_normal_text_alone():
    text = "disk-usage ok; task-runner-1234567890abcdef; Bearer of bad news? no: ghp_short"
    assert redact("FAILED tests/test_cart.py::test_total - assert 1 == 2") == \
        "FAILED tests/test_cart.py::test_total - assert 1 == 2"
    assert redact("disk-usage-report-0123456789abcdef") == "disk-usage-report-0123456789abcdef"
    assert "ghp_short" in redact(text)
