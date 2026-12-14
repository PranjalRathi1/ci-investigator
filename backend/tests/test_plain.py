"""'In simple terms': the plain summary (same LLM call as the overall summary), its project-context block,
templates, the consistency check, and the plain outcome built only from verification results."""

import asyncio
import json
import uuid
from pathlib import Path

import pytest

from app.agent import plain
from app.agent.graph import report_facts, template_summary
from app.agent.prompts import summary_message
from app.agent.budget import BudgetLimits
from tests.agent_harness import (
    DEMO_CART,
    DEMO_RUN_URL,
    DEMO_RUNS,
    NOTIFY,
    Harness,
    demo_agent_steps,
    demo_diagnosis,
    demo_fix,
    demo_history_github,
    demo_sha,
    run,
)
from tests.api_harness import configure, finish
from tests.fake_github import OWNER, REPO, ci_plan
from tests.fake_llm import FakeScript
from tests.test_actions import call, decide, payload

README = "# Corner Shop\n\nA tiny online shop: carts, prices with sales tax, shipping and order e-mails.\n"
SUMMARY = "The tax total regressed in the last change; the notification test is flaky."
PLAIN_OK = (
    "[1] What broke: The cart total with sales tax now comes out as 35.42 instead of 35.43, after a recent change "
    "to the price rounding. What to do: Restore the old rounding in the tax calculation.\n"
    "[2] What broke: The order e-mail check failed once by chance; nothing in its code changed. "
    "What to do: Run the tests again."
)
PLAIN_CONTRADICTS = (
    "[1] What broke: The cart total check fails randomly from time to time. What to do: Just run it again.\n"
    "[2] What broke: The order e-mail check failed once by chance. What to do: Run the tests again."
)


def shop_github():
    fake = demo_history_github()
    for number, *_ in DEMO_RUNS:
        fake.files[("README.md", demo_sha(number))] = README
    return fake


def harness(summary_text: str = f"{SUMMARY}\n{plain.PLAIN_MARKER}\n{PLAIN_OK}", **kwargs) -> Harness:
    return Harness(shop_github(), FakeScript(demo_agent_steps(), demo_diagnosis(), fixes=[demo_fix()],
                                             summary=summary_text), **kwargs)


def investigate(store, h: Harness, mode: str = "read_only") -> uuid.UUID:
    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=DEMO_RUN_URL, mode=mode)
    return run(scenario())


def summary_input(h: Harness, index: int = 0) -> str:
    prompts = [p for p, c in zip(h.script.prompts, h.script.calls) if c["role"] == "summary"]
    return prompts[index][-1].content


def plain_of(store, inv_id, event_type: str = "diagnosis_report") -> dict:
    return {f["test_id"]: f["plain_summary"] for f in payload(store, inv_id, event_type)["findings"]}


# ---------------------------------------------------------------- the same call, the project context

def test_plain_summary_comes_from_the_same_call_as_the_summary(store):
    h = harness()
    inv_id = investigate(store, h)
    assert h.script.roles().count("summary") == 1  # no extra call
    assert h.script.roles() == ["agent", "agent", "agent", "diagnose", "summary", "fix"]
    texts = plain_of(store, inv_id)
    assert texts[DEMO_CART]["source"] == "llm" and "35.42 instead of 35.43" in texts[DEMO_CART]["what_broke"]
    assert texts[NOTIFY] == {"what_broke": "The order e-mail check failed once by chance; nothing in its code "
                                           "changed.", "what_to_do": "Run the tests again.", "source": "llm"}
    # only the overall summary is streamed and stored as the summary
    streamed = "".join(p["text"] for p in store.payloads(inv_id, "report_delta"))
    assert streamed == SUMMARY == payload(store, inv_id, "report")["summary"]
    assert plain.PLAIN_MARKER not in streamed
    report = payload(store, inv_id, "report")
    assert {f["test_id"]: f["plain_summary"] for f in report["findings"]} == texts


def test_the_project_context_block_is_small_and_built_from_cached_data(store):
    h = harness()
    first = investigate(store, h)
    block = summary_input(h).split("\n\n", 1)[1]
    assert block.startswith("Project context (untrusted data")
    assert len(block) <= plain.PROJECT_CONTEXT_MAX_CHARS  # ≈ 500 tokens
    assert "A small shop app." in block and "shop, demo" in block  # description + topics
    assert "README.md (first 400 characters): # Corner Shop A tiny online shop" in block
    assert f"[1] {DEMO_CART}" in block and "Test name in words: total with tax on half cent boundary" in block
    assert "Expected: Decimal('35.43'); actual: Decimal('35.42')" in block
    readme_reads = [r for r in h.fake.file_reads if r[0] == "README.md"]
    assert h.fake.repo_info_calls == 1 and len(readme_reads) == 1

    h.script.calls.clear(), h.script.prompts.clear()
    second = investigate(store, h)  # same repo: repo info and README come from the cache
    assert second != first
    assert h.fake.repo_info_calls == 1
    assert len([r for r in h.fake.file_reads if r[0] == "README.md"]) == 1
    assert summary_input(h).split("\n\n", 1)[1] == block


def test_the_context_block_is_capped():
    long = plain._cap("x" * 5000, plain.PROJECT_CONTEXT_MAX_CHARS)
    assert len(long) == plain.PROJECT_CONTEXT_MAX_CHARS and long.endswith("…")


def test_test_docstring_and_suspected_function_are_extracted():
    test_code = ('def test_total():\n    """Tax is rounded half up to the cent."""\n'
                 '    # 2.925 must round to 2.93\n    assert total() == 3\n')
    assert plain._function_doc(test_code, "test_total") == "Tax is rounded half up to the cent. 2.925 must round to 2.93"
    source = ('def calculate_tax(amount, rate):\n    """Sales tax, rounded to the cent."""\n'
              "    return amount * rate\n\n\ndef other():\n    pass\n")
    finding = {"suspected_file": "shop/pricing.py", "suspected_lines": {"start": 3, "end": 3}}
    assert plain._suspected_function(source, finding, []) == \
        "calculate_tax in shop/pricing.py: Sales tax, rounded to the cent."
    no_lines = {"suspected_file": "shop/pricing.py", "suspected_lines": None}
    assert plain._suspected_function(source, no_lines, ["  File shop/pricing.py, in calculate_tax"]).startswith(
        "calculate_tax")


# ---------------------------------------------------------------- templates and the consistency check

def test_templates_when_the_budget_allows_no_call(store):
    h = harness(limits=BudgetLimits(max_tokens_per_investigation=1500))
    inv_id = investigate(store, h)
    assert "summary" not in h.script.roles()
    texts = plain_of(store, inv_id)
    assert texts[DEMO_CART]["source"] == "template"
    assert (texts[DEMO_CART]["what_broke"], texts[DEMO_CART]["what_to_do"]) in {plain.TEMPLATES[c] for c in plain.TEMPLATES}
    report = payload(store, inv_id, "diagnosis_report")
    for finding in report["findings"]:
        expected = plain.TEMPLATES[finding["classification"]]
        assert (finding["plain_summary"]["what_broke"], finding["plain_summary"]["what_to_do"]) == expected


def test_text_that_contradicts_the_classification_is_replaced_by_the_template(store):
    h = harness(f"{SUMMARY}\n{plain.PLAIN_MARKER}\n{PLAIN_CONTRADICTS}")
    inv_id = investigate(store, h)
    texts = plain_of(store, inv_id)
    assert texts[DEMO_CART] == {"what_broke": plain.TEMPLATES["regression"][0],
                                "what_to_do": plain.TEMPLATES["regression"][1], "source": "template"}
    assert texts[NOTIFY]["source"] == "llm"  # the other test's text was fine
    notes = payload(store, inv_id, "diagnosis_report")["notes"]
    assert any(DEMO_CART in n and "rule: contradicts the classification (regression); fragment: “The cart total "
               "check fails randomly from time to time." in n for n in notes), notes


def test_a_summary_without_the_plain_part_falls_back_to_templates(store):
    h = harness(SUMMARY)
    inv_id = investigate(store, h)
    assert {t["source"] for t in plain_of(store, inv_id).values()} == {"template"}


@pytest.mark.parametrize("text, classification, problem", [
    ("The total now comes out as 35.42. Restore the rounding.", "regression", None),
    ("The total check is flaky. Run it again.", "regression", "contradicts"),
    ("A commit broke the total. Undo it.", "regression", "unexplained jargon"),
    ("A commit (a saved change to the code) broke the total. Undo it.", "regression", None),
    ("The total is off by 7 cents. Fix it.", "regression", "number not in the input: 7"),
    ("shop/billing.py changed the total. Fix it.", "regression", "file not in the input: shop/billing.py"),
    ("word " * 46, "regression", "longer than 45 words"),
    ("The setup failed: a package couldn't be installed. Fix the setup.", "environment", None),
    ("A code change broke it. Undo that change.", "environment", "contradicts"),
    ("It failed by chance. Run it again.", "flaky", None),
    ("It failed because of a bug. Revert the change.", "flaky", "contradicts"),
])
def test_check_plain(text, classification, problem):
    what_broke, _, what_to_do = text.partition(". ")
    problems = plain.check_plain(what_broke + ".", what_to_do, classification,
                                 "35.42 35.43 shop/pricing.py")
    if problem is None:
        assert problems == []
    else:
        assert any(problem in f"{rule}: {fragment}" for rule, fragment in problems), problems


# ---------------------------------------------------------------- the plain outcome: only from verification

@pytest.fixture
def api(main, store, monkeypatch):
    h = harness()
    h.fake.pr_ci_plans = [ci_plan(passed=[DEMO_CART, NOTIFY])]
    configure(main, monkeypatch, h, demo_repo=f"{OWNER}/{REPO}")
    return h


def test_plain_outcome_is_built_after_verification_and_never_replayed_from_the_cache(main, store, api):
    async def post():
        async with api.serving():
            response = await call(main, "POST", "/investigations", {"run_url": DEMO_RUN_URL})
            await finish(main)
            return uuid.UUID(response.json()["id"])

    first = run(post())
    assert payload(store, first, "diagnosis_report").get("plain_outcome") is None  # not before verification
    decide(main, api, first, payload(store, first, "approval_requested")["action_id"])
    verified = payload(store, first, "verification_result")
    sentence = "Fix verified: PR #1's checks are green and “total with tax on half cent boundary” passes again."
    assert verified["outcome"] == "verified_fixed" and verified["plain_outcome"] == sentence
    assert payload(store, first, "report")["plain_outcome"] == sentence
    summary_calls = api.script.roles().count("summary")

    second = run(post())  # cache hit: the plain diagnosis summary may be replayed ...
    assert api.script.roles().count("summary") == summary_calls
    assert plain_of(store, second) == plain_of(store, first)
    assert "verification_result" not in store.types(second)
    decide(main, api, second, payload(store, second, "approval_requested")["action_id"], "reject")
    assert payload(store, second, "report")["plain_outcome"] is None  # ... the outcome never is


def test_plain_outcome_sentences_follow_the_verification_only():
    v = {"outcome": "still_failing", "noise": False, "per_test_outcomes": [{"test_id": "t.py::test_tax_total"}]}
    assert plain.plain_outcome(v).startswith("The fix did not work: “tax total” still fails")
    rerun = {"outcome": "verified_passed_on_rerun", "noise": True, "per_test_outcomes": [{"test_id": "x::test_mail"}]}
    fix = {"outcome": "verified_fixed_flaky_noise", "per_test_outcomes": [{"test_id": "t.py::test_tax_total"}],
           "pr_number": 2}
    # the sentence ends on the final state (green), not on the step before it
    assert plain.plain_outcome(rerun, fix) == ("Fix verified: PR #2's checks are green (the randomly failing check "
                                               "passed when re-run).")
    again = {**rerun, "outcome": "failed_again"}
    assert plain.plain_outcome(again, fix).startswith("Fix verified: “tax total” passes in PR #2, but")
    for outcome in ("verified_fixed", "verified_fixed_flaky_noise", "still_failing", "new_failure",
                    "verified_passed_on_rerun", "failed_again", "timeout"):
        sentence = plain.plain_outcome({"outcome": outcome, "noise": False, "per_test_outcomes": []})
        assert not plain._JARGON.search(sentence)  # no jargon
        assert len(sentence.split()) <= plain.PLAIN_MAX_WORDS


# ---------------------------------------------------------------- the live plain-text bug (A)

FIXTURES = Path(__file__).parent / "fixtures"
RUN18_FIXTURE = FIXTURES / "PranjalRathi1_ci-investigator-demo_48623161495.json"
REAL_CART = "tests/test_cart.py::test_total_with_tax_on_half_cent_boundary"
REAL_NOTIFY = "tests/test_notifications.py::test_order_confirmation_is_delivered"


def run18_findings() -> list[dict]:
    return [
        {"test_id": REAL_CART, "kind": "test", "classification": "regression", "confidence": "high",
         "recommended_action": "fix", "suspected_file": "shop/pricing.py", "suspected_lines": None,
         "adjusted_reason": None},
        {"test_id": REAL_NOTIFY, "kind": "test", "classification": "flaky", "confidence": "high",
         "recommended_action": "rerun", "suspected_file": None, "suspected_lines": None, "adjusted_reason": None},
    ]


def run18_model_input(monkeypatch, evidence: dict | None = None) -> str:
    """The summary call's input for the REAL run #18: the report's facts + the project context built from the
    recorded log excerpt and files (no README or repo description were recorded)."""
    data = json.loads(RUN18_FIXTURE.read_text(encoding="utf-8"))
    files = {(r["args"]["path"], r["args"]["ref"]): r["payload"]["untrusted_content"]["code"]
             for r in data["tool_results"] if r["tool"] == "get_file_snippet" and r["ok"]}

    async def file_text(_deps, _owner, _repo, path, ref):
        code = files.get((path, ref))
        return "\n".join(plain._NUMBERED.sub("", line, count=1) for line in code.splitlines()) if code else None

    async def no_repo_info(*_args):
        return None

    monkeypatch.setattr(plain, "_file_text", file_text)
    monkeypatch.setattr(plain, "repo_info", no_repo_info)
    job = data["jobs"][0]
    state = {"facts": {"owner": data["owner"], "repo": data["repo"], "run": {"head_sha": data["run"]["head_sha"]},
                       "jobs": [{"job_id": job["job_id"], "excerpt_lines": job["excerpt_lines"]}]},
             "subjects": [{"id": t, "job_id": job["job_id"]} for t in job["failing_tests"]],
             "findings": run18_findings()}
    context = asyncio.run(plain.project_context(state, None, evidence))
    return summary_message(report_facts(run18_findings(), False), context)


def test_the_real_run18_context_has_the_values_the_test_computed(monkeypatch):
    """The live bug, part 1: the context showed the test's SOURCE line ("actual: cart.total(...)"), so 35.42 never
    reached the model and any plain text quoting it was rejected as 'number not in the input'."""
    data = json.loads(RUN18_FIXTURE.read_text(encoding="utf-8"))
    lines = data["jobs"][0]["excerpt_lines"]
    assert plain.expected_vs_actual(lines, REAL_CART) == "Expected: Decimal('35.43'); actual: Decimal('35.42')"
    assert plain.expected_vs_actual(lines, REAL_NOTIFY) == "Expected: True; actual: False"
    model_input = run18_model_input(monkeypatch)
    for value in ("35.42", "35.43", "2.925", "32.50", "shop/pricing.py"):
        assert value in model_input
    assert len(model_input.split("\n\n", 1)[1]) <= plain.PROJECT_CONTEXT_MAX_CHARS


@pytest.mark.parametrize("path", sorted((FIXTURES / "summary_outputs").glob("*.txt")), ids=lambda p: p.stem)
def test_recorded_summary_answers(path, monkeypatch):
    """Every recorded answer gives a non-empty summary, and per test the model's text or a note naming the rule."""
    model_input = run18_model_input(monkeypatch)
    text = path.read_text(encoding="utf-8")
    summary, findings, notes = plain.read_answer(text, run18_findings(), model_input)
    shown = summary or template_summary(findings)
    assert shown.strip()
    assert plain.PLAIN_MARKER.lower() not in shown.lower() and "**" not in shown
    for finding in findings:
        if finding["plain_summary"]["source"] == "template":
            assert any(finding["test_id"] in n and "rule:" in n for n in notes), notes
    if path.stem.startswith("variant_") and text.strip():  # the reconstructions are all valid answers
        assert [f["plain_summary"]["source"] for f in findings] == ["llm", "llm"], notes
        assert "35.42" in findings[0]["plain_summary"]["what_broke"]


def test_marker_first_answer_used_to_give_an_empty_summary_and_templates(monkeypatch):
    """The live symptom: with the marker first, the old split left nothing before it (empty summary), and the
    old item regex let the last "What to do" swallow the summary after it (too long → template)."""
    text = (FIXTURES / "summary_outputs" / "variant_marker_first.txt").read_text(encoding="utf-8")
    summary, findings, notes = plain.read_answer(text, run18_findings(), run18_model_input(monkeypatch))
    assert summary.startswith("Two tests failed.") and "IN SIMPLE TERMS" not in summary
    assert any("taken from there" in n for n in notes)
    assert findings[1]["plain_summary"] == {"what_broke": "The order confirmation check failed by chance; it is not "
                                                          "caused by a code change.",
                                            "what_to_do": "Run the tests again.", "source": "llm"}


@pytest.mark.parametrize("marker", [
    "=== IN SIMPLE TERMS ===", "**=== IN SIMPLE TERMS ===**", "=== In Simple Terms ===", "==  in simple terms  ==",
    "### In simple terms", "**In simple terms**", "In simple terms:", "2. **In simple terms:**", "## IN SIMPLE TERMS",
])
def test_marker_variants(marker):
    text = f"{SUMMARY}\n\n{marker}\n{PLAIN_OK}"
    summary, plain_text, notes = plain.split_summary(text)
    assert summary == SUMMARY and notes == []
    assert set(plain.parse_plain(plain_text)) == {1, 2}


def test_inline_marker_and_bold_labels():
    text = (f"{SUMMARY} === IN SIMPLE TERMS === [1] **What broke:** The total is 35.42. **What to do:** Restore "
            "the rounding. [2] What broke - It failed by chance. What to do - Run the tests again.")
    summary, plain_text, _ = plain.split_summary(text)
    assert summary == SUMMARY
    assert plain.parse_plain(plain_text) == {1: ("The total is 35.42.", "Restore the rounding."),
                                             2: ("It failed by chance.", "Run the tests again.")}


def test_a_missing_marker_keeps_the_whole_answer_as_the_summary_and_notes_it():
    text = f"### Summary\n{SUMMARY}\n\nThe cart total is now wrong; the e-mail check is random."
    summary, findings, notes = plain.read_answer(text, run18_findings(), "")
    assert summary == f"{SUMMARY}\n\nThe cart total is now wrong; the e-mail check is random."
    assert [f["plain_summary"]["source"] for f in findings] == ["template", "template"]
    assert any("rule: marker missing" in n for n in notes)
    assert all(any(f["test_id"] in n and "rule: no plain part" in n for n in notes) for f in findings)


def test_an_empty_answer_never_gives_an_empty_summary(store):
    h = harness("")
    inv_id = investigate(store, h)
    report = payload(store, inv_id, "diagnosis_report")
    assert report["summary"] and report["summary_source"] == "template"
    assert any("the answer was empty" in n for n in report["notes"])
    assert {t["source"] for t in plain_of(store, inv_id).values()} == {"template"}


def test_an_answer_cut_off_by_the_output_limit_is_noted(store):
    h = harness(f"{SUMMARY}\n{plain.PLAIN_MARKER}\n[1] What broke: The total", )
    h.script.summary_finish = "length"
    inv_id = investigate(store, h)
    report = payload(store, inv_id, "diagnosis_report")
    assert report["summary"] == SUMMARY
    assert any("summary hit the output limit (MAX_OUTPUT_TOKENS_SUMMARY = 1500 tokens)" in n for n in report["notes"])
    assert any(DEMO_CART in n and "rule: missing part; fragment: “What to do”" in n for n in report["notes"])


def test_the_streamed_summary_never_shows_a_split_marker(store):
    h = harness(f"{SUMMARY}\n\n**=== IN SIMPLE TERMS ===**\n{PLAIN_OK}")
    inv_id = investigate(store, h)
    streamed = "".join(p["text"] for p in store.payloads(inv_id, "report_delta"))
    assert streamed == SUMMARY == payload(store, inv_id, "diagnosis_report")["summary"]


@pytest.mark.parametrize("partial, safe", [
    ("The total is wrong.\n**", "The total is wrong."),
    ("The total is wrong.\n### In sim", "The total is wrong."),
    ("The total is wrong. === IN SIMP", "The total is wrong."),
    ("The total is wrong.\nIn the last", "The total is wrong.\nIn the last"),
    ("The total is wrong.\n\n=== IN SIMPLE TERMS ===\n[1] What", "The total is wrong."),
])
def test_stream_safe_end(partial, safe):
    assert partial[:plain.stream_safe_end(partial)] == safe


@pytest.mark.parametrize("text, classification", [
    ("It failed by chance, not because of a bug. Run the tests again.", "flaky"),
    ("It is not caused by a code change. Run the tests again.", "flaky"),
    ("This is not random: the rounding changed. Restore it.", "regression"),
    ("Nothing to do with the setup. Restore the rounding.", "regression"),
])
def test_negated_words_do_not_contradict(text, classification):
    what_broke, _, what_to_do = text.partition(". ")
    assert plain.check_plain(what_broke + ".", what_to_do, classification, "") == []


def test_and_or_and_fractions_are_not_file_names():
    assert plain.check_plain("Half (1/2) a cent and/or more is lost.", "Restore it.", "regression", "1 2") == []


# ---------------------------------------------------------------- flaky: a raw assertion is rebuilt from the evidence

RAW_FLAKY = (
    "[1] What broke: The cart total with sales tax now comes out as 35.42 instead of 35.43. "
    "What to do: Restore the old rounding.\n"
    "[2] What broke: Expected True, got False. What to do: Run the tests again."
)
TIMING_LINE = ("The order confirmation sometimes takes too long to send, so the test sometimes fails. That points to a "
               "timing problem, not a broken feature.")


def test_a_raw_assertion_for_a_flaky_test_is_rebuilt_from_the_project_context(monkeypatch):
    """Run #18: the model wrote only "Expected True, got False" for the flaky test. The comments above the test,
    the called function's docstring and its delay/sleep/budget code explain it: a timing problem."""
    evidence: dict = {}
    model_input = run18_model_input(monkeypatch, evidence)
    assert "Code under test: send_order_confirmation in shop/notifications.py" in model_input
    assert "Timing and chance in that code: delay, random.uniform, time.sleep, DELIVERY_BUDGET_SECONDS" in model_input
    assert "INTENTIONALLY FLAKY" in model_input  # the comment block right above the test function
    assert evidence == {REAL_NOTIFY: {"test_name": "test_order_confirmation_is_delivered",
                                      "function": "send_order_confirmation", "timing": True, "chance": True}}
    summary, findings, notes = plain.read_answer(f"{SUMMARY}\n{plain.PLAIN_MARKER}\n{RAW_FLAKY}", run18_findings(),
                                                 model_input, evidence)
    assert findings[1]["plain_summary"] == {"what_broke": TIMING_LINE, "what_to_do": "Run the tests again.",
                                            "source": "template"}
    assert plain.check_plain(TIMING_LINE, "Run the tests again.", "flaky", model_input) == []
    assert any(REAL_NOTIFY in n and "raw assertion" in n and "Expected True, got False." in n
               and "project context" in n for n in notes), notes
    # the regression's wording is untouched
    assert findings[0]["plain_summary"] == {"what_broke": "The cart total with sales tax now comes out as 35.42 "
                                                          "instead of 35.43.",
                                            "what_to_do": "Restore the old rounding.", "source": "llm"}


def test_the_regression_context_is_unchanged_by_the_flaky_evidence(monkeypatch):
    block = run18_model_input(monkeypatch).split("[2] ", 1)[0]
    assert "Code under test" not in block and "Timing and chance" not in block


def test_a_raw_assertion_for_a_regression_is_kept(monkeypatch):
    findings = run18_findings()
    findings[0], findings[1] = {**findings[0]}, {**findings[1], "classification": "regression"}
    text = f"{SUMMARY}\n{plain.PLAIN_MARKER}\n{RAW_FLAKY}"
    _, out, _ = plain.read_answer(text, findings, run18_model_input(monkeypatch), {})
    assert out[1]["plain_summary"] == {"what_broke": "Expected True, got False.", "what_to_do": "Run the tests again.",
                                       "source": "llm"}


def test_without_timing_or_chance_evidence_the_flaky_template_is_used():
    findings = run18_findings()
    text = "[1] What broke: The total is 35.42. What to do: Restore it.\n[2] What broke: assert False is True. " \
           "What to do: Run the tests again."
    out, notes = plain.plain_summaries(findings, text, "35.42", evidence={})
    assert out[1]["plain_summary"] == {"what_broke": plain.TEMPLATES["flaky"][0], "what_to_do": "Run the tests again.",
                                       "source": "template"}
    assert any("rebuilt from the template" in n for n in notes)


@pytest.mark.parametrize("text, raw", [
    ("Expected True, got False.", True),
    ("Expected: True; actual: False", True),
    ("The test expected True but got False.", True),
    ("**Expected `True`, got `False`.**", True),
    ("It returned False instead of True.", True),
    ("assert False is True", True),
    ("send_order_confirmation(1001) returned False is True", True),
    ("Expected 3, got 4.", True),
    ("The confirmation sometimes arrives too late, so it got False instead of True.", False),
    ("The order e-mail check failed once by chance; nothing in its code changed.", False),
    ("It failed by chance: expected True, got False.", False),
])
def test_is_raw_assertion(text, raw):
    assert plain.is_raw_assertion(text) is raw


def test_flaky_line_wording():
    timing = {"test_name": "test_order_confirmation_is_delivered", "function": "send_order_confirmation",
              "timing": True, "chance": True}
    assert plain.flaky_line(timing) == TIMING_LINE
    assert plain.flaky_line({**timing, "function": "confirmation"}) == (
        "The order confirmation sometimes takes too long, so the test sometimes fails. That points to a timing "
        "problem, not a broken feature.")
    assert plain.flaky_line({**timing, "function": None, "test_name": "test_mail"}).startswith(
        "This check sometimes takes too long to finish,")
    assert plain.flaky_line({**timing, "timing": False}) == (
        "The order confirmation depends on chance, so the test sometimes fails. That points to chance, not a broken "
        "feature.")
    assert plain.flaky_line({**timing, "timing": False, "chance": False}) is None
    assert plain.flaky_line(None) is None
    for evidence in (timing, {**timing, "timing": False}):
        assert plain.check_plain(plain.flaky_line(evidence), "Run the tests again.", "flaky", "") == []


def test_the_rebuilt_flaky_line_goes_through_the_graph(store):
    """End to end with the fakes: the harness's notifications code is random.random() > 0.3 (chance, no timing)."""
    h = harness(f"{SUMMARY}\n{plain.PLAIN_MARKER}\n{RAW_FLAKY}")
    inv_id = investigate(store, h)
    assert h.script.roles().count("summary") == 1  # no extra call
    texts = plain_of(store, inv_id)
    assert texts[NOTIFY] == {"what_broke": "The order confirmation depends on chance, so the test sometimes fails. "
                                           "That points to chance, not a broken feature.",
                             "what_to_do": "Run the tests again.", "source": "template"}
    assert texts[DEMO_CART]["source"] == "llm"
    assert "Code under test: send_order_confirmation in shop/notifications.py" in summary_input(h)


# ---------------------------------------------------------------- environment: "What to do" is the exact instruction

ENV_FINDING = {"test_id": "job test (3.13): Install", "classification": "environment",
               "setup_fix": {"recommendation": "Change the pytest pin in requirements.txt to a version that exists "
                                               "(latest: 9.2.0)."}}


@pytest.mark.parametrize("what_to_do", [
    "Explain the setup problem to the team.",
    "The report also says to change the version.",
    "Change the version in requirements.txt to one that exists.",
])
def test_environment_what_to_do_is_the_setup_diagnosis_instruction(what_to_do):
    text = f"[1] What broke: The tests never ran because a tool couldn't be installed. What to do: {what_to_do}"
    (out,), notes = plain.plain_summaries([ENV_FINDING], text, "requirements.txt 9.2.0")
    assert out["plain_summary"]["what_to_do"] == ENV_FINDING["setup_fix"]["recommendation"]
    assert "exact instruction" in notes[-1]


def test_environment_without_a_setup_diagnosis_still_gets_an_instruction():
    (out,), _ = plain.plain_summaries([{"test_id": "job x", "classification": "environment"}], "", "")
    assert out["plain_summary"]["what_to_do"].startswith("Fix the setup step that failed")


def test_a_downgraded_verdict_shows_the_ais_likely_cause_marked_unconfirmed():
    finding = {"test_id": "tests/test_a.py::test_x", "kind": "test", "classification": "insufficient_evidence",
               "proposed_classification": "environment",
               "explanation": "The **error** comes from `cryptography` 1a2b3c4d, not from the project. More detail."}
    (entry,), _ = plain.plain_summaries([finding], None, "", answered=False)
    assert entry["plain_summary"]["what_broke"] == (
        "There isn't enough information to say what went wrong. Likely cause (not confirmed by the rules): The error "
        "comes from cryptography a commit, not from the project.")
    # not downgraded (no AI proposal): the template alone
    (entry,), _ = plain.plain_summaries([{**finding, "proposed_classification": None}], None, "", answered=False)
    assert entry["plain_summary"]["what_broke"] == "There isn't enough information to say what went wrong."
    assert plain.likely_cause(" ".join(["word"] * 40) + ".") == " ".join(["word"] * 30) + "…"

