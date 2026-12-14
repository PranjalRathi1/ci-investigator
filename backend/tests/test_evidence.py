"""The evidence gate: every rule, the LLM-proposes / rules-decide contract, and run #18 end to end."""

import asyncio
import json

import pytest
from langchain_core.messages import HumanMessage

from app.agent.schemas import TestDiagnosis
from app.mcp_server.log_cache import LogCache
from app.mcp_server.tool_cache import MemoryToolCache, cached_run_tool
from app.rules.evidence import (
    MAX_IMPORT_FILES,
    RECOMMENDED_ACTIONS,
    EvidenceSource,
    ImportGraph,
    SubjectFacts,
    Change,
    build_import_graph,
    classify_change,
    compare_versions,
    decide,
    gather_facts,
    import_statements,
    imports_from_code,
)
from tests.agent_harness import (
    CART,
    DEMO_CART,
    DEMO_RUN_URL,
    NOTIFY,
    SHA3,
    Harness,
    demo_agent_steps,
    demo_diagnosis,
    demo_history_github,
    demo_run7_agent_steps,
    demo_run7_diagnosis,
    run,
    run18_agent_steps,
    run18_diagnosis,
    run18_github,
    setup_failure_github,
)
from tests.fake_github import OWNER, REPO, FakeGitHub
from tests.fake_llm import FakeScript

GREEN_RUN = 102
GREEN_TIME = "2026-12-01T10:10:00+00:00"
CART_FILE, NOTIFY_FILE = "tests/test_cart.py", "tests/test_notifications.py"


def proposal(cls, file=None, sha=None, test_id=CART, alternatives=()) -> TestDiagnosis:
    return TestDiagnosis(test_id=test_id, proposed_classification=cls, suspected_commit_sha=sha,
                         suspected_file=file, suspected_lines={"start": 20, "end": 23} if file else None,
                         explanation="because", evidence_used=["compare_commits"],
                         alternatives_considered=list(alternatives))


def failure(sha: str, changed=(), complete=True) -> dict:
    """One entry of get_test_history's changes_before_failures."""
    return {"sha": sha, "run_id": 1, "attempt": 1, "previous_pass": {"run_id": 0, "attempt": 1, "sha": "f" * 40},
            "changed_py_files": list(changed), "changed_py_files_total": len(changed), "complete": complete}


def history(*, failures=None, passed=9, same_sha=False, changed=False, streak=3, then="failed") -> dict:
    """``failures``: one entry per failed commit (default: this run, explained by its shop/cart.py change).
    ``streak``: passing runs up to the last green run (GREEN_RUN), then a run that ``then``."""
    failures = [failure(SHA3, ["shop/cart.py"])] if failures is None else failures
    attempts = [{"run_id": 118, "attempt": 1, "outcome": "failed"}]
    attempts += [{"run_id": GREEN_RUN - i, "attempt": 1, "outcome": "passed"} for i in range(streak)]
    if then:
        attempts.append({"run_id": GREEN_RUN - streak, "attempt": 1, "outcome": then})
    return {
        "same_sha_pass_and_fail": ([{"sha": "2" * 40, "passed_attempts": ["102#2"], "failed_attempts": ["102#1"],
                                     "comparable": True, "same_job_names": ["test"]}] if same_sha else []),
        "per_commit": {"commits_failed": len(failures), "commits_passed": passed},
        "test_file_change_in_window": {"changed": changed},
        "changes_before_failures": failures,
        "attempts": attempts,
    }


GREEN_SHA = "2" * 40


def compare(files=("shop/cart.py",), green=True) -> dict:
    return {"last_green_run": {"run_id": GREEN_RUN, "head_sha": GREEN_SHA, "created_at": GREEN_TIME} if green else None,
            "window": {"base_sha": GREEN_SHA, "head_sha": SHA3} if green else None,
            "files": [{"filename": f} for f in files], "commits": [{"sha": SHA3}],
            "message": None if green else "No green run: none of the earlier runs succeeded."}


def subject(test_id=CART, kind="test", step="Run tests") -> dict:
    return {"id": test_id, "kind": kind, "job_id": 1180, "job_name": "test (3.13)", "step_name": step}


def facts(**kw) -> SubjectFacts:
    """test_cart: shop/cart.py changed since the last green run, is in the traceback and imported."""
    base = dict(subject=subject(), failed_before_tests=False, tests_ran=True, excerpt_lines=["E   assert 14 == 15"],
                history=history(), compare=compare(), traceback_text="shop/cart.py:23: in total",
                imports=ImportGraph.direct(CART_FILE, ["shop.cart", "shop.cart.Cart"]))
    base.update(kw)
    return SubjectFacts(**base)


def flaky_facts(**kw) -> SubjectFacts:
    """test_notifications: nothing it imports changed since the last green run; 2 unexplained failures."""
    base = dict(subject=subject(NOTIFY), traceback_text="tests/test_notifications.py:7: AssertionError",
                imports=ImportGraph.direct(NOTIFY_FILE, ["shop.notifications"]),
                compare=compare(files=("shop/shipping.py",)),
                history=history(failures=[failure("a" * 40), failure("b" * 40)], passed=10))
    base.update(kw)
    return facts(**base)


def judge(f: SubjectFacts, p: TestDiagnosis | None):
    return decide(f, p, owner=OWNER, repo=REPO, head_sha=SHA3)


def check(finding, rule) -> bool:
    return next(c.passed for c in finding.rule_checks if c.rule == rule)


def detail(finding, rule) -> str:
    return next(c.detail for c in finding.rule_checks if c.rule == rule)


def reader(files: dict[str, str], reads: list[str] | None = None):
    """A get_file_snippet stand-in: numbered code, or None when the file does not exist."""
    async def read(path: str) -> str | None:
        if reads is not None:
            reads.append(path)
        text = files.get(path)
        return None if text is None else "\n".join(f"{i} | {line}" for i, line in enumerate(text.splitlines(), 1))
    return read


SHOP = {
    CART_FILE: "from decimal import Decimal\nimport pytest\nfrom shop.cart import Cart\n",
    "shop/__init__.py": '"""Shop."""\n',
    "shop/cart.py": "from decimal import Decimal\n\nfrom shop import pricing\n",
    "shop/pricing.py": "from decimal import Decimal, ROUND_HALF_UP\n",
}


def graph_of(files: dict[str, str], test_file=CART_FILE, known=frozenset({"shop/pricing.py"}), reads=None):
    return asyncio.run(build_import_graph(test_file, reader(files, reads), set(known)))


# ---------------------------------------------------------------- regression

def test_regression_high_when_every_condition_holds():
    f = judge(facts(), proposal("regression", "shop/cart.py", SHA3))
    assert (f.classification, f.confidence, f.recommended_action) == ("regression", "high", "fix")
    assert f.adjusted_reason is None
    assert f.suspected_commit_url == f"https://github.com/{OWNER}/{REPO}/commit/{SHA3}"
    assert f.suspected_file_url == f"https://github.com/{OWNER}/{REPO}/blob/{SHA3}/shop/cart.py#L20-L23"
    assert all(c.passed for c in f.rule_checks if c.rule.startswith("regression."))


def test_regression_claim_with_file_not_in_diff_is_downgraded():
    f = judge(facts(), proposal("regression", "shop/payment.py", SHA3))
    assert f.classification == "insufficient_evidence" and f.confidence is None
    assert f.recommended_action == "human review"
    assert not check(f, "regression.suspected_file_in_green_to_red_diff")
    assert f.adjusted_reason.startswith("Adjusted by evidence rules because shop/payment.py is not among")
    assert f.suspected_file is None  # no links for an unproven suspect


def test_regression_medium_when_file_is_in_diff_but_not_linked_to_the_test():
    f = judge(facts(traceback_text="tests/test_cart.py:5: AssertionError",
                    imports=ImportGraph.direct(CART_FILE, ["os"])),
              proposal("regression", "shop/cart.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "medium")
    assert not check(f, "regression.file_in_traceback_or_imported_by_test")


def test_import_alone_links_the_file_to_the_test():
    f = judge(facts(traceback_text="no paths here"), proposal("regression", "shop/cart.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "high")
    assert detail(f, "regression.file_in_traceback_or_imported_by_test") == \
        "shop/cart.py is imported by the test (test_cart.py → shop/cart.py)"


def test_a_transitive_import_links_the_file_and_the_chain_is_shown():
    """test_cart.py imports shop.cart, which imports shop.pricing: shop/pricing.py counts as imported."""
    f = judge(facts(compare=compare(files=("README.md", "shop/pricing.py")), traceback_text="no paths here",
                    imports=graph_of(SHOP)),
              proposal("regression", "shop/pricing.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "high")
    assert detail(f, "regression.file_in_traceback_or_imported_by_test") == \
        "shop/pricing.py is imported by the test (test_cart.py → shop/cart.py → shop/pricing.py)"
    # with direct imports only (the old rule), the same facts gave medium
    old = judge(facts(compare=compare(files=("shop/pricing.py",)), traceback_text="no paths here",
                      imports=ImportGraph.direct(CART_FILE, ["shop.cart", "shop.cart.Cart"])),
                proposal("regression", "shop/pricing.py", SHA3))
    assert (old.classification, old.confidence) == ("regression", "medium")


def test_import_graph_reads_only_repo_modules_and_is_depth_limited_and_cycle_safe():
    files = {
        CART_FILE: "import os\nimport requests\nfrom shop.a import x\n",
        "shop/a.py": "from . import b\nfrom shop.z import q\n",      # relative import; shop.z is in no file
        "shop/__init__.py": "",
        "shop/b.py": "import shop.c\nimport shop.a\n",              # a cycle back to shop.a
        "shop/c.py": "import shop.d\n",                              # depth 3: shop.d is matched, not read
        "shop/d.py": "import shop.e\n",
    }
    reads: list[str] = []
    graph = graph_of(files, known={"shop/b.py"}, reads=reads)
    assert graph.chain_to("shop/c.py") == [CART_FILE, "shop/a.py", "shop/b.py", "shop/c.py"]
    assert graph.chain_to("shop/d.py") is None  # 4 imports deep
    assert graph.chain_to("os.py") is None and "requests" not in graph.modules  # stdlib, third-party: not followed
    assert "shop/d.py" not in reads and not any(r.startswith(("os", "requests")) for r in reads)
    assert len(reads) == len(set(reads))  # every file read once, the cycle included
    assert graph.complete

    many = {CART_FILE: "\n".join(f"import shop.m{i}" for i in range(20))}
    reads = []
    capped = graph_of(many, known={"shop/x.py"}, reads=reads)
    assert len(reads) == MAX_IMPORT_FILES and not capped.complete
    assert "shop.m19" in capped.modules  # not read, still matched by name


def test_relative_imports_resolve_against_the_file():
    code = "1 | from . import pricing\n2 | from .tax import rate\n3 | from ..util import helper\n4 | import json"
    # ..util from shop/cart.py would climb past the top-level package: Python refuses it, so do we
    assert import_statements(code, "shop/cart.py") == [("shop", ["pricing"]), ("shop.tax", ["rate"]), ("json", [])]
    assert import_statements(code, "src/shop/sub/cart.py")[:3] == [
        ("shop.sub", ["pricing"]), ("shop.sub.tax", ["rate"]), ("shop.util", ["helper"])]


def test_regression_not_high_without_a_green_streak():
    f = judge(facts(history=history(streak=2)), proposal("regression", "shop/cart.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "medium")
    assert not check(f, "regression.stable_before_window")
    assert detail(f, "regression.stable_before_window").startswith("passed in 2 consecutive runs")


def test_an_earlier_fixed_failure_does_not_block_a_regression():
    """Before: any failure at or before the last green run disqualified it. Now: a green streak of 3."""
    f = judge(facts(history=history(streak=3, then="failed")), proposal("regression", "shop/cart.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "high")
    assert detail(f, "regression.stable_before_window") == (
        "passed in 3 consecutive runs up to the last green run (at least 3 needed); before that it failed in run 99")


def test_regression_without_a_green_run_is_insufficient():
    f = judge(facts(compare=compare(green=False)), proposal("regression", "shop/cart.py", SHA3))
    assert f.classification == "insufficient_evidence"
    assert not check(f, "regression.last_green_run_exists")


def test_hallucinated_commit_gets_no_link_but_does_not_change_the_class():
    f = judge(facts(), proposal("regression", "shop/cart.py", "f" * 40))
    assert (f.classification, f.confidence) == ("regression", "high")
    assert f.suspected_commit_url is None and f.suspected_file_url


# ---------------------------------------------------------------- environment

def test_install_step_failure_is_environment_whatever_the_llm_says():
    f = judge(facts(subject=subject("job test (3.13): Install", kind="job", step="Install"),
                    failed_before_tests=True, tests_ran=False, history=None, compare=None),
              proposal("regression", "shop/cart.py", SHA3, test_id="job test (3.13): Install"))
    assert (f.classification, f.confidence) == ("environment", "high")
    # no setup diagnosis here (no pip error, no diff): still an instruction, never "explain the setup problem"
    assert f.recommended_action == "Fix the setup step that failed (its error is in the log), then run the checks again."
    assert "setup/install" in f.adjusted_reason


@pytest.mark.parametrize("line", [
    "ERROR: Could not find a version that satisfies the requirement nopkg==9.9",
    "ERROR: ResolutionImpossible: for help visit https://pip.pypa.io",
    "OSError: [Errno 28] No space left on device",
    "WARNING: Retrying ... Connection to pypi.org timed out",
])
def test_setup_error_patterns_mean_environment(line):
    f = judge(facts(excerpt_lines=[line]), proposal("flaky"))
    assert f.classification == "environment" and check(f, "environment.setup_error_pattern")


def test_module_not_found_counts_only_when_tests_did_not_run():
    line = "ModuleNotFoundError: No module named 'requests'"
    during_tests = judge(facts(excerpt_lines=[line]), proposal("regression", "shop/cart.py", SHA3))
    assert during_tests.classification == "regression"
    during_setup = judge(facts(excerpt_lines=[line], tests_ran=False, subject=subject(kind="job")), None)
    assert during_setup.classification == "environment"


def test_environment_claim_without_setup_failure_is_insufficient():
    f = judge(facts(), proposal("environment"))
    assert f.classification == "insufficient_evidence" and "no setup/install failure" in f.adjusted_reason


SITE = "/opt/hostedtoolcache/Python/3.10.22/x64/lib/python3.10/site-packages"
DRIFT_TRACEBACK = (f"tests/test_cart.py:7: \n{SITE}/trustme/__init__.py:412: in issue_cert\n"
                   f"E       ValueError: general_names must be a non-empty list\n"
                   f"{SITE}/cryptography/x509/extensions.py:1674: ValueError")


def test_error_inside_an_installed_package_with_a_linked_change_is_not_environment():
    """The traceback ends in site-packages, but shop/cart.py (imported by the test) changed since the last
    green run: the drift rule never applies, and the regression rule keeps its precedence."""
    f = judge(facts(traceback_text=DRIFT_TRACEBACK), proposal("environment"))
    assert (f.classification, f.confidence, f.dependency_drift) == ("insufficient_evidence", None, None)
    assert not check(f, "environment.installed_package_error")
    assert "shop/cart.py changed since the last green run and is imported by the test" in f.adjusted_reason
    f = judge(facts(traceback_text=DRIFT_TRACEBACK), proposal("regression", "shop/cart.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "high")


def test_error_inside_an_installed_package_with_no_linked_change_is_environment_medium():
    f = judge(facts(traceback_text=DRIFT_TRACEBACK, compare=compare(files=("README.md",)),
                    history=history(failures=[failure(SHA3)])), proposal("environment"))
    assert (f.classification, f.confidence, f.adjusted_reason) == ("environment", "medium", None)
    assert next(c.detail for c in f.rule_checks if c.rule == "environment.installed_package_error") == ("raised inside cryptography (called from trustme); no linked project code "
                                       "changed since the last green run")
    assert f.recommended_action == "Pin cryptography to a version that worked, or upgrade the helper (trustme)."
    # never raised: without the AI's environment proposal the rule changes nothing
    assert judge(facts(traceback_text=DRIFT_TRACEBACK, compare=compare(files=("README.md",))),
                 None).classification == "insufficient_evidence"


@pytest.mark.parametrize("traceback_text, why", [
    ("tests/test_cart.py:7: AssertionError", "not inside an installed package"),
    (f"{SITE}/_pytest/python.py:160: Failed", "test framework"),
    (f"{SITE}/shop/cart.py:23: ValueError", "this repository's own code"),
])
def test_installed_package_rule_needs_a_third_party_frame_last(traceback_text, why):
    f = judge(facts(traceback_text=traceback_text, compare=compare(files=("README.md",))), proposal("environment"))
    assert f.classification == "insufficient_evidence" and why in f.adjusted_reason


# ---------------------------------------------------------------- flaky

def test_same_commit_pass_and_fail_is_flaky_high():
    f = judge(flaky_facts(history=history(failures=[failure("2" * 40)], same_sha=True)),
              proposal("flaky", test_id=NOTIFY))
    assert (f.classification, f.confidence, f.recommended_action) == ("flaky", "high", "rerun")


def test_same_commit_pass_and_fail_overrides_an_unlinked_regression_claim():
    f = judge(flaky_facts(history=history(failures=[failure("2" * 40)], same_sha=True)),
              proposal("regression", "shop/shipping.py", SHA3, test_id=NOTIFY))
    assert (f.classification, f.confidence) == ("flaky", "high")
    assert "same commit" in f.adjusted_reason


@pytest.mark.parametrize("proposed", ["flaky", "suspected_flaky", "regression", None])
def test_flaky_is_never_accepted_for_a_test_that_qualifies_as_a_regression(proposed):
    """test_cart: a linked file changed since the last green run. Even with a pass and a fail on one
    commit and two failures at a flaky-looking rate, the gate never returns flaky for it."""
    looks_flaky = history(failures=[failure(SHA3, ["shop/cart.py"]), failure("2" * 40)], same_sha=True, passed=8)
    p = proposal(proposed, "shop/cart.py" if proposed == "regression" else None) if proposed else None
    f = judge(facts(history=looks_flaky), p)
    assert (f.classification, f.confidence) == ("regression", "high")
    assert f.suspected_file == "shop/cart.py" and f.recommended_action == "fix"
    if proposed != "regression":
        assert "qualifies as a regression (high confidence)" in f.adjusted_reason


def test_the_veto_finds_the_linked_file_when_the_ai_named_another():
    f = judge(facts(history=history(same_sha=True)), proposal("regression", "shop/payment.py", SHA3))
    assert (f.classification, f.suspected_file) == ("regression", "shop/cart.py")
    assert "(found by the evidence rules)" in detail(f, "regression.suspected_file_in_green_to_red_diff")


def test_flaky_medium_needs_two_unexplained_commits_a_moderate_rate_and_an_unchanged_test_file():
    ok = judge(flaky_facts(), proposal("flaky", test_id=NOTIFY))
    assert (ok.classification, ok.confidence) == ("flaky", "medium")
    assert detail(ok, "flaky.unexplained_failures_on_2_or_more_commits") == "2 of 2 failures unexplained by code changes"
    assert detail(ok, "flaky.failure_rate_5_to_60_percent").startswith("unexplained failures on 2 of 12 commits (17%)")
    eight = [failure(f"{i}" * 40) for i in range(8)]
    too_often = judge(flaky_facts(history=history(failures=eight, passed=2)), proposal("flaky", test_id=NOTIFY))
    assert too_often.classification == "insufficient_evidence"
    test_changed = judge(flaky_facts(history=history(failures=[failure("a" * 40), failure("b" * 40)], changed=True)),
                         proposal("flaky", test_id=NOTIFY))
    assert test_changed.classification == "insufficient_evidence"
    assert not check(test_changed, "flaky.test_file_unchanged")


def test_run7_like_failure_explained_by_its_imported_module_is_not_counted_but_the_test_stays_flaky():
    """Like the demo's run #7: a commit changed the module the flaky test imports and the test failed
    there. That failure is explained by a code change and left out; two other failures are not."""
    run7 = [failure("a" * 40), failure("7" * 40, ["shop/notifications.py"]), failure("c" * 40)]
    f = judge(flaky_facts(history=history(failures=run7, passed=10)), proposal("flaky", test_id=NOTIFY))
    assert (f.classification, f.confidence) == ("flaky", "medium")
    assert detail(f, "flaky.unexplained_failures_on_2_or_more_commits") == (
        "2 of 3 failures unexplained by code changes; explained: 7777777 (shop/notifications.py changed since "
        "the test last passed)")
    assert detail(f, "flaky.failure_rate_5_to_60_percent").startswith("unexplained failures on 2 of 12 commits")
    # with a pass and a fail on one commit as well: high
    high = judge(flaky_facts(history=history(failures=run7, passed=10, same_sha=True)), proposal("flaky", test_id=NOTIFY))
    assert (high.classification, high.confidence) == ("flaky", "high")
    # the explained failure really is excluded: with only one other failure the test is not shown flaky
    one_other = judge(flaky_facts(history=history(failures=run7[:2], passed=10)), proposal("flaky", test_id=NOTIFY))
    assert (one_other.classification, one_other.confidence) == ("suspected_flaky", "low")


def test_a_failure_is_explained_through_a_transitive_import_too():
    files = {NOTIFY_FILE: "from shop.notifications import send\n", "shop/notifications.py": "from shop import queue\n",
             "shop/__init__.py": ""}
    graph = graph_of(files, test_file=NOTIFY_FILE, known={"shop/queue.py"})
    fails = [failure("a" * 40), failure("b" * 40), failure("c" * 40, ["shop/queue.py"])]
    f = judge(flaky_facts(imports=graph, history=history(failures=fails, passed=10)), proposal("flaky", test_id=NOTIFY))
    assert detail(f, "flaky.unexplained_failures_on_2_or_more_commits").startswith("2 of 3 failures unexplained")


def test_a_regressions_failures_no_longer_satisfy_the_flaky_rule():
    """Two failures on different commits at 2/10, test file unchanged: the old rule said flaky (medium).
    Both are explained by shop/cart.py changes, so now nothing flaky is left (no green run: no veto)."""
    both_explained = [failure(SHA3, ["shop/cart.py"]), failure("9" * 40, ["shop/cart.py"])]
    f = judge(facts(history=history(failures=both_explained, passed=8), compare=compare(green=False)),
              proposal("flaky"))
    assert f.classification == "insufficient_evidence"
    assert detail(f, "flaky.unexplained_failures_on_2_or_more_commits").startswith("0 of 2 failures unexplained")
    assert "every failure in the history is explained by a functional change" in f.adjusted_reason


def test_failures_that_could_not_be_checked_are_not_counted_as_unexplained():
    unknown = [failure("a" * 40), {**failure("b" * 40, ["x.py"] * 3), "complete": False},
               {**failure("c" * 40), "changed_py_files": None}]
    f = judge(flaky_facts(history=history(failures=unknown, passed=10)), proposal("flaky", test_id=NOTIFY))
    assert detail(f, "flaky.unexplained_failures_on_2_or_more_commits") == (
        "1 of 3 failures unexplained by code changes; 2 could not be checked")
    assert f.classification == "insufficient_evidence"


def test_single_unexplained_failure_claimed_flaky_is_suspected_flaky_low():
    f = judge(flaky_facts(history=history(failures=[failure("a" * 40)])), proposal("flaky", test_id=NOTIFY))
    assert (f.classification, f.confidence, f.recommended_action) == ("suspected_flaky", "low", "rerun")
    assert "only one failure is not explained" in f.adjusted_reason


def test_suspected_flaky_is_never_raised_to_flaky():
    f = judge(flaky_facts(history=history(failures=[failure("a" * 40), failure("2" * 40)], same_sha=True)),
              proposal("suspected_flaky", test_id=NOTIFY))
    assert (f.classification, f.confidence) == ("suspected_flaky", "low")


def test_insufficient_proposal_is_never_raised():
    f = judge(flaky_facts(history=history(failures=[failure("2" * 40)], same_sha=True)),
              proposal("insufficient_evidence", test_id=NOTIFY))
    assert f.classification == "insufficient_evidence"


def test_without_a_proposal_only_self_evident_facts_count():
    assert judge(flaky_facts(), None).classification == "insufficient_evidence"
    assert judge(flaky_facts(history=history(failures=[failure("2" * 40)], same_sha=True)), None).classification == "flaky"
    assert judge(facts(history=history(same_sha=True)), None).classification == "regression"  # never flaky


def test_every_class_has_a_recommended_action():
    assert set(RECOMMENDED_ACTIONS) == {"regression", "flaky", "suspected_flaky", "environment", "insufficient_evidence"}


def test_imports_are_read_from_numbered_partial_code_with_ast():
    code = "\n".join([
        " 1 | import os, json as j",
        " 2 | from shop.cart import (",
        " 3 |     Cart,",
        " 4 |     total,",
        " 5 | )",
        " 6 | from . import helpers",
        " 7 | def test_x(:",  # cut-off / invalid code elsewhere does not matter
    ])
    assert imports_from_code(code) == ["os", "json", "shop.cart", "shop.cart.Cart", "shop.cart.total"]


def test_alternatives_considered_are_capped_and_reach_the_finding():
    long_reason = " ".join(["word"] * 40)
    p = proposal("regression", "shop/cart.py", SHA3, alternatives=[
        {"classification": "regression", "why_rejected": "same as the proposal: dropped"},
        {"classification": "flaky", "why_rejected": long_reason},
        {"classification": "flaky", "why_rejected": "a duplicate class: dropped"},
        {"classification": "environment", "why_rejected": "setup passed"},
        {"classification": "insufficient_evidence", "why_rejected": "a third one: dropped"},
    ])
    assert [a.classification for a in p.alternatives_considered] == ["flaky", "environment"]
    assert len(p.alternatives_considered[0].why_rejected.split()) == 26  # 25 words + "…"
    f = judge(facts(), p)
    assert f.alternatives_considered == p.alternatives_considered


# ---------------------------------------------------------------- behaviour-neutral changes

PRICING_OK = ('"""Prices."""\n\nfrom decimal import Decimal, ROUND_HALF_UP\n\n\ndef tax(amount, rate):\n'
              '    """Tax, rounded half up."""\n'
              '    return (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)\n')
PRICING_BROKEN = PRICING_OK.replace(", rounding=ROUND_HALF_UP", "")  # what the real run #18 changed
NOTIFY_OLD = ('"""Order notifications sent through a (simulated) message queue."""\n\nimport random\n\n\n'
              'class Queue:\n    """A queue."""\n\n    async def send(self):\n        """Send it."""\n'
              '        return random.random() > 0.3\n')
NEUTRAL = Change(False, "docstring only: behaviour-neutral")
CODE_CHANGED = Change(True, "the code differs, not only docstrings")
UNPARSABLE = Change(True, "not parsable as Python: treated as functional")


@pytest.mark.parametrize("after, expected", [
    # the real run #7: the module docstring was reworded
    (NOTIFY_OLD.replace("notifications sent through a (simulated)", "notifications, sent through a simulated"),
     NEUTRAL),
    (NOTIFY_OLD.replace("A queue.", "A FIFO queue."), NEUTRAL),  # class docstring
    (NOTIFY_OLD.replace('"""Send it."""', '"""Send it, maybe."""'), NEUTRAL),  # (async) function docstring
    (NOTIFY_OLD.replace('        """Send it."""\n', ""), NEUTRAL),  # a docstring removed
    (NOTIFY_OLD.replace("import random\n", "import random  # stdlib\n\n# the queue\n"),
     Change(False, "comments or formatting only: behaviour-neutral")),
    (NOTIFY_OLD.replace("0.3", "0.4"), CODE_CHANGED),
    # a string that is not the first statement is not a docstring: it stays in the comparison
    (NOTIFY_OLD.replace('    """A queue."""\n', '    """A queue."""\n    "not a docstring"\n'), CODE_CHANGED),
    (NOTIFY_OLD + "def broken(:\n", UNPARSABLE),
])
def test_a_change_is_classified_by_comparing_asts_without_docstrings(after, expected):
    assert classify_change(NOTIFY_OLD, after) == expected


def test_the_run18_pricing_change_is_functional_and_unparsable_files_count_as_functional():
    assert classify_change(PRICING_OK, PRICING_BROKEN) == CODE_CHANGED
    assert classify_change("def f(:\n", "def f(:\n    # a comment\n") == UNPARSABLE  # can't show it's neutral


def pricing_facts(change: Change | None) -> SubjectFacts:
    """test_cart, where shop/pricing.py (imported by the test) changed since the last green run."""
    return facts(compare=compare(files=("shop/pricing.py",)),
                 imports=ImportGraph.direct(CART_FILE, ["shop.cart", "shop.pricing"]),
                 changes={("shop/pricing.py", GREEN_SHA, SHA3): change} if change else {})


def test_a_functional_change_keeps_the_regression_high():
    f = judge(pricing_facts(classify_change(PRICING_OK, PRICING_BROKEN)), proposal("regression", "shop/pricing.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "high")
    assert detail(f, "regression.suspected_file_in_green_to_red_diff") == (
        "shop/pricing.py changed between the last green run and this run (the code differs, not only docstrings)")


def test_a_file_that_does_not_parse_is_treated_as_a_functional_change():
    broken = classify_change(PRICING_OK, PRICING_OK + "def oops(:\n")
    f = judge(pricing_facts(broken), proposal("regression", "shop/pricing.py", SHA3))
    assert (f.classification, f.confidence) == ("regression", "high")
    assert detail(f, "regression.suspected_file_in_green_to_red_diff").endswith(
        "(not parsable as Python: treated as functional)")
    # and it explains a failure, like any functional change
    fails = [failure("a" * 40), failure("b" * 40), failure("c" * 40, ["shop/notifications.py"])]
    flaky = judge(flaky_facts(history=history(failures=fails, passed=10),
                              changes={("shop/notifications.py", "f" * 40, "c" * 40): broken}),
                  proposal("flaky", test_id=NOTIFY))
    assert detail(flaky, "flaky.unexplained_failures_on_2_or_more_commits").startswith(
        "2 of 3 failures unexplained by code changes; explained: ccccccc")


def test_a_docstring_only_change_is_no_regression():
    f = judge(pricing_facts(NEUTRAL), proposal("regression", "shop/pricing.py", SHA3))
    assert f.classification == "insufficient_evidence"
    assert f.adjusted_reason == ("Adjusted by evidence rules because shop/pricing.py changed (docstring only: "
                                 "behaviour-neutral): no functional change since the last green run.")


def test_the_veto_skips_a_behaviour_neutral_change_and_finds_the_functional_one():
    f = facts(compare=compare(files=("shop/cart.py", "shop/pricing.py")),  # cart.py is also in the traceback
              imports=ImportGraph.direct(CART_FILE, ["shop.cart", "shop.pricing"]),
              changes={("shop/cart.py", GREEN_SHA, SHA3): NEUTRAL,
                       ("shop/pricing.py", GREEN_SHA, SHA3): classify_change(PRICING_OK, PRICING_BROKEN)})
    finding = judge(f, proposal("flaky"))
    assert (finding.classification, finding.suspected_file) == ("regression", "shop/pricing.py")


def run7_facts(change: Change | None) -> SubjectFacts:
    """Run #7 investigated directly: since the last green run only shop/notifications.py changed (the
    test imports it), and the test failed on 2 earlier commits that no code change explains."""
    this_run = {**failure(SHA3, ["shop/notifications.py"]),
                "previous_pass": {"run_id": GREEN_RUN, "attempt": 1, "sha": GREEN_SHA}}
    return flaky_facts(compare=compare(files=("shop/notifications.py",)),
                       history=history(failures=[this_run, failure("a" * 40), failure("b" * 40)], passed=10),
                       changes={("shop/notifications.py", GREEN_SHA, SHA3): change} if change else {})


def test_run7_investigated_directly_its_docstring_change_is_no_regression_and_the_test_is_flaky():
    f = judge(run7_facts(NEUTRAL), proposal("flaky", test_id=NOTIFY))
    assert (f.classification, f.confidence, f.adjusted_reason) == ("flaky", "medium", None)
    assert detail(f, "regression.suspected_file_in_green_to_red_diff") == (
        "shop/notifications.py (found by the evidence rules) changed (docstring only: behaviour-neutral): "
        "no functional change since the last green run")
    assert detail(f, "flaky.unexplained_failures_on_2_or_more_commits") == (
        "3 of 3 failures unexplained by code changes; at 3333333 shop/notifications.py changed "
        "(docstring only: behaviour-neutral)")
    # before: any change counted, so the module's docstring edit made the test a regression (the veto)
    assert judge(run7_facts(None), proposal("flaky", test_id=NOTIFY)).classification == "regression"
    # nor does the AI get a regression by naming the docstring edit
    claim = judge(run7_facts(NEUTRAL), proposal("regression", "shop/notifications.py", SHA3, test_id=NOTIFY))
    assert claim.classification == "insufficient_evidence" and "docstring only" in claim.adjusted_reason


def test_file_versions_are_read_whole_through_the_tool_cache():
    base, doc, late, huge, missing = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)
    long_file = NOTIFY_OLD + "".join(f"\n\ndef f{i}():\n    return {i}\n" for i in range(70))  # 2 pages
    fake = FakeGitHub()
    fake.files.update({("shop/n.py", base): long_file,
                       ("shop/n.py", doc): long_file.replace("A queue.", "A FIFO queue."),
                       ("shop/n.py", late): long_file.replace("return 69", "return 70"),  # on page 2
                       ("shop/n.py", huge): "x = 1\n" * 700})
    tool_cache, hits = MemoryToolCache(), []

    async def fetch(tool: str, args: dict) -> dict | None:
        text, is_error, hit = await cached_run_tool(tool, args, lambda: fake, LogCache(), tool_cache)
        hits.append(hit)
        return None if is_error else json.loads(text)

    async def scenario():
        f = SubjectFacts(subject=subject())
        source = EvidenceSource(OWNER, REPO, [], fetch)
        out = [await compare_versions(source, "shop/n.py", base, head) for head in (doc, late, huge, missing)]
        out.append(await compare_versions(source, "shop/n.py", base, doc, status="added"))
        source.attribute(f)  # every request here belongs to f
        first = list(hits)
        again = await compare_versions(EvidenceSource(OWNER, REPO, [], fetch), "shop/n.py", base, doc)
        return out, f.fetched_by_verifier, first, again

    out, fetched, first, again = run(scenario())
    assert out == [NEUTRAL, CODE_CHANGED, Change(True, "too long to compare (700 lines): treated as functional"),
                   Change(True, "could not be read at eeeeeee: treated as functional"),
                   Change(True, "added: treated as functional")]
    assert fetched == ["get_file_snippet"] * 8  # base x2 pages (read once), doc x2, late x2, huge, missing
    assert not any(first)
    assert again == NEUTRAL and all(hits[len(first):]) and len(hits) == len(first) + 4  # from the tool cache


def test_parallel_fetches_give_the_sequential_results_and_order():
    """The gate's fetches run up to 4 at a time; with random delays the facts, the finding and the order of
    the fetches (the order fetched_by_verifier lists them in) equal a strictly sequential run."""
    import random

    sha = "18" * 20
    subject = {"id": DEMO_CART, "kind": "test", "job_id": 3181, "job_name": "test (3.13)", "step_name": "Run tests"}
    job = {"job_id": 3181, "failed_before_tests": False, "tests_ran": True, "excerpt_lines": []}
    proposal = TestDiagnosis.model_validate(demo_diagnosis()[0])

    async def judge(max_concurrent: int, seed: int):
        fake, rng = demo_history_github(), random.Random(seed)
        in_flight, peak = 0, 0

        async def fetch(tool: str, args: dict) -> dict | None:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(rng.random() / 200)
            text, is_error, _ = await cached_run_tool(tool, args, lambda: fake, LogCache(), None)
            in_flight -= 1
            return None if is_error else json.loads(text)

        source = EvidenceSource(OWNER, REPO, [], fetch, max_concurrent=max_concurrent)
        facts = await gather_facts(subject, job, {"head_sha": sha}, proposal, source, 318)
        finding = decide(facts, proposal, owner=OWNER, repo=REPO, head_sha=sha)
        return facts.verifier_calls, facts.changes, finding.model_dump(), peak

    sequential = run(judge(1, 0))
    assert sequential[3] == 1
    for seed in range(3):
        parallel = run(judge(4, seed))
        assert parallel[:3] == sequential[:3]
        assert 1 < parallel[3] <= 4
    calls = [tool for tool, _ in sequential[0]]
    assert calls[:3] == ["get_test_history", "compare_commits", "get_log_excerpt"]
    assert sequential[2]["classification"] == "regression" and sequential[2]["confidence"] == "high"


# ---------------------------------------------------------------- end to end through the graph

def test_run18_regression_and_flaky_in_the_same_run(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store)

    inv_id = run(scenario())
    assert store.status(inv_id) == "completed"
    findings = {f["test_id"]: f for f in store.payloads(inv_id, "report")[0]["findings"]}
    assert (findings[CART]["classification"], findings[CART]["confidence"]) == ("regression", "high")
    assert (findings[NOTIFY]["classification"], findings[NOTIFY]["confidence"]) == ("flaky", "high")
    assert findings[CART]["suspected_commit_sha"] == SHA3
    # the agent never asked for the traceback or the test file: the verifier fetched them
    assert set(findings[CART]["fetched_by_verifier"]) == {"get_log_excerpt", "get_file_snippet"}
    checks = store.payloads(inv_id, "evidence_check")
    assert [c["test_id"] for c in checks] == [CART, NOTIFY]
    assert all({"rule", "passed", "detail"} <= set(rc) for c in checks for rc in c["rule_checks"])
    assert checks[0]["alternatives_considered"] == run18_diagnosis()[0]["alternatives_considered"]


def investigate_demo(store, cart_classification="regression"):
    h = Harness(demo_history_github(), FakeScript(demo_agent_steps(), demo_diagnosis(cart_classification)))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=DEMO_RUN_URL)

    return h, run(scenario())


def test_demo_history_end_to_end(store):
    """FakeLLM through the whole graph on a history shaped like the real demo repo's runs #1..#18."""
    h, inv_id = investigate_demo(store)
    assert store.status(inv_id) == "completed"
    checks = {c["test_id"]: c for c in store.payloads(inv_id, "evidence_check")}
    cart, notify = checks[DEMO_CART], checks[NOTIFY]
    by_rule = {c["rule"]: c for c in cart["rule_checks"]}

    assert (cart["classification"], cart["confidence"]) == ("regression", "high")
    assert by_rule["regression.file_in_traceback_or_imported_by_test"]["detail"] == \
        "shop/pricing.py is imported by the test (test_cart.py → shop/cart.py → shop/pricing.py)"
    assert by_rule["regression.stable_before_window"]["detail"].startswith(
        "passed in 7 consecutive runs up to the last green run")  # #9..#17; #8 failed and was reverted
    assert by_rule["flaky.unexplained_failures_on_2_or_more_commits"]["detail"].startswith(
        "0 of 2 failures unexplained by code changes")
    assert cart["alternatives_considered"][0]["classification"] == "flaky"

    by_rule = {c["rule"]: c for c in notify["rule_checks"]}
    assert (notify["classification"], notify["confidence"]) == ("flaky", "high")
    assert by_rule["flaky.unexplained_failures_on_2_or_more_commits"]["detail"] == (
        "5 of 5 failures unexplained by code changes; at 0707070 shop/notifications.py changed "
        "(docstring only: behaviour-neutral)")
    assert by_rule["flaky.failure_rate_5_to_60_percent"]["detail"].startswith(
        "unexplained failures on 5 of 13 commits (38%)")
    # the regression's file really changed: #18 dropped ROUND_HALF_UP
    assert {c["rule"]: c for c in cart["rule_checks"]}["regression.suspected_file_in_green_to_red_diff"][
        "detail"].endswith("(the code differs, not only docstrings)")

    # item 5: the ingest facts are in the first message; the agent and the gate never asked for the summary
    first = next(m for m in h.script.prompts[0] if isinstance(m, HumanMessage)).content
    assert first.startswith("Already known from the ingest") and DEMO_CART in first and "'Run tests'" in first
    tools_called = [r["tool"] for r in store.payloads(inv_id, "tool_result")]
    assert "get_failed_run_summary" not in tools_called
    report = store.payloads(inv_id, "report")[0]
    assert {f["test_id"]: f["suspected_file"] for f in report["findings"]} == {DEMO_CART: "shop/pricing.py",
                                                                             NOTIFY: None}


def test_demo_history_flaky_proposal_for_the_regression_is_refused(store):
    _h, inv_id = investigate_demo(store, cart_classification="flaky")
    cart = next(f for f in store.payloads(inv_id, "report")[0]["findings"] if f["test_id"] == DEMO_CART)
    assert (cart["proposed_classification"], cart["classification"], cart["confidence"]) == \
        ("flaky", "regression", "high")
    assert cart["suspected_file"] == "shop/pricing.py" and cart["recommended_action"] == "fix"
    assert "never classified as flaky" in cart["adjusted_reason"]


def test_demo_run7_investigated_directly_is_flaky_not_a_regression(store):
    """Run #7 itself: its commit only reworded the docstring of shop/notifications.py, the module the
    failing test imports. Rules v2 made that a regression; now the change is behaviour-neutral, and the
    test's two unexplained failures (#2 and #7) make it flaky."""
    h = Harness(demo_history_github(), FakeScript(demo_run7_agent_steps(), demo_run7_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=f"https://github.com/{OWNER}/{REPO}/actions/runs/307")

    inv_id = run(scenario())
    (check,) = store.payloads(inv_id, "evidence_check")
    by_rule = {c["rule"]: c for c in check["rule_checks"]}
    assert (check["classification"], check["confidence"], check["adjusted_reason"]) == ("flaky", "medium", None)
    assert by_rule["regression.suspected_file_in_green_to_red_diff"]["detail"] == (
        "shop/notifications.py (found by the evidence rules) changed (docstring only: behaviour-neutral): "
        "no functional change since the last green run")
    assert by_rule["flaky.unexplained_failures_on_2_or_more_commits"]["detail"] == (
        "2 of 2 failures unexplained by code changes; at 0707070 shop/notifications.py changed "
        "(docstring only: behaviour-neutral)")
    verifier = [(r["tool"], r["cache_hit"]) for r in store.payloads(inv_id, "tool_result") if r.get("by") == "verifier"]
    assert verifier.count(("get_file_snippet", False)) >= 2  # both versions of the module, via the tool cache


def test_install_failure_run_is_environment_end_to_end(store):
    job_subject = "job test (3.13): Install"
    diagnosis = [{"test_id": job_subject, "proposed_classification": "regression", "suspected_commit_sha": None,
                  "suspected_file": "setup.py", "suspected_lines": None, "explanation": "x", "evidence_used": [],
                  "alternatives_considered": []}]
    h = Harness(setup_failure_github(), FakeScript([], diagnosis))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=f"https://github.com/{OWNER}/{REPO}/actions/runs/201")

    inv_id = run(scenario())
    (finding,) = store.payloads(inv_id, "report")[0]["findings"]
    assert (finding["test_id"], finding["kind"]) == (job_subject, "job")
    assert (finding["classification"], finding["confidence"]) == ("environment", "high")
    assert finding["adjusted_reason"]
