"""The token budget and abuse limits: pre-call checks, call/tool limits, daily cap, per-IP and concurrency."""

import asyncio
from datetime import timedelta

import pytest
from starlette.requests import Request

from app.agent import budget
from app.agent.budget import BudgetLimits, check_call, empty_usage
from tests.agent_harness import CART, NOTIFY, RUN_18, Harness, run, run18_agent_steps, run18_diagnosis, run18_github
from tests.api_harness import configure, finish, post
from tests.fake_github import OWNER, REPO
from tests.fake_llm import FakeScript


def endless_steps(n: int = 30) -> list:
    """Distinct tool calls forever (different limits, so none is a repeat)."""
    return [[("get_test_history", {"owner": OWNER, "repo": REPO, "run_id": RUN_18, "test_id": CART, "limit": i})]
            for i in range(1, n + 1)]


def investigate(store, harness: Harness, cache_key: str | None = None):
    async def scenario():
        async with harness.serving():
            return await harness.investigate(store, cache_key=cache_key)
    return run(scenario())


def report(store, inv_id) -> dict:
    (payload,) = store.payloads(inv_id, "report")
    return payload


# ---------------------------------------------------------------- per-investigation budget

def test_check_call_counts_tokens_calls_reserves_and_the_daily_total():
    limits = BudgetLimits(max_tokens_per_investigation=1000, max_llm_calls_per_investigation=3, daily_token_limit=5000)
    usage = {**empty_usage(), "llm_calls": 1, "input_tokens": 300, "output_tokens": 100}
    assert check_call(usage, 600, 0, limits) is None
    assert "Token budget" in check_call(usage, 601, 0, limits)
    assert "Token budget" in check_call(usage, 400, 0, limits, reserve_tokens=201)
    assert "LLM call limit" in check_call(usage, 10, 0, limits, reserve_calls=2)
    assert "Daily demo budget" in check_call(usage, 10, 4995, limits)


def test_precall_check_stops_before_the_budget_is_exceeded(store):
    """A budget too small for even the diagnosis: no LLM call at all, and the report says why."""
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()),
                BudgetLimits(max_tokens_per_investigation=1500))
    inv_id = investigate(store, h, cache_key="k-budget")
    assert h.script.calls == [] and store.usage == []
    r = report(store, inv_id)
    assert r["budget_limited"] is True and "Token budget" in r["budget_reason"]
    assert r["usage"]["budget_limited"] is True and r["usage"]["llm_calls"] == 0
    assert r["summary_source"] == "template"
    # the gate still ran on facts alone: the same-commit pass+fail needs no AI
    classes = {f["test_id"]: f["classification"] for f in r["findings"]}
    assert classes == {CART: "insufficient_evidence", NOTIFY: "flaky"}
    assert "budget_limited" in store.types(inv_id)
    assert store.inv_cache == {}  # budget-limited results are never cached


def test_agent_loop_ends_early_to_keep_room_for_the_diagnosis(store):
    limit = 14000
    h = Harness(run18_github(), FakeScript(endless_steps(), run18_diagnosis()),
                BudgetLimits(max_tokens_per_investigation=limit, fix_stage_reserve_tokens=0))
    inv_id = investigate(store, h)
    roles = [r for r in h.script.roles() if r != "fix"]  # the fix stage may use what is left
    assert roles[-2:] == ["diagnose", "summary"] and roles.count("agent") >= 2
    spent = sum(u["input_tokens"] + u["output_tokens"] for u in store.usage)
    assert spent <= limit
    r = report(store, inv_id)
    assert r["budget_limited"] is False
    assert any("keep room for the diagnosis" in n for n in r["notes"])


def test_llm_call_limit_includes_diagnosis_and_summary(store):
    h = Harness(run18_github(), FakeScript(endless_steps(), run18_diagnosis()),
                BudgetLimits(max_llm_calls_per_investigation=4))
    inv_id = investigate(store, h)
    # the diagnosis stays within 4 calls; the fix stage (a suggested patch here: invalid twice) comes on top
    assert h.script.roles() == ["agent", "agent", "diagnose", "summary", "fix", "fix"]
    assert report(store, inv_id)["usage"]["llm_calls"] == 6


def test_the_diagnosis_keeps_the_fix_stage_reserve(store):
    """60k per investigation, 20k of it kept for the fix stage: the diagnosis calls stop at 40k."""
    h = Harness(run18_github(), FakeScript(endless_steps(), run18_diagnosis()),
                BudgetLimits(max_llm_calls_per_investigation=40))
    inv_id = investigate(store, h)
    diagnosis_tokens = sum(u["input_tokens"] + u["output_tokens"] for u in store.usage if u["node"] != "fix")
    assert diagnosis_tokens <= 60_000 - 20_000
    assert any("keep room for the diagnosis" in n for n in report(store, inv_id)["notes"])
    total = sum(u["input_tokens"] + u["output_tokens"] for u in store.usage)
    assert total <= 60_000


def test_tool_call_limit_refuses_further_calls_and_moves_on(store):
    steps = [[("compare_commits", {"owner": OWNER, "repo": REPO, "run_id": RUN_18}),
              ("get_test_history", {"owner": OWNER, "repo": REPO, "run_id": RUN_18, "test_id": CART}),
              ("get_test_history", {"owner": OWNER, "repo": REPO, "run_id": RUN_18, "test_id": NOTIFY})]]
    h = Harness(run18_github(), FakeScript(steps, run18_diagnosis()), BudgetLimits(max_tool_calls_per_investigation=2))
    inv_id = investigate(store, h)
    results = store.payloads(inv_id, "tool_result")
    agent_results = [r for r in results if r.get("by") != "verifier"]
    assert [r["ok"] for r in agent_results] == [True, True, False]
    assert "limit of 2 tool calls" in agent_results[2]["summary"]
    assert h.script.roles()[:3] == ["agent", "diagnose", "summary"]  # straight to the diagnosis
    assert report(store, inv_id)["usage"]["tool_calls"] == 2


def test_daily_total_is_checked_before_every_call(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()),
                BudgetLimits(daily_token_limit=10_000))
    store.usage.append({"investigation_id": None, "input_tokens": 9_000, "output_tokens": 500,
                        "cached_input_tokens": 0, "node": "agent", "model": "m", "created_at": store.now()})
    inv_id = investigate(store, h)
    assert h.script.calls == []
    assert "Daily demo budget" in report(store, inv_id)["budget_reason"]


# ---------------------------------------------------------------- POST /investigations admission

@pytest.fixture
def api(main, store, monkeypatch):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))
    configure(main, monkeypatch, h)
    return h


def test_daily_budget_reached_returns_429(main, store, api):
    store.usage.append({"investigation_id": None, "input_tokens": 400_000, "output_tokens": 100_000,
                        "cached_input_tokens": 0, "node": "agent", "model": "m", "created_at": store.now()})
    response = run(post(main))
    assert response.status_code == 429
    assert response.json()["detail"] == "Daily demo budget reached — try again tomorrow."
    assert store.investigations == {}


def seed(store, ip: str, n: int, age: timedelta, cached: bool = False) -> None:
    for _ in range(n):
        inv = run(store.create_investigation("u", OWNER, REPO, 1, "read_only", client_ip_hash=budget.ip_hash(ip),
                                             cached_from="x" if cached else None))
        store.investigations[inv["id"]].update(created_at=store.now() - age, status="completed")


def test_per_ip_hourly_limit(main, store, api):
    seed(store, "203.0.113.9", 5, timedelta(minutes=10))
    response = run(post(main, headers={"X-Forwarded-For": "203.0.113.9, 10.1.2.3"}))
    assert response.status_code == 429 and "per hour" in response.json()["detail"]


def test_per_ip_daily_limit(main, store, api):
    seed(store, "203.0.113.9", 15, timedelta(hours=3))
    response = run(post(main, headers={"X-Forwarded-For": "203.0.113.9"}))
    assert response.status_code == 429 and "per day" in response.json()["detail"]


def test_other_clients_and_cached_replays_do_not_count(main, store, api):
    seed(store, "203.0.113.9", 5, timedelta(minutes=10), cached=True)  # replays are free
    seed(store, "198.51.100.7", 5, timedelta(minutes=10))  # someone else

    async def scenario():
        async with api.serving():
            response = await post(main, headers={"X-Forwarded-For": "203.0.113.9"})
            await finish(main)
            return response

    response = run(scenario())
    assert response.status_code == 201


def test_concurrency_limit_returns_busy(main, store, api):
    async def scenario():
        main._tasks.update({i: asyncio.create_task(asyncio.sleep(60), name=f"investigation-{i}") for i in range(2)})
        try:
            return await post(main)
        finally:
            for task in main._tasks.values():
                task.cancel()

    response = run(scenario())
    assert response.status_code == 429
    assert "busy" in response.json()["detail"] and "try again in a minute" in response.json()["detail"]


def _request(headers: dict) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw, "client": ("10.0.0.5", 1234)})


def test_client_ip_prefers_true_client_ip_then_first_forwarded_for_then_peer():
    assert budget.client_ip(_request({"True-Client-IP": "1.1.1.1", "X-Forwarded-For": "2.2.2.2"})) == "1.1.1.1"
    assert budget.client_ip(_request({"X-Forwarded-For": "2.2.2.2, 10.0.0.1"})) == "2.2.2.2"
    assert budget.client_ip(_request({})) == "10.0.0.5"
    assert budget.ip_hash("1.1.1.1") != "1.1.1.1"
