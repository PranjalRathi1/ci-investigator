"""The evidence gate's waits (live: 40 s, with a 22 s gap between the diagnosis and the first verifier event).

What made it wait, all found with fakes plus injected latency (no network):
1. every verifier event was held back until a test's whole fetch chain had finished;
2. the failing tests were gathered one after another;
3. the import graph read one file at a time and started only after history, diff and log excerpt;
4. every fetch opened a new GitHub client (a new TLS connection), and the ingest's log download didn't go
   through the log cache, so the gate's first get_log_excerpt downloaded the log again.
"""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager

import pytest

import app.agent.graph as graph
from app.agent.graph import build_subjects
from app.mcp_server.log_cache import LogCache
from app.rules.evidence import EvidenceSource, Gathering, decide, gather_facts
from tests.agent_harness import (DEMO_CART, NOTIFY, Harness, demo_agent_steps, demo_diagnosis, demo_history_github,
                                 run)
from tests.fake_llm import FakeScript
from tests.test_fixture_gate import RUN_18, proposal_for

DEMO_RUN_URL = "https://github.com/octo/demo/actions/runs/318"
FETCH_SECONDS = 0.1


def recorded_run18(agent_tools=("compare_commits", "get_test_history", "get_log_excerpt")):
    """The recorded REAL run #18: what the agent had fetched, and a fetch that serves the rest after a delay."""
    fixture = json.loads(RUN_18.read_text(encoding="utf-8"))
    pool = EvidenceSource(fixture["owner"], fixture["repo"], fixture["tool_results"], None)

    async def fetch(tool: str, args: dict) -> dict | None:
        await asyncio.sleep(FETCH_SECONDS)
        payload = pool._find(tool, {k: v for k, v in args.items() if k not in ("owner", "repo")})
        return payload if isinstance(payload, dict) else None

    known = [r for r in fixture["tool_results"] if r["tool"] in agent_tools]
    facts = {"owner": fixture["owner"], "repo": fixture["repo"], "run_id": fixture["run_id"], "run": fixture["run"],
             "jobs": fixture["jobs"]}
    jobs = {j["job_id"]: j for j in fixture["jobs"]}
    items = [(s, jobs[s["job_id"]], proposal_for(s["id"], fixture["expected"].get(s["id"]))) for s in build_subjects(facts)]
    return fixture, known, fetch, items


def judged(fixture, items, gathered) -> list[dict]:
    out = []
    for (subject, _job, proposal), facts in zip(items, gathered):
        finding = decide(facts, proposal, owner=fixture["owner"], repo=fixture["repo"],
                         head_sha=fixture["run"]["head_sha"]).model_dump()
        out.append({**finding, "verifier_calls": facts.verifier_calls})
    return out


@pytest.mark.skipif(not RUN_18.exists(), reason="run #18 fixture not recorded")
def test_the_real_run18_gate_is_twice_as_fast_and_decides_exactly_the_same():
    fixture, known, fetch, items = recorded_run18()

    async def sequential():
        source = EvidenceSource(fixture["owner"], fixture["repo"], known, fetch)
        start = time.monotonic()
        out = [await gather_facts(s, j, fixture["run"], p, source, fixture["run_id"]) for s, j, p in items]
        return out, time.monotonic() - start

    async def concurrent():
        source = EvidenceSource(fixture["owner"], fixture["repo"], known, fetch)
        start = time.monotonic()
        gathering = Gathering(items, fixture["run"], source, fixture["run_id"])
        out = [await gathering.facts(i) for i in range(len(items))]
        return out, time.monotonic() - start

    before, slow = run(sequential())
    after, fast = run(concurrent())
    assert judged(fixture, items, after) == judged(fixture, items, before)  # findings, rule checks, attributions
    assert [len(f.fetched_by_verifier) for f in after] == [7, 4]
    # 7 fetch rounds one test after the other (test file, cart.py, __init__ + pricing.py, the versions; then
    # 3 for notifications) against 4 rounds for both at once
    assert slow >= 7 * FETCH_SECONDS and fast < 6 * FETCH_SECONDS, (slow, fast)


def test_the_package_and_its_submodule_are_read_together_and_give_the_same_graph():
    from tests.test_evidence import graph_of
    files = {"tests/test_cart.py": "from shop import pricing\n", "shop/__init__.py": "",
             "shop/pricing.py": "import decimal\n"}
    reads: list[str] = []
    g = graph_of(files, reads=reads)
    assert g.chain_to("shop/pricing.py") == ["tests/test_cart.py", "shop/pricing.py"]
    assert sorted(reads) == ["shop/__init__.py", "shop/pricing.py", "tests/test_cart.py"]


# ---------------------------------------------------------------- through the graph

def investigate(store, h: Harness) -> uuid.UUID:
    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=DEMO_RUN_URL)
    return run(scenario())


def demo() -> Harness:
    return Harness(demo_history_github(), FakeScript(demo_agent_steps(), demo_diagnosis()))


def test_verifier_events_stream_and_both_tests_are_gathered_at_once(store):
    h = demo()
    inv_id = investigate(store, h)
    events = store.events[inv_id]
    types = [e["type"] for e in events]
    gate = events[types.index("diagnosis_proposed") + 1: types.index("diagnosis_report")]
    first_check = next(i for i, e in enumerate(gate) if e["type"] == "evidence_check")
    before_first_check = [e["payload"] for e in gate[:first_check] if e["type"] == "tool_result"]
    # the second test's files were fetched (and shown) before the first test's finding was decided
    assert any("notifications" in (p.get("summary") or "") for p in before_first_check)
    checks = [e["payload"]["test_id"] for e in gate if e["type"] == "evidence_check"]
    assert checks == [DEMO_CART, NOTIFY]  # still decided in subject order


def test_the_gate_uses_one_github_client_for_all_its_fetches(store, monkeypatch):
    h = demo()
    clients, made = [], []
    original_provider, original_tool = h.provider, graph.cached_run_tool

    @asynccontextmanager
    async def provider():
        async with original_provider() as deps:
            def verifier_github():
                made.append(1)
                return h.fake
            deps.verifier_github = verifier_github
            yield deps

    async def spy(tool, args, github_factory, *rest):
        clients.append(github_factory())
        return await original_tool(tool, args, github_factory, *rest)

    h.provider = provider
    monkeypatch.setattr(graph, "cached_run_tool", spy)
    investigate(store, h)
    assert len(clients) >= 5 and len({id(c) for c in clients}) == 1  # the same borrowed client every time


def test_the_ingest_log_download_is_reused_by_the_gate(store):
    h = demo()
    inv_id = investigate(store, h)
    gate_excerpts = [p for p in store.payloads(inv_id, "tool_result")
                     if p.get("by") == "verifier" and p["tool"] == "get_log_excerpt"]
    assert gate_excerpts  # the gate did ask for the log excerpt
    downloads = h.fake.log_downloads  # the history tool also reads earlier runs' logs: each one once
    assert len(downloads) == len(set(downloads)) and downloads.count(3181) == 1  # run 318's job: by the ingest


def test_concurrent_requests_for_one_log_share_one_download():
    class SlowLogs:
        def __init__(self):
            self.calls = 0

        async def get_job_logs(self, owner, repo, job_id):
            self.calls += 1
            await asyncio.sleep(0.01)
            return f"log of {job_id}"

    async def scenario():
        cache, gh = LogCache(), SlowLogs()
        texts = await asyncio.gather(*(cache.get(gh, "o", "r", 7) for _ in range(3)), cache.get(gh, "o", "r", 8))
        return texts, gh.calls, cache.downloads, await cache.get(gh, "o", "r", 7)

    texts, calls, downloads, again = run(scenario())
    assert texts == ["log of 7"] * 3 + ["log of 8"] and calls == downloads == 2 and again == "log of 7"


def test_a_failed_log_download_is_not_kept():
    class Flaky:
        def __init__(self):
            self.calls = 0

        async def get_job_logs(self, owner, repo, job_id):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary")
            return "log"

    async def scenario():
        cache, gh = LogCache(), Flaky()
        with pytest.raises(RuntimeError):
            await cache.get(gh, "o", "r", 1)
        await asyncio.sleep(0)  # the done-callback drops the failed download
        return await cache.get(gh, "o", "r", 1), gh.calls

    assert run(scenario()) == ("log", 2)
