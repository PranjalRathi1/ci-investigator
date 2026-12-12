"""The graph with FakeLLM: event order, what the model sees, tool errors, LLM errors, cancellation."""

import asyncio

import httpx2
import openai
from langchain_core.messages import SystemMessage, ToolMessage

from app.agent.llm import make_chat_model
from app.agent.prompts import SYSTEM_PROMPT, TOOL_RESULT_MAX_CHARS
from app.agent.runner import run_investigation
from app.pipeline import ingest
from tests.agent_harness import (
    CART,
    RUN_18,
    Harness,
    run,
    run18_agent_steps,
    run18_diagnosis,
    run18_fix,
    run18_github,
)
from tests.fake_github import OWNER, REPO
from tests.fake_llm import FakeScript

INGEST = ["started", "run_summary", "failed_step", "log_excerpt", "ingest_done"]


def investigate(store, harness):
    async def scenario():
        async with harness.serving():
            return await harness.investigate(store)
    return run(scenario())


def test_event_order_from_ingest_to_report(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis(), fixes=[run18_fix()]))
    inv_id = investigate(store, h)
    types = store.types(inv_id)
    assert store.status(inv_id) == "completed"
    assert types[:5] == INGEST
    agent_part = types[5:types.index("agent_done")]
    assert agent_part == ["agent_step", "tool_result"] * 4
    rest = types[types.index("agent_done"):]
    assert rest[:2] == ["agent_done", "diagnosis_proposed"]
    after_diagnosis = rest[2:]
    last_check = len(after_diagnosis) - 1 - after_diagnosis[::-1].index("evidence_check")
    gate = after_diagnosis[:last_check + 1]
    assert [t for t in gate if t != "tool_result"] == ["evidence_check", "evidence_check"]  # one per test,
    assert gate[0] == "tool_result"  # each after the verifier's own fetches for it
    tail = after_diagnosis[last_check + 1:]
    end = tail.index("diagnosis_report")
    assert set(tail[:end]) == {"report_delta"}
    # read-only repo with a regression: a suggested patch, never an approval
    assert tail[end:] == ["diagnosis_report", "actions_proposed", "fix_generated", "report"]
    streamed = "".join(p["text"] for p in store.payloads(inv_id, "report_delta"))
    assert streamed == store.payloads(inv_id, "report")[0]["summary"] == h.script.summary
    # usage in the report = what was recorded in llm_usage
    usage = store.payloads(inv_id, "report")[0]["usage"]
    assert usage["llm_calls"] == len(store.usage) == 7
    assert usage["input_tokens"] == sum(u["input_tokens"] for u in store.usage)
    assert usage["cached_input_tokens"] > 0
    assert {u["node"] for u in store.usage} == {"agent", "diagnose", "summary", "fix"}


def test_tool_events_are_short_and_reasoning_is_never_streamed(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))
    inv_id = investigate(store, h)
    for result in store.payloads(inv_id, "tool_result"):
        assert len(result["summary"]) <= 300 and len(result["payload"]) <= 2000 + 60
    for step in store.payloads(inv_id, "agent_step"):
        assert set(step) == {"tool", "args"}
    every_payload = str([e["payload"] for e in store.events[inv_id]])
    assert "I have enough evidence." not in every_payload  # the model's own text is not an event


def test_model_context_is_small_and_the_prefix_is_stable(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))
    first = investigate(store, h)
    second = investigate(store, h)
    agent_prompts = [p for p, c in zip(h.script.prompts, h.script.calls) if c["role"] == "agent"]
    for prompt in agent_prompts:
        for message in prompt:
            if isinstance(message, ToolMessage):
                assert len(message.content) <= TOOL_RESULT_MAX_CHARS + 60
    systems = {p[0].content for p in agent_prompts}
    assert systems == {SYSTEM_PROMPT} and isinstance(agent_prompts[0][0], SystemMessage)
    for inv_id in (first, second):
        assert str(inv_id) not in SYSTEM_PROMPT
    limits = h.limits
    assert [c["max_tokens"] for c in h.script.calls[:5]] == [limits.max_output_tokens_agent_step] * 4 + [
        limits.max_output_tokens_diagnose]
    assert h.script.calls[5]["max_tokens"] == limits.max_output_tokens_summary


def test_tool_errors_go_back_to_the_model_and_the_graph_continues(store):
    steps = [[("get_file_snippet", {"owner": OWNER, "repo": REPO, "path": "../etc/passwd", "ref": "main"})],
             [("get_log_excerpt", {"owner": OWNER, "repo": REPO, "job_id": 424242})]]
    h = Harness(run18_github(), FakeScript(steps, run18_diagnosis()))
    inv_id = investigate(store, h)
    errors = [r for r in store.payloads(inv_id, "tool_result") if r.get("by") != "verifier"]
    assert [r["ok"] for r in errors] == [False, False]
    assert errors[0]["summary"].startswith("invalid_input") and errors[1]["summary"].startswith("not_found")
    tool_messages = [m for m in h.script.prompts[2] if isinstance(m, ToolMessage)]
    assert [m.status for m in tool_messages] == ["error", "error"]
    assert store.status(inv_id) == "completed"


def _rate_limit() -> openai.RateLimitError:
    request = httpx2.Request("POST", "https://api.invalid/v1/chat/completions")
    return openai.RateLimitError("slow down", response=httpx2.Response(429, request=request), body=None)


def _bad_request() -> openai.BadRequestError:
    request = httpx2.Request("POST", "https://api.invalid/v1/chat/completions")
    return openai.BadRequestError("bad", response=httpx2.Response(400, request=request), body=None)


def test_transient_llm_errors_are_retried(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis(),
                                           errors=[_rate_limit(), _rate_limit()]))
    inv_id = investigate(store, h)
    assert store.status(inv_id) == "completed"
    assert h.script.roles()[:3] == ["agent", "agent", "agent"]  # two retries, then success


def test_a_400_is_not_retried_and_fails_readably(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis(), errors=[_bad_request()]))
    inv_id = investigate(store, h)
    assert store.status(inv_id) == "failed"
    assert h.script.roles() == ["agent"]
    (error,) = store.payloads(inv_id, "error")
    assert error["message"] == "The AI model call (agent step) failed: BadRequestError."


def test_without_allow_live_llm_the_real_model_is_refused(store):
    """The production model factory inside a real run: refused before any network call."""
    h = Harness(run18_github(), FakeScript())
    h.script.factory = make_chat_model  # what production uses
    inv_id = investigate(store, h)
    assert store.status(inv_id) == "failed"
    assert "ALLOW_LIVE_LLM" in store.payloads(inv_id, "error")[0]["message"]
    assert store.types(inv_id)[:5] == INGEST  # the ingest still ran
    assert store.usage == []


class BlockingGitHub:
    """Wraps a FakeGitHub; get_test_history's run listing blocks until cancelled."""

    def __init__(self, fake, reached: asyncio.Event):
        self._fake, self._reached = fake, reached

    def __getattr__(self, name):
        return getattr(self._fake, name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_workflow_runs(self, *a, **k):
        self._reached.set()
        await asyncio.Event().wait()


def test_cancellation_leaves_status_stopped_and_nothing_cached(store):
    steps = [[("get_test_history", {"owner": OWNER, "repo": REPO, "run_id": RUN_18, "test_id": CART})]]
    h = Harness(run18_github(), FakeScript(steps, run18_diagnosis()))

    async def scenario():
        reached = asyncio.Event()
        blocking = BlockingGitHub(h.fake, reached)
        h.fake = blocking  # the MCP tools now block inside get_test_history
        async with h.serving():
            inv = await store.create_investigation("https://github.com/octo/demo/actions/runs/118", OWNER, REPO,
                                                   RUN_18, "read_only", cache_key="k-stop")
            task = asyncio.create_task(run_investigation(inv["id"], h.provider, h.checkpointer))
            await asyncio.wait_for(reached.wait(), timeout=20)
            ingest.request_stop(inv["id"])
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return inv["id"]

    inv_id = run(scenario())
    assert store.status(inv_id) == "stopped"
    assert store.types(inv_id)[-1] == "stopped" and "agent_step" in store.types(inv_id)
    assert "report" not in store.types(inv_id)
    assert store.inv_cache == {}
