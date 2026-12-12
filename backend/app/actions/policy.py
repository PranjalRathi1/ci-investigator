"""Which action a gated report justifies, and what a CI result means. Deterministic: no LLM decides either.

- Any regression (high/medium) in an actionable repo: ONE fix_pr for the regression(s). No re-run of the
  original run: the regression would fail again, so the run would stay red. Flaky tests in the same run are
  "known flaky" and get watched in the fix PR's CI.
- Else any flaky / suspected_flaky test in an actionable repo: ONE re-run of the failed jobs.
- environment / insufficient_evidence: no action; the report says what a human should check.
- Read-only repo: nothing is ever executed; a regression still gets a suggested patch.
"""

from collections.abc import Iterable

FIXABLE_CONFIDENCE = ("high", "medium")
FLAKY_CLASSES = ("flaky", "suspected_flaky")

# Verification outcomes
VERIFIED_FIXED = "verified_fixed"
VERIFIED_FIXED_FLAKY_NOISE = "verified_fixed_flaky_noise"
STILL_FAILING = "still_failing"
NEW_FAILURE = "new_failure"
VERIFIED_PASSED_ON_RERUN = "verified_passed_on_rerun"
FAILED_AGAIN = "failed_again"
TIMEOUT = "timeout"
SUCCESS_OUTCOMES = (VERIFIED_FIXED, VERIFIED_FIXED_FLAKY_NOISE, VERIFIED_PASSED_ON_RERUN)


def _ids(findings: Iterable[dict]) -> list[str]:
    return [f["test_id"] for f in findings]


def propose(findings: list[dict], mode: str) -> dict:
    """The plan: {kind: fix_pr | rerun_failed_jobs | None, executable, tests, known_flaky, why, why_not,
    human_check}."""
    regressions = [f for f in findings if f["classification"] == "regression"
                   and f.get("confidence") in FIXABLE_CONFIDENCE]
    flaky = [f for f in findings if f["classification"] in FLAKY_CLASSES]
    unclear = [f for f in findings if f["classification"] in ("environment", "insufficient_evidence")]
    actionable = mode == "actionable"
    plan = {"kind": None, "executable": False, "tests": [], "known_flaky": _ids(flaky), "why": "", "why_not": "",
            "human_check": [_human_check(f) for f in unclear]}
    if regressions:
        names = ", ".join(_ids(regressions))
        plan.update(kind="fix_pr", executable=actionable, tests=_ids(regressions))
        plan["why"] = (f"{names} failed because of a code change since the last green run (regression), so only "
                       "a code fix can turn the run green.")
        plan["why_not"] = "No re-run: the regression would fail again, so the run would stay red."
        if flaky:
            plan["why_not"] += (f" Known flaky: {', '.join(plan['known_flaky'])} will be observed in the fix PR's "
                                "CI.")
        if not actionable:
            plan["why"] += " Actions are disabled for this repository, so the patch is only suggested."
    elif flaky:
        plan.update(kind="rerun_failed_jobs" if actionable else None, executable=actionable, tests=_ids(flaky))
        plan["why"] = (f"{', '.join(_ids(flaky))} failed without a code change that explains it (flaky), so "
                       "re-running the failed jobs is the cheapest way to a green run.")
        plan["why_not"] = "No fix PR: no failing test is a regression, so there is no code to fix."
        if not actionable:
            plan["why"] += " Actions are disabled for this repository: re-run the failed jobs yourself."
    else:
        plan["why"] = ("No action: " + ("; ".join(plan["human_check"]) if unclear
                                         else "nothing in this run needs one."))
        plan["why_not"] = "No fix PR and no re-run: no failing test is a regression or flaky."
    return plan


def _human_check(finding: dict) -> str:
    if finding["classification"] == "environment":
        failed = next((c["detail"] for c in finding.get("rule_checks") or [] if c["rule"].startswith("environment.")
                       and c["passed"]), "the setup step failed")
        return f"{finding['test_id']}: check the setup, not the code ({failed})"
    return f"{finding['test_id']}: the evidence does not settle it; a person should review the log and history"


def _passed(outcome: str | None) -> bool:
    return outcome == "passed"


def fix_outcome(targets: list[str], known_flaky: list[str], per_test: dict[str, str], conclusion: str | None,
                failed_jobs_without_tests: list[str]) -> tuple[str, str]:
    """What the fix PR's CI says. (outcome, detail)."""
    still = [t for t in targets if per_test.get(t) == "failed"]
    if still:
        return STILL_FAILING, f"still failing: {', '.join(still)}"
    unseen = [t for t in targets if not _passed(per_test.get(t))]
    if unseen:
        return NEW_FAILURE, f"the target test did not run in the PR's CI: {', '.join(unseen)}"
    others = sorted(t for t, o in per_test.items() if o == "failed" and t not in targets)
    if conclusion == "success" and not others:
        return VERIFIED_FIXED, f"{', '.join(targets)} passed and the run is green"
    if others and set(others) <= set(known_flaky) and not failed_jobs_without_tests:
        return VERIFIED_FIXED_FLAKY_NOISE, (f"{', '.join(targets)} passed; the run is red only because of known "
                                            f"flaky test(s): {', '.join(others)}")
    problems = others + [f"job {j}" for j in failed_jobs_without_tests]
    return NEW_FAILURE, f"{', '.join(targets)} passed, but something else failed: {', '.join(problems) or conclusion}"


def rerun_outcome(targets: list[str], per_test: dict[str, str]) -> tuple[str, str]:
    """What the re-run says about the flaky test(s). (outcome, detail)."""
    if targets and all(_passed(per_test.get(t)) for t in targets):
        return VERIFIED_PASSED_ON_RERUN, f"{', '.join(targets)} passed on the re-run"
    failed = [t for t in targets if per_test.get(t) == "failed"]
    if failed:
        return FAILED_AGAIN, f"failed again on the re-run: {', '.join(failed)}"
    return FAILED_AGAIN, f"not seen passing in the re-run's log: {', '.join(t for t in targets)}"
