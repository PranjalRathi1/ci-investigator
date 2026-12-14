"""The evidence gate on recorded REAL tool outputs (tests/fixtures/*.json, written by
scripts/record_fixtures.py). Skipped when no fixture has been recorded. No network: every fact the
gate needs must be in the fixture.

The demo repo's history (ci-investigator-demo, runs #1..#18 on main):
- #8 (219b878) broke test_cart through shop/pricing.py; #9 reverted it. #18 (87358de) breaks it again.
- test_notifications is intentionally flaky. #7 (0c31098) changed shop/notifications.py, the module the
  test imports, and the test failed there: that failure is explained by a code change. #12 (0a3c6d5)
  failed on attempt 1 and passed on attempt 2 of the same commit.
"""

import asyncio
import json
from pathlib import Path

import pytest

from app.actions import policy
from app.agent.graph import build_subjects
from app.agent.plain import plain_summaries
from app.agent.schemas import TestDiagnosis
from app.rules.evidence import EvidenceSource, decide, gather_facts

FIXTURES = sorted((Path(__file__).parent / "fixtures").glob("*.json"))
RUN_18 = Path(__file__).parent / "fixtures" / "PranjalRathi1_ci-investigator-demo_48623161495.json"
RUN_14 = Path(__file__).parent / "fixtures" / "PranjalRathi1_ci-investigator-demo_48621408308.json"
DEMO_CART = "tests/test_cart.py::test_total_with_tax_on_half_cent_boundary"
DEMO_NOTIFY = "tests/test_notifications.py::test_order_confirmation_is_delivered"


def proposal_for(test_id: str, expected: dict | None) -> TestDiagnosis | None:
    if not expected:
        return None
    return TestDiagnosis(test_id=test_id, proposed_classification=expected["classification"],
                         suspected_commit_sha=None, suspected_file=expected.get("suspected_file"),
                         suspected_lines=None, explanation="fixture", evidence_used=[], alternatives_considered=[])


def detail(finding, rule: str) -> tuple[bool, str]:
    check = next(c for c in finding.rule_checks if c.rule == rule)
    return check.passed, check.detail


@pytest.mark.skipif(not FIXTURES, reason="no recorded fixtures (run scripts/record_fixtures.py)")
@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_gate_on_recorded_run(path):
    check_fixture(path)


@pytest.mark.skipif(not RUN_18.exists(), reason="run #18 fixture not recorded")
def test_run18_regression_high_with_import_chain_and_flaky_high():
    findings = {f.test_id: f for f in check_fixture(RUN_18)}
    cart, notify = findings[DEMO_CART], findings[DEMO_NOTIFY]

    assert (cart.classification, cart.confidence) == ("regression", "high")
    assert cart.suspected_file == "shop/pricing.py" and cart.adjusted_reason is None
    # #18 dropped ROUND_HALF_UP from calculate_tax: a functional change, not a docstring edit
    passed, text = detail(cart, "regression.suspected_file_in_green_to_red_diff")
    assert passed and text.endswith("changed between the last green run and this run "
                                    "(the code differs, not only docstrings)")
    passed, text = detail(cart, "regression.file_in_traceback_or_imported_by_test")
    assert passed and "test_cart.py → shop/cart.py → shop/pricing.py" in text
    # #8 failed and was reverted: no longer disqualifying. The test passed in #9..#17 (9 runs).
    passed, text = detail(cart, "regression.stable_before_window")
    assert passed and text.startswith("passed in 9 consecutive runs up to the last green run")
    # Both of its failures (#8, #18) are explained by shop/pricing.py changes: no flakiness at all.
    passed, text = detail(cart, "flaky.unexplained_failures_on_2_or_more_commits")
    assert not passed and text.startswith("0 of 2 failures unexplained by code changes")

    assert (notify.classification, notify.confidence) == ("flaky", "high")
    passed, text = detail(notify, "flaky.unexplained_failures_on_2_or_more_commits")
    # run #7 (0c31098) only reworded shop/notifications.py's docstring: it explains nothing
    assert passed and text == ("5 of 5 failures unexplained by code changes; at 0c31098 shop/notifications.py "
                               "changed (docstring only: behaviour-neutral)")
    assert not detail(notify, "regression.file_in_traceback_or_imported_by_test")[0]


@pytest.mark.skipif(not RUN_18.exists(), reason="run #18 fixture not recorded")
def test_run18_gate_refuses_flaky_for_the_regression():
    """The AI proposes flaky for test_cart (a real regression whose 2 failures used to satisfy the
    flaky rule): the gate returns the regression it proves, with the file it found itself."""
    findings = {f.test_id: f for f in check_fixture(RUN_18, override={DEMO_CART: {"classification": "flaky"}})}
    cart = findings[DEMO_CART]
    assert (cart.proposed_classification, cart.classification, cart.confidence) == ("flaky", "regression", "high")
    assert cart.suspected_file == "shop/pricing.py" and cart.recommended_action == "fix"
    assert "qualifies as a regression (high confidence)" in cart.adjusted_reason
    assert "test_cart.py → shop/cart.py → shop/pricing.py" in cart.adjusted_reason
    passed, text = detail(cart, "regression.suspected_file_in_green_to_red_diff")
    assert passed and "(found by the evidence rules)" in text
    # suspected_flaky is refused as well
    findings = {f.test_id: f for f in check_fixture(RUN_18, override={DEMO_CART: {"classification": "suspected_flaky"}})}
    assert findings[DEMO_CART].classification == "regression"


@pytest.mark.skipif(not RUN_14.exists(), reason="run #14 fixture not recorded")
def test_run14_flaky_and_the_run7_docstring_change_explains_nothing():
    (notify,) = check_fixture(RUN_14, override={DEMO_NOTIFY: {"classification": "flaky"}})
    assert (notify.classification, notify.confidence) == ("flaky", "high")  # #12 passed and failed on 0a3c6d5
    passed, text = detail(notify, "flaky.unexplained_failures_on_2_or_more_commits")
    assert passed and text == ("4 of 4 failures unexplained by code changes; at 0c31098 shop/notifications.py "
                               "changed (docstring only: behaviour-neutral)")
    passed, text = detail(notify, "flaky.failure_rate_5_to_60_percent")
    assert passed and text.startswith("unexplained failures on 4 of 14 commits (29%)")


REQUESTS = Path(__file__).parent / "fixtures" / "constructed" / "psf_requests_47872146660.json"
REQUESTS_TEST = "tests/test_requests.py::TestRequests::test_https_warnings"


def test_psf_requests_dependency_drift_is_environment_medium_with_no_action():
    """psf/requests run 47872146660 (constructed from its log lines): the fixture setup raised inside
    cryptography, called from trustme; only a ruff pre-commit bump changed. The AI said environment and the
    rules used to downgrade it (no install/setup failure). Now: environment, medium, no action, handover."""
    (finding,) = check_fixture(REQUESTS)
    assert (finding.test_id, finding.classification, finding.confidence) == (REQUESTS_TEST, "environment", "medium")
    assert finding.adjusted_reason is None and finding.setup_fix is None
    passed, text = detail(finding, "environment.installed_package_error")
    assert passed and text == ("raised inside cryptography (called from trustme); no linked project code changed "
                               "since the last green run")
    assert not detail(finding, "environment.failed_before_tests")[0]
    assert (finding.dependency_drift.package, finding.dependency_drift.via) == ("cryptography", "trustme")
    assert finding.recommended_action == "Pin cryptography to a version that worked, or upgrade the helper (trustme)."

    plan = policy.propose([finding.model_dump()], "actionable")
    assert (plan["kind"], plan["executable"], plan["tests"]) == (None, False, [])
    assert plan["human_check"] == [f"{REQUESTS_TEST}: a library the tests use changed, not the project's code. "
                                   "Pin cryptography to a version that worked, or upgrade the helper (trustme)."]

    (entry,), _notes = plain_summaries([finding.model_dump()], None, "", answered=False)
    assert entry["plain_summary"] == {
        "what_broke": "A library the tests use (cryptography, via trustme) behaves differently now; your code "
                      "didn't change.",
        "what_to_do": "Pin that library to a version that worked, or upgrade the helper (trustme).",
        "source": "template"}


def test_recorder_and_gate_work_together_offline(tmp_path, monkeypatch):
    """record_fixtures.py against the FakeGitHub's run #18, then the same check as for real fixtures."""
    from scripts import record_fixtures
    from tests.agent_harness import CART, NOTIFY, RUN_URL, run18_github

    fake = run18_github()
    monkeypatch.setattr(record_fixtures, "read_only_github", lambda: fake)
    monkeypatch.setattr(record_fixtures, "FIXTURES", tmp_path)
    expected = record_fixtures.parse_expect([f"{CART}=regression@shop/cart.py", f"{NOTIFY}=flaky"])
    path = asyncio.run(record_fixtures.record(RUN_URL, expected))
    assert path.parent == tmp_path
    findings = check_fixture(path)
    assert {f.test_id: (f.classification, f.confidence) for f in findings} == {
        CART: ("regression", "high"), NOTIFY: ("flaky", "high")}


def check_fixture(path: Path, override: dict | None = None) -> list:
    fixture = json.loads(path.read_text(encoding="utf-8"))
    facts = {"owner": fixture["owner"], "repo": fixture["repo"], "run_id": fixture["run_id"],
             "run": fixture["run"], "jobs": fixture["jobs"]}
    expectations = {**fixture["expected"], **(override or {})}
    missing: list[tuple[str, dict]] = []

    async def fetch(tool: str, args: dict):
        missing.append((tool, args))  # the fixture should contain everything
        return None

    async def judge_all():
        source = EvidenceSource(fixture["owner"], fixture["repo"], fixture["tool_results"], fetch)
        jobs = {j["job_id"]: j for j in fixture["jobs"]}
        out = []
        for subject in build_subjects(facts):
            expected = expectations.get(subject["id"])
            proposal = proposal_for(subject["id"], expected)
            gathered = await gather_facts(subject, jobs[subject["job_id"]], fixture["run"], proposal, source,
                                          fixture["run_id"])
            out.append((subject, expected, decide(gathered, proposal, owner=fixture["owner"], repo=fixture["repo"],
                                                  head_sha=fixture["run"]["head_sha"])))
        return out

    results = asyncio.run(judge_all())
    assert results, "the fixture has no failed job"
    assert missing == [], f"facts missing from the fixture: {missing}"
    for subject, expected, finding in results:
        assert finding.rule_checks, subject["id"]
        if expected and not override:
            assert finding.classification == expected["classification"], (subject["id"], finding.rule_checks)
        elif not expected:  # no proposal: only facts that need no AI may classify
            assert finding.classification in ("insufficient_evidence", "environment", "flaky", "regression")
    return [finding for _s, _e, finding in results]
