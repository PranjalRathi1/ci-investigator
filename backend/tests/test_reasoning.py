"""Reasoning effort and output caps per call role, reasoning tokens in usage, and the empty-summary retry.

The live bug: the model is a reasoning model, and its hidden reasoning used the summary's whole 600-token output
cap, so the answer was "" (tests/fixtures/summary_outputs/live_run18.txt is that real, empty answer).

No test here reaches OpenAI. The factory tests build the real model class (the switch must be on for that) with a
dummy key and an unreachable base URL, and only inspect the request payload it WOULD send; nothing is invoked.
"""

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from app.agent import budget as b
from app.agent import llm, plain
from app.agent.budget import BudgetLimits
from app.config import ConfigError
from tests.test_actions import payload
from tests.test_plain import DEMO_CART, PLAIN_OK, SUMMARY, harness, investigate

LIMITS = BudgetLimits()
ROLES = {"agent": LIMITS.max_output_tokens_agent_step, "diagnose": LIMITS.max_output_tokens_diagnose,
         "summary": LIMITS.max_output_tokens_summary, "fix": LIMITS.max_output_tokens_fix}
GOOD_ANSWER = f"{SUMMARY}\n{plain.PLAIN_MARKER}\n{PLAIN_OK}"


@tool
def get_test_history(run_id: int, test_id: str) -> str:
    """Stand-in tool, only so the agent's model is bound to a tool as in production."""
    return ""


@pytest.fixture
def live_model_env(monkeypatch, no_env_file):
    """What make_chat_model needs to BUILD a model, and nothing that could make a request succeed."""
    monkeypatch.setenv("ALLOW_LIVE_LLM", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")  # unroutable: a stray request fails locally
    for role in ROLES:
        monkeypatch.delenv(f"REASONING_EFFORT_{role.upper()}", raising=False)


def request_payload(role: str, cap: int, effort: str | None = None) -> dict:
    model = llm.make_chat_model(role, cap, effort)
    messages = [HumanMessage("hi")]
    if role == "agent":  # bound to tools, as in graph.py: langchain-openai uses the Responses API for gpt-6
        bound = model.bind_tools([get_test_history])
        return model._get_request_payload(messages, **bound.kwargs)
    return model._get_request_payload(messages)


# ---------------------------------------------------------------- the factory: effort and cap per role

def test_the_defaults_are_the_lowest_level_for_the_summary_and_low_for_the_rest(live_model_env):
    """gpt-6-luna's profile (langchain-openai) lists none/low/medium/high/xhigh/max: "minimal" is not one."""
    assert llm.make_chat_model("summary", 10).profile["reasoning_effort_levels"][0] == "none"
    for role, cap in ROLES.items():
        model = llm.make_chat_model(role, cap)
        assert (model.reasoning_effort, model.max_tokens) == ("none" if role == "summary" else "low", cap), role


@pytest.mark.parametrize("role", ["summary", "diagnose", "fix"])
def test_chat_completions_roles_send_reasoning_effort_and_max_completion_tokens(live_model_env, role):
    sent = request_payload(role, ROLES[role])
    assert sent["reasoning_effort"] == ("none" if role == "summary" else "low")
    assert sent["max_completion_tokens"] == ROLES[role] and "max_tokens" not in sent


def test_the_agent_step_sends_the_effort_the_responses_api_way(live_model_env):
    sent = request_payload("agent", ROLES["agent"])
    assert sent["reasoning"] == {"effort": "low"} and "reasoning_effort" not in sent
    assert sent["max_output_tokens"] == ROLES["agent"]


def test_each_role_reads_its_own_env_var(live_model_env, monkeypatch):
    monkeypatch.setenv("REASONING_EFFORT_DIAGNOSE", "medium")
    monkeypatch.setenv("REASONING_EFFORT_SUMMARY", "low")
    assert request_payload("diagnose", 2500)["reasoning_effort"] == "medium"
    assert request_payload("summary", 1500)["reasoning_effort"] == "low"
    assert request_payload("fix", 2000)["reasoning_effort"] == "low"  # untouched


def test_an_override_wins_and_lowest_is_resolved_from_the_profile(live_model_env, monkeypatch):
    monkeypatch.setenv("REASONING_EFFORT_SUMMARY", "medium")
    assert request_payload("summary", 1500, llm.LOWEST)["reasoning_effort"] == "none"  # the summary's retry


@pytest.mark.parametrize("value, message", [
    ("minimal", "not supported by this model; it supports: none, low"),  # a real level, not gpt-6-luna's
    ("turbo", "must be one of"),
])
def test_a_level_the_model_cannot_take_is_refused_before_any_request(live_model_env, monkeypatch, value, message):
    monkeypatch.setenv("REASONING_EFFORT_DIAGNOSE", value)
    with pytest.raises(ConfigError, match=message):
        llm.make_chat_model("diagnose", 2500)


def test_resolving_without_a_model_profile():
    assert llm.resolve_effort(llm.LOWEST, None) == llm.UNKNOWN_MODEL_LOWEST == "low"
    assert llm.resolve_effort("high", None) == "high"
    assert llm.resolve_effort(llm.LOWEST, ["low", "medium", "high"]) == "low"


def test_the_caps_leave_room_for_reasoning_and_the_budget_is_unchanged():
    assert (LIMITS.max_output_tokens_summary, LIMITS.max_output_tokens_diagnose, LIMITS.max_output_tokens_fix,
            LIMITS.max_output_tokens_agent_step) == (1500, 2500, 2000, 1000)
    assert LIMITS.max_tokens_per_investigation == 60_000 and LIMITS.fix_stage_reserve_tokens == 20_000


# ---------------------------------------------------------------- usage and notes

def message(content: str = "", reasoning: int = 0, **metadata) -> AIMessage:
    usage = {"input_tokens": 900, "output_tokens": reasoning + len(content) // 4, "total_tokens": 0}
    if reasoning:
        usage["output_token_details"] = {"reasoning": reasoning}
    return AIMessage(content=content, usage_metadata=usage, response_metadata=metadata)


def test_reasoning_tokens_are_read_and_counted_separately():
    assert b.usage_from(message("", 600, finish_reason="length"), 4000, 0) == (900, 0, 600, 600)
    usage = b.add_usage(b.empty_usage(), 900, 0, 600, 600)
    assert (usage["output_tokens"], usage["reasoning_tokens"]) == (600, 600)
    old = {k: v for k, v in b.empty_usage().items() if k != "reasoning_tokens"}  # a usage dict from before 7.3
    assert b.add_usage(old, 1, 0, 1, 1)["reasoning_tokens"] == 1


@pytest.mark.parametrize("metadata", [
    {"finish_reason": "length"},  # Chat Completions
    {"finish_reason": "incomplete", "normalized_finish_reason": "length"},  # Responses API (max_output_tokens)
])
def test_an_empty_answer_at_the_limit_says_reasoning_used_the_whole_budget(metadata):
    note = b.output_limit_note("summary", "MAX_OUTPUT_TOKENS_SUMMARY", 600, message("", 600, **metadata), "")
    assert note == ("The AI's summary came back empty: reasoning used the whole output budget "
                    "(MAX_OUTPUT_TOKENS_SUMMARY = 600 tokens, 600 of them reasoning).")


def test_a_cut_off_answer_with_text_and_a_finished_one():
    cut = b.output_limit_note("summary", "MAX_OUTPUT_TOKENS_SUMMARY", 1500, message("Two tests", 1200,
                                                                                     finish_reason="length"), "Two")
    assert cut == ("The AI's summary hit the output limit (MAX_OUTPUT_TOKENS_SUMMARY = 1500 tokens, 1200 of them "
                   "reasoning) and was cut off.")
    assert b.output_limit_note("summary", "X", 1, message("done", 10, finish_reason="stop"), "done") is None


# ---------------------------------------------------------------- the graph: retry once, then the template

def test_an_empty_summary_is_retried_once_with_the_lowest_effort(store):
    h = harness(GOOD_ANSWER)
    h.script.summary_answers = [("", "length", LIMITS.max_output_tokens_summary)]
    inv_id = investigate(store, h)
    report = payload(store, inv_id, "diagnosis_report")
    summary_calls = [c for c in h.script.calls if c["role"] == "summary"]
    assert [c["reasoning_effort"] for c in summary_calls] == [None, llm.LOWEST]  # None: the role's own setting
    assert report["summary"] == SUMMARY and report["summary_source"] == "llm"
    assert any("came back empty: reasoning used the whole output budget (MAX_OUTPUT_TOKENS_SUMMARY = 1500 tokens, "
               "1500 of them reasoning)" in n for n in report["notes"])
    assert any("retried once with the lowest reasoning effort" in n for n in report["notes"])
    # both calls are counted: in the report's usage and in llm_usage, reasoning separately
    summary_rows = [u for u in store.usage if u["node"] == "summary"]
    assert [u["reasoning_tokens"] for u in summary_rows] == [1500, 0]
    assert report["usage"]["reasoning_tokens"] == 1500
    assert report["usage"]["llm_calls"] == len([c for c in h.script.calls if c["role"] != "fix"])  # fix: later


def test_still_empty_after_the_retry_gives_the_template_and_says_why(store):
    h = harness(GOOD_ANSWER)
    h.script.summary_answers = [("", "length", 1500), ("", "length", 1500)]
    inv_id = investigate(store, h)
    report = payload(store, inv_id, "diagnosis_report")
    assert len([c for c in h.script.calls if c["role"] == "summary"]) == 2  # once, never more
    assert report["summary"] and report["summary_source"] == "template"
    notes = report["notes"]
    assert sum("reasoning used the whole output budget" in n for n in notes) == 2
    assert any("summary (reasoning effort: lowest) came back empty" in n for n in notes)
    assert any("Template summary: the AI's answer had no overall summary (the answer was empty)." in n for n in notes)
    assert all(f["plain_summary"]["source"] == "template" for f in report["findings"])
    assert any(DEMO_CART in n and "rule:" in n for n in notes)


def test_the_retry_is_refused_when_the_budget_has_no_room(store):
    """The retry is a call like any other: here the empty answer's own usage leaves no room for it (the fake
    reports 35 000 output tokens, so the 60 000-token budget minus the fix stage's reserve is spent)."""
    h = harness(GOOD_ANSWER)
    h.script.summary_answers = [("", "length", 35_000)]
    inv_id = investigate(store, h)
    report = payload(store, inv_id, "diagnosis_report")
    assert len([c for c in h.script.calls if c["role"] == "summary"]) == 1
    assert report["summary_source"] == "template"
    assert any(n.startswith("The empty summary was not retried: Token budget") for n in report["notes"])


def test_the_real_live_answer_was_empty_and_still_gives_the_template_with_a_clear_note(monkeypatch):
    """tests/fixtures/summary_outputs/live_run18.txt is the REAL recorded answer: an empty string."""
    from tests.test_plain import FIXTURES, run18_findings, run18_model_input
    text = (FIXTURES / "summary_outputs" / "live_run18.txt").read_text(encoding="utf-8")
    assert text == ""
    summary, findings, notes = plain.read_answer(text, run18_findings(), run18_model_input(monkeypatch))
    assert summary == ""  # the caller then shows the template summary
    assert notes[0] == "Template summary: the AI's answer had no overall summary (the answer was empty)."
    assert [f["plain_summary"]["source"] for f in findings] == ["template", "template"]
