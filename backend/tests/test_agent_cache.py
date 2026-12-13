"""The three cache levels: investigation results (replay), tool results, repeated calls inside a run."""

import uuid

import pytest

from app.agent.cache import compute_cache_key
from app.agent.version import AGENT_VERSION
from tests.agent_harness import (
    CART,
    RUN_18,
    SHA3,
    Harness,
    run,
    run18_agent_steps,
    run18_diagnosis,
    run18_fix,
    run18_github,
)
from tests.api_harness import configure, finish, post
from tests.fake_github import OWNER, REPO, make_job, make_run
from tests.fake_llm import FakeScript


@pytest.fixture
def api(main, store, monkeypatch):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis(), fixes=[run18_fix()]))
    configure(main, monkeypatch, h)
    return h


def post_and_finish(main, harness):
    async def scenario():
        async with harness.serving():
            response = await post(main)
            await finish(main)
            return response
    return run(scenario())


# ---------------------------------------------------------------- level 1: investigation results

def test_same_key_replays_the_diagnosis_with_zero_llm_calls_and_proposes_fresh_actions(main, store, api):
    first = post_and_finish(main, api)
    assert first.status_code == 201 and first.json()["cache_hit"] is False
    first_id = uuid.UUID(first.json()["id"])
    calls_after_first = len(api.script.calls)
    assert calls_after_first > 0 and store.status(first_id) == "completed"

    second = post_and_finish(main, api)
    assert second.status_code == 201 and second.json()["cache_hit"] is True
    second_id = uuid.UUID(second.json()["id"])
    assert second_id != first_id
    assert len(api.script.calls) == calls_after_first  # zero new LLM calls (the patch is reused too)
    assert store.llm_calls(second_id) == 0
    assert store.status(second_id) == "completed"

    # replayed: the diagnosis only, up to its diagnosis_report; the action stage ran fresh
    first_types, types = store.types(first_id), store.types(second_id)
    end = first_types.index("diagnosis_report") + 1
    assert types[0] == "cache_hit" and types[1:end + 1] == first_types[:end]
    assert types[end + 1:] == ["actions_proposed", "fix_generated", "report"] == first_types[end:]
    (hit,) = store.payloads(second_id, "cache_hit")
    assert hit["cached_from_investigation_id"] == str(first_id) and hit["cached_at"]
    (diagnosis,) = store.payloads(second_id, "diagnosis_report")
    assert diagnosis["usage"]["llm_calls"] == 0 and diagnosis["original_usage"]["llm_calls"] > 0
    (fix,) = store.payloads(second_id, "fix_generated")
    assert fix["from_cache"] is True and fix["ok"] is True
    assert fix["diff"] == store.payloads(first_id, "fix_generated")[0]["diff"]
    (report,) = store.payloads(second_id, "report")
    assert report["usage"]["llm_calls"] == 0 and report["cached_from_investigation_id"] == str(first_id)
    assert report["verified_outcome"]["outcome"] == "suggested_patch"


def test_a_new_run_on_the_branch_changes_the_key_and_recomputes(main, store, api):
    first = post_and_finish(main, api)
    calls_after_first = len(api.script.calls)
    api.fake.add_run(make_run(119, "9" * 40, "success", 30), [make_job(1190, "success")])  # history changed

    second = post_and_finish(main, api)
    assert second.json()["cache_hit"] is False and second.json()["id"] != first.json()["id"]
    assert len(api.script.calls) > calls_after_first


def test_inflight_duplicate_returns_the_running_investigation(main, store, api):
    key, _ = run(compute_cache_key(lambda: api.fake, OWNER, REPO, RUN_18, None, "", AGENT_VERSION))
    running = run(store.create_investigation("u", OWNER, REPO, RUN_18, "read_only", cache_key=key,
                                             owner_id="another-process"))  # its heartbeat is live
    run(store.set_status(running["id"], "running"))

    response = run(post(main))
    assert response.status_code == 200
    assert response.json()["id"] == str(running["id"]) and response.json()["deduplicated"] is True
    assert len(store.investigations) == 1 and api.script.calls == []


def test_inflight_with_a_dead_owner_is_not_joined(main, store, api):
    """A 'running' row whose process stopped heartbeating would never finish: start a new investigation."""
    key, _ = run(compute_cache_key(lambda: api.fake, OWNER, REPO, RUN_18, None, "", AGENT_VERSION))
    dead = run(store.create_investigation("u", OWNER, REPO, RUN_18, "read_only", cache_key=key))
    run(store.set_status(dead["id"], "running"))
    store.lease(dead["id"], "a-dead-process", age_seconds=61)

    response = post_and_finish(main, api)
    assert response.status_code == 201 and response.json()["id"] != str(dead["id"])


def test_cache_key_parts():
    fake = run18_github()
    key, parts = run(compute_cache_key(lambda: fake, OWNER, REPO, RUN_18, None, "model-a", AGENT_VERSION))
    assert parts == {"repo": f"{OWNER}/{REPO}".lower(), "run_id": RUN_18, "job_id": None, "run_attempt": 1,
                     "newest_completed_run_id": RUN_18, "model": "model-a", "agent_version": AGENT_VERSION}
    other_model, _ = run(compute_cache_key(lambda: fake, OWNER, REPO, RUN_18, None, "model-b", AGENT_VERSION))
    other_version, _ = run(compute_cache_key(lambda: fake, OWNER, REPO, RUN_18, None, "model-a", "0"))
    assert len({key, other_model, other_version}) == 3


def test_failed_investigations_are_not_cached(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=f"https://github.com/{OWNER}/{REPO}/actions/runs/999",
                                       cache_key="k-failed")

    inv_id = run(scenario())
    assert store.status(inv_id) == "failed" and store.types(inv_id)[-1] == "error"
    assert store.inv_cache == {}


def test_completed_investigations_are_cached_under_their_key(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store, cache_key="k-ok")

    inv_id = run(scenario())
    assert store.inv_cache["k-ok"]["investigation_id"] == inv_id


# ---------------------------------------------------------------- level 2: tool results

def test_tool_results_are_cached_across_investigations(store):
    h = Harness(run18_github(), FakeScript(run18_agent_steps(), run18_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store), await h.investigate(store)

    first, second = run(scenario())
    first_hits = [r["cache_hit"] for r in store.payloads(first, "tool_result")]
    second_hits = [r["cache_hit"] for r in store.payloads(second, "tool_result")]
    assert not any(first_hits)
    assert second_hits and all(second_hits)  # agent tools AND the verifier's fetches
    assert {r.get("by") for r in store.payloads(second, "tool_result")} == {None, "verifier"}
    ttl = {key.split(":")[1]: t for key, t in h.tool_cache.ttls.items()}
    assert ttl["get_test_history"] == 600 and ttl["compare_commits"] is None and ttl["get_log_excerpt"] is None


def test_tool_cache_keys_runs_by_attempt_and_skips_branch_refs():
    from app.mcp_server.log_cache import LogCache
    from app.mcp_server.tool_cache import MemoryToolCache, cached_run_tool

    fake, cache = run18_github(), MemoryToolCache()
    fake.files[("tests/test_cart.py", "main")] = "x = 1\n"
    args = {"owner": OWNER, "repo": REPO, "run_id": RUN_18}

    async def call(name, **extra):
        return await cached_run_tool(name, {**args, **extra} if name != "get_file_snippet" else
                                     {"owner": OWNER, "repo": REPO, **extra}, lambda: fake, LogCache(), cache)

    async def scenario():
        out = [(await call("get_failed_run_summary"))[2], (await call("get_failed_run_summary"))[2]]
        fake.runs[RUN_18] = fake.runs[RUN_18].model_copy(update={"run_attempt": 2})
        fake.jobs[(RUN_18, 2)] = fake.jobs[(RUN_18, 1)]
        out.append((await call("get_failed_run_summary"))[2])  # a rerun: new key
        out.append((await call("get_file_snippet", path="tests/test_cart.py", ref="main"))[2])
        out.append((await call("get_file_snippet", path="tests/test_cart.py", ref="main"))[2])
        out.append((await call("get_file_snippet", path="tests/test_cart.py", ref=SHA3))[2])
        out.append((await call("get_file_snippet", path="tests/test_cart.py", ref=SHA3))[2])
        return out

    assert run(scenario()) == [False, True, False, False, False, False, True]


# ---------------------------------------------------------------- repeated calls inside one investigation

def test_a_repeated_identical_tool_call_is_not_run_again(store):
    compare = ("compare_commits", {"owner": OWNER, "repo": REPO, "run_id": RUN_18})
    same_but_spelled_differently = ("compare_commits", {"owner": OWNER.upper(), "repo": REPO, "run_id": RUN_18})
    h = Harness(run18_github(), FakeScript([[compare], [same_but_spelled_differently]], run18_diagnosis()))

    async def scenario():
        async with h.serving():
            return await h.investigate(store)

    inv_id = run(scenario())
    agent_results = [r for r in store.payloads(inv_id, "tool_result") if r.get("by") != "verifier"]
    assert [r.get("duplicate", False) for r in agent_results] == [False, True]
    verifier_tools = [r["tool"] for r in store.payloads(inv_id, "tool_result") if r.get("by") == "verifier"]
    assert "compare_commits" not in verifier_tools  # the gate reused the agent's compare as well
    third_prompt = h.script.prompts[2]
    assert third_prompt[-1].content == "(already retrieved above)"
    assert store.payloads(inv_id, "report")[0]["usage"]["tool_calls"] == 1
    assert CART in {f["test_id"] for f in store.payloads(inv_id, "report")[0]["findings"]}
