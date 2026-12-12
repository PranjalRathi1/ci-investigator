"""Writes the event lists the frontend tests render (frontend/tests/fixtures/*.json), produced by the REAL graph
with FakeLLM + FakeGitHub (simulated writes and CI) + the in-memory store. Nothing reaches OpenAI or GitHub, and
backend/.env is never read. Run from backend/ after changing an event payload:

    .venv/Scripts/python -m tests.export_ui_fixtures
"""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

os.environ.pop("OPENAI_API_KEY", None)

import app.db.repo as repo_module  # noqa: E402
from app.agent import plain  # noqa: E402
from tests.agent_harness import (DEMO_CART, DEMO_RUN_URL, DEMO_RUNS, ENV_RUN_URL, NOTIFY, Harness,  # noqa: E402
                                 demo_agent_steps, demo_diagnosis, demo_fix, demo_history_github, demo_sha,
                                 env_failure_diagnosis, env_failure_github)
from tests.fake_github import ci_plan  # noqa: E402
from tests.fake_llm import FakeScript  # noqa: E402
from tests.fake_store import FakeStore  # noqa: E402

OUT = Path(__file__).resolve().parents[2] / "frontend" / "tests" / "fixtures"

RUN18_SUMMARY = (
    "test_total_with_tax_on_half_cent_boundary is a regression (high confidence): shop/pricing.py lost "
    "ROUND_HALF_UP in the last change, so a draft fix PR is proposed. test_order_confirmation_is_delivered is "
    "flaky (high confidence); it is watched in the fix PR's CI, not re-run separately.\n"
    f"{plain.PLAIN_MARKER}\n"
    "[1] What broke: The cart total with sales tax now comes out as 35.42 instead of 35.43, after a recent change "
    "to the price rounding. What to do: Restore the old rounding in the tax calculation.\n"
    "[2] What broke: The order e-mail check failed once by chance; nothing in its code changed. What to do: Run "
    "the tests again.")
ENV_SUMMARY = (
    "The Install step failed: requirements.txt pins pytest==99.0.0, which doesn't exist. This is a setup problem, "
    "not a code problem, so no fix PR is proposed.\n"
    f"{plain.PLAIN_MARKER}\n"
    "[1] What broke: The tests never ran, because the setup step couldn't install the testing tool: the version "
    "asked for doesn't exist. What to do: Change the version in requirements.txt to one that exists.")


def _install_store() -> FakeStore:
    store = FakeStore()
    start = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)
    ticks = iter(range(10_000))
    store.now = lambda: start + timedelta(seconds=2 * next(ticks))  # stable times in the fixtures
    for name in FakeStore.FUNCTIONS:
        setattr(repo_module, name, getattr(store, name))
    return store


def _demo_harness() -> Harness:
    fake = demo_history_github()
    for number, *_ in DEMO_RUNS:
        fake.files[("README.md", demo_sha(number))] = ("# Corner Shop\n\nA tiny online shop: carts, prices with "
                                                        "sales tax, shipping and order e-mails.\n")
    return Harness(fake, FakeScript(demo_agent_steps(), demo_diagnosis(), fixes=[demo_fix()], summary=RUN18_SUMMARY))


async def _no_wait(_seconds: float) -> None:
    return None


def _dump(store: FakeStore, inv_id, name: str, mode: str, files: dict[str, str] | None = None) -> None:
    inv = store.investigations[inv_id]
    events = [{"seq": e["seq"], "type": e["type"], "payload": e["payload"],
               "created_at": e["created_at"].isoformat()} for e in store.events[inv_id]]
    investigation = {"id": str(inv_id), "run_url": inv["run_url"], "owner": inv["owner"], "repo": inv["repo"],
                     "run_id": inv["run_id"], "mode": mode, "status": inv["status"], "error": None,
                     "created_at": "2026-12-12T09:30:00+00:00", "updated_at": "2026-12-12T09:30:00+00:00"}
    OUT.mkdir(parents=True, exist_ok=True)
    # files: the patched files as they were before the fix, so a test can `git apply --check` the patch
    data = {"investigation": investigation, "events": events, "original_files": files or {}}
    text = json.dumps(data, indent=1, ensure_ascii=False, default=str)
    (OUT / f"{name}.json").write_text(text + "\n", encoding="utf-8")
    print(f"{name}: {len(events)} events, status {inv['status']}")


async def run18_flaky_noise_then_green() -> None:
    """Run #18, actionable: approve the fix → the PR's CI is red only from the known-flaky test → approve the
    re-run → it passes → verified (final state: green)."""
    store = _install_store()
    h = _demo_harness()
    h._poll_sleep = _no_wait
    h.fake.pr_ci_plans = [ci_plan(failed=[(NOTIFY, "assert False is True")], passed=[DEMO_CART])]
    h.fake.rerun_plans = [ci_plan(passed=[DEMO_CART, NOTIFY])]
    async with h.serving():
        inv_id = await h.investigate(store, run_url=DEMO_RUN_URL, mode="actionable")
        await h.answer(store, inv_id)
        await h.answer(store, inv_id)
    _dump(store, inv_id, "run18_noise_then_green", "actionable")


async def run18_read_only() -> None:
    store = _install_store()
    h = _demo_harness()
    async with h.serving():
        inv_id = await h.investigate(store, run_url=DEMO_RUN_URL, mode="read_only")
    _dump(store, inv_id, "run18_read_only", "read_only",
          files={"shop/pricing.py": h.fake.files[("shop/pricing.py", demo_sha(18))]})


async def env_failure() -> None:
    store = _install_store()
    h = Harness(env_failure_github(), FakeScript([], env_failure_diagnosis(), summary=ENV_SUMMARY))
    async with h.serving():
        inv_id = await h.investigate(store, run_url=ENV_RUN_URL, mode="actionable")
    _dump(store, inv_id, "env_failure", "actionable")


async def main() -> None:
    await run18_flaky_noise_then_green()
    await run18_read_only()
    await env_failure()


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
