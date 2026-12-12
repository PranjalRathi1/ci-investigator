"""The action stage: propose → approve (LangGraph interrupt) → execute → verify with the real (here: simulated)
CI → retry once or hand over. FakeLLM + FakeGitHub with simulated CI; nothing reaches OpenAI or GitHub."""

import asyncio
import uuid

import httpx
import pytest

from app.actions import ci
from app.agent.action_stage import action_id_of
from app.agent.runner import resume_investigation
from tests.agent_harness import (
    DEMO_CART,
    NOTIFY,
    DEMO_RUN_18,
    DEMO_RUN_URL,
    Harness,
    demo_agent_steps,
    demo_diagnosis,
    demo_fix,
    demo_history_github,
    demo_run7_agent_steps,
    demo_run7_diagnosis,
    demo_sha,
    run,
)
from tests.api_harness import configure, finish
from tests.fake_github import OWNER, REPO, ci_plan
from tests.fake_llm import FakeScript

RUN_7_URL = f"https://github.com/{OWNER}/{REPO}/actions/runs/307"
TAX = "AssertionError: assert Decimal('35.42') == Decimal('35.43')"
GREEN = ci_plan(passed=[DEMO_CART, NOTIFY])
STILL_RED = ci_plan(failed=[(DEMO_CART, TAX)], passed=[NOTIFY])
FLAKY_NOISE = ci_plan(failed=[(NOTIFY, "assert False is True")], passed=[DEMO_CART])
SECOND_FIX = demo_fix(new='.quantize(Decimal("0.01"), ROUND_HALF_UP)')  # a different patch


def demo_harness(fixes=None, **script) -> Harness:
    return Harness(demo_history_github(),
                   FakeScript(demo_agent_steps(), demo_diagnosis(), fixes=fixes or [demo_fix()], **script))


def flaky_harness() -> Harness:
    return Harness(demo_history_github(), FakeScript(demo_run7_agent_steps(), demo_run7_diagnosis()))


def until_approval(store, h: Harness, run_url: str = DEMO_RUN_URL, mode: str = "actionable") -> uuid.UUID:
    async def scenario():
        async with h.serving():
            return await h.investigate(store, run_url=run_url, mode=mode)
    return run(scenario())


def answer(store, h: Harness, inv_id: uuid.UUID, decision: str = "approve") -> dict:
    async def scenario():
        async with h.serving():
            return await h.answer(store, inv_id, decision)
    return run(scenario())


def payload(store, inv_id, event_type: str, index: int = -1) -> dict:
    return store.payloads(inv_id, event_type)[index]


def outcome(store, inv_id) -> dict:
    return payload(store, inv_id, "report")["verified_outcome"]


def write_kinds(h: Harness) -> list[str]:
    return [w[0] for w in h.fake.writes]


# ---------------------------------------------------------------- run #18: regression + flaky in one run

def test_run18_proposes_one_fix_pr_and_no_rerun_then_ci_verifies_the_fix(store):
    h = demo_harness()
    h.fake.pr_ci_plans = [GREEN]
    inv_id = until_approval(store, h)

    proposed = payload(store, inv_id, "actions_proposed")
    assert proposed["kind"] == "fix_pr" and proposed["executable"] is True
    assert proposed["tests"] == [DEMO_CART] and proposed["known_flaky"] == [NOTIFY]
    assert "rerun" in proposed["why_not"].lower() or "re-run" in proposed["why_not"].lower()
    fix = payload(store, inv_id, "fix_generated")
    assert fix["ok"] is True and fix["files"] == ["shop/pricing.py"] and fix["lines_changed"] == 2
    assert "+" in fix["diff"] and "rounding=ROUND_HALF_UP" in fix["diff"]
    assert all(c["passed"] for c in fix["validation_checks"])
    asked = payload(store, inv_id, "approval_requested")
    assert asked["kind"] == "fix_pr" and asked["diff"] == fix["diff"] and asked["evidence_links"]
    assert store.status(inv_id) == "awaiting_approval" and h.fake.writes == []  # nothing before approval
    (action,) = store.actions.values()
    assert action["status"] == "pending" and action["action_id"] == asked["action_id"]
    assert action_id_of("fix_pr", action["payload"]) == asked["action_id"]

    answer(store, h, inv_id)
    branch = f"ci-fix/{str(inv_id)[:8]}-1"
    assert write_kinds(h) == ["create_branch", "update_file", "create_draft_pr"]  # never a re-run, never a merge
    assert h.fake.prs[branch].draft is True and h.fake.prs[branch].base_branch == "main"
    assert h.fake.prs[branch].title == f"[CI Investigator] Fix: {DEMO_CART}"
    assert str(inv_id) in h.fake.pr_bodies[branch] and "Rationale" in h.fake.pr_bodies[branch]
    executed = payload(store, inv_id, "action_executed")
    assert executed["pr_url"] == h.fake.prs[branch].html_url and executed["branch"] == branch
    statuses = [(e["status"], e["conclusion"]) for e in store.payloads(inv_id, "ci_status")]
    assert statuses == [("pending", None), ("queued", None), ("in_progress", None), ("completed", "success")]
    assert h.polls and set(h.polls) == {15.0}
    result = payload(store, inv_id, "verification_result")
    assert result["outcome"] == "verified_fixed"
    assert {"test_id": DEMO_CART, "outcome": "passed"} in result["per_test_outcomes"]
    final = outcome(store, inv_id)
    assert final["outcome"] == "verified_fixed" and final["handover"] is None
    assert store.status(inv_id) == "completed" and store.types(inv_id)[-1] == "report"
    assert store.actions[(inv_id, asked["action_id"])]["status"] == "executed"


def test_red_only_from_known_flaky_tests_offers_a_new_approved_rerun(store):
    h = demo_harness()
    h.fake.pr_ci_plans = [FLAKY_NOISE]
    h.fake.rerun_plans = [GREEN]
    inv_id = until_approval(store, h)
    answer(store, h, inv_id)

    first = payload(store, inv_id, "verification_result")
    assert first["outcome"] == "verified_fixed_flaky_noise"
    rerun_ask = payload(store, inv_id, "approval_requested")
    assert rerun_ask["kind"] == "rerun_failed_jobs" and rerun_ask["noise"] is True
    assert rerun_ask["run_id"] == first["run_id"] and rerun_ask["tests"] == [NOTIFY]
    assert store.status(inv_id) == "awaiting_approval"
    assert "rerun_failed_jobs" not in write_kinds(h)  # not without its own approval

    answer(store, h, inv_id)
    assert write_kinds(h)[-1] == "rerun_failed_jobs"
    last = payload(store, inv_id, "verification_result")
    assert last["outcome"] == "verified_passed_on_rerun" and last["noise"] is True
    final = outcome(store, inv_id)
    assert final["outcome"] == "verified_fixed"
    assert store.status(inv_id) == "completed"
    # the final report ends on the final state (green), not on the flaky-noise step before it
    assert final["detail"].endswith("so PR #1's checks are green")
    assert payload(store, inv_id, "report")["plain_outcome"] == (
        "Fix verified: PR #1's checks are green (the randomly failing check passed when re-run).")


def test_still_failing_gets_a_second_patch_with_its_own_approval_then_hands_over(store):
    h = demo_harness(fixes=[demo_fix(), SECOND_FIX])
    h.fake.pr_ci_plans = [STILL_RED, STILL_RED]
    inv_id = until_approval(store, h)
    answer(store, h, inv_id)

    assert payload(store, inv_id, "verification_result")["outcome"] == "still_failing"
    second = payload(store, inv_id, "approval_requested")
    assert second["kind"] == "fix_pr" and second["attempt"] == 2 and store.status(inv_id) == "awaiting_approval"
    fix_prompt = h.script.calls[-1]
    assert fix_prompt["role"] == "fix"
    differs = [c for c in payload(store, inv_id, "fix_generated")["validation_checks"]
               if c["check"] == "edits.differs_from_previous_attempt"]
    assert differs and differs[0]["passed"] is True

    answer(store, h, inv_id)
    assert write_kinds(h).count("create_draft_pr") == 2
    assert set(h.fake.prs) == {f"ci-fix/{str(inv_id)[:8]}-1", f"ci-fix/{str(inv_id)[:8]}-2"}
    handover = payload(store, inv_id, "handover")
    assert "Both fix attempts still fail" in handover["reason"]
    assert any("Draft PR (attempt 2)" == link["label"] for link in handover["links"])
    assert handover["look_at"] and handover["tried"]
    final = outcome(store, inv_id)
    assert final["outcome"] == "still_failing" and final["fix_attempts"] == 2 and final["handover"]
    assert h.script.roles().count("fix") == 2  # max 2 attempts
    assert store.status(inv_id) == "completed"


def test_the_second_attempt_sees_the_new_failure(store):
    h = demo_harness(fixes=[demo_fix(), SECOND_FIX])
    h.fake.pr_ci_plans = [ci_plan(failed=[(DEMO_CART, "AssertionError: still 35.42 after the first fix")],
                                  passed=[NOTIFY]), GREEN]
    seen: list[str] = []
    original = h.script.next_fix

    def spy(messages):
        seen.append(messages[-1].content)
        return original(messages)

    h.script.next_fix = spy
    inv_id = until_approval(store, h)
    answer(store, h, inv_id)
    answer(store, h, inv_id)
    assert len(seen) == 2 and "still 35.42 after the first fix" in seen[1]
    assert "still 35.42" not in seen[0]
    assert outcome(store, inv_id)["outcome"] == "verified_fixed"


def test_a_fix_touching_a_test_file_is_regenerated_once_then_handed_over(store):
    cheat = {"edits": [{"path": DEMO_CART.split("::")[0], "old_snippet": 'Decimal("35.43")',
                        "new_snippet": 'Decimal("35.42")'}],
             "rationale": "Update the expected value.", "risk_notes": "None."}
    h = demo_harness(fixes=[cheat])
    inv_id = until_approval(store, h)

    fixes = store.payloads(inv_id, "fix_generated")
    assert [f["generation"] for f in fixes] == [1, 2] and not any(f["ok"] for f in fixes)
    for f in fixes:
        failed = {c["check"] for c in f["validation_checks"] if not c["passed"]}
        assert "scope.no_test_files" in failed
    assert h.script.roles().count("fix") == 2
    assert "approval_requested" not in store.types(inv_id) and h.fake.writes == []
    assert "failed the fix rules twice" in payload(store, inv_id, "handover")["reason"]
    assert outcome(store, inv_id)["outcome"] == "handed_over"
    assert store.status(inv_id) == "completed"


def test_feedback_from_the_first_generation_reaches_the_second(store):
    bad = {"edits": [{"path": "shop/pricing.py", "old_snippet": "not in the file", "new_snippet": "x"}],
           "rationale": "r", "risk_notes": "n"}
    h = demo_harness(fixes=[bad, demo_fix()])
    h.fake.pr_ci_plans = [GREEN]
    seen: list[str] = []
    original = h.script.next_fix
    h.script.next_fix = lambda messages: (seen.append(messages[-1].content), original(messages))[1]
    inv_id = until_approval(store, h)
    assert len(seen) == 2 and "edits.old_snippet_found_once" in seen[1]
    assert payload(store, inv_id, "approval_requested")["kind"] == "fix_pr"


def test_branch_moved_after_approval_hands_over_and_pushes_nothing(store):
    h = demo_harness()
    inv_id = until_approval(store, h)
    moved = "ab" * 20
    for (path, ref), text in list(h.fake.files.items()):
        if ref == demo_sha(18):
            h.fake.files[(path, moved)] = text
    h.fake.files[("shop/pricing.py", moved)] = h.fake.files[("shop/pricing.py", demo_sha(18))].replace(
        '.quantize(Decimal("0.01"))', '.quantize(Decimal("0.001"))')
    h.fake.branches["main"] = moved

    answer(store, h, inv_id)
    assert h.fake.writes == []
    handover = payload(store, inv_id, "handover")
    assert ci.BRANCH_MOVED in handover["reason"] and "Nothing was pushed" in handover["reason"]
    (action,) = store.actions.values()
    assert action["status"] == "failed"
    assert outcome(store, inv_id)["outcome"] == "handed_over"
    assert "action_executed" not in store.types(inv_id)


# ---------------------------------------------------------------- flaky only: re-run the failed jobs

def test_flaky_only_proposes_a_rerun_that_passes(store):
    h = flaky_harness()
    h.fake.rerun_plans = [ci_plan(passed=[NOTIFY])]
    inv_id = until_approval(store, h, RUN_7_URL)
    proposed = payload(store, inv_id, "actions_proposed")
    assert proposed["kind"] == "rerun_failed_jobs" and proposed["tests"] == [NOTIFY]
    assert "fix_generated" not in store.types(inv_id) and "fix" not in h.script.roles()
    asked = payload(store, inv_id, "approval_requested")
    assert asked["run_id"] == 307 and asked["run_attempt"] == 1

    answer(store, h, inv_id)
    assert h.fake.writes == [("rerun_failed_jobs", 307)]
    assert payload(store, inv_id, "action_executed")["rerun_attempt"] == 2
    result = payload(store, inv_id, "verification_result")
    assert result["outcome"] == "verified_passed_on_rerun" and result["run_attempt"] == 2
    assert outcome(store, inv_id)["outcome"] == "verified_passed_on_rerun"


def test_flaky_rerun_that_fails_again_hands_over_without_looping(store):
    h = flaky_harness()
    h.fake.rerun_plans = [ci_plan(failed=[(NOTIFY, "assert False is True")])]
    inv_id = until_approval(store, h, RUN_7_URL)
    answer(store, h, inv_id)
    assert payload(store, inv_id, "verification_result")["outcome"] == "failed_again"
    assert len(store.payloads(inv_id, "approval_requested")) == 1  # no loop
    assert payload(store, inv_id, "handover")["reason"].startswith("CI result:")
    assert h.fake.writes == [("rerun_failed_jobs", 307)]


def test_rerun_is_not_triggered_again_when_github_shows_a_newer_attempt(store):
    h = flaky_harness()
    h.fake.rerun_plans = [ci_plan(passed=[NOTIFY])]
    inv_id = until_approval(store, h, RUN_7_URL)
    run(h.fake.rerun_failed_jobs(OWNER, REPO, 307))  # someone (or an earlier try) already re-ran it
    h.fake.writes.clear()

    answer(store, h, inv_id)
    assert h.fake.writes == []
    assert payload(store, inv_id, "action_executed")["triggered"] is False
    assert payload(store, inv_id, "verification_result")["outcome"] == "verified_passed_on_rerun"


def test_timeout_without_a_ci_result_hands_over(store):
    h = flaky_harness()
    h.fake.rerun_plans = [ci_plan(passed=[NOTIFY], ticks=10_000)]
    inv_id = until_approval(store, h, RUN_7_URL)
    answer(store, h, inv_id)
    result = payload(store, inv_id, "verification_result")
    assert result["outcome"] == "timeout" and "10 minutes" in result["detail"]
    assert len(h.polls) == 600 / 15
    assert "handover" in store.types(inv_id) and outcome(store, inv_id)["outcome"] == "timeout"


# ---------------------------------------------------------------- reject, read-only, idempotency

def test_reject_executes_nothing(store):
    h = demo_harness()
    inv_id = until_approval(store, h)
    answer(store, h, inv_id, "reject")
    assert h.fake.writes == []
    assert outcome(store, inv_id)["outcome"] == "rejected_by_user"
    assert "action_executed" not in store.types(inv_id) and store.status(inv_id) == "completed"
    (action,) = store.actions.values()
    assert action["status"] == "rejected"


def test_read_only_never_executes_but_shows_the_suggested_patch(store):
    h = demo_harness()
    inv_id = until_approval(store, h, mode="read_only")
    proposed = payload(store, inv_id, "actions_proposed")
    assert proposed["kind"] == "fix_pr" and proposed["executable"] is False
    fix = payload(store, inv_id, "fix_generated")
    assert fix["ok"] is True and fix["suggested_only"] is True and fix["diff"]
    assert "approval_requested" not in store.types(inv_id) and store.actions == {}
    assert h.fake.writes == [] and store.status(inv_id) == "completed"
    assert outcome(store, inv_id)["outcome"] == "suggested_patch"


def test_an_existing_fix_branch_and_draft_pr_are_reused(store):
    h = demo_harness()
    h.fake.pr_ci_plans = [GREEN]
    inv_id = until_approval(store, h)
    branch = f"ci-fix/{str(inv_id)[:8]}-1"
    head = demo_sha(18)
    patched = h.fake.files[("shop/pricing.py", head)].replace(
        '.quantize(Decimal("0.01"))', '.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)')

    async def pushed_before():  # e.g. the server died right after pushing
        await h.fake.create_branch(OWNER, REPO, branch, head)
        current = await h.fake.get_file(OWNER, REPO, "shop/pricing.py", branch)
        await h.fake.update_file(OWNER, REPO, "shop/pricing.py", patched, current.sha, branch, "m")
        await h.fake.create_draft_pr(OWNER, REPO, branch, "main", "t", "b")
    run(pushed_before())
    h.fake.writes.clear()

    answer(store, h, inv_id)
    assert h.fake.writes == []  # nothing pushed or opened twice
    assert payload(store, inv_id, "action_executed")["reused"] is True
    assert outcome(store, inv_id)["outcome"] == "verified_fixed"


def test_writes_outside_the_demo_repo_are_refused(store):
    h = demo_harness()
    h.fake.demo_repo = "someone/else"
    inv_id = until_approval(store, h)
    answer(store, h, inv_id)
    assert h.fake.writes == []
    assert "GitHub refused the action" in payload(store, inv_id, "handover")["reason"]


# ---------------------------------------------------------------- recovery

def test_waiting_ci_resumes_polling_from_the_checkpoint_without_acting_twice(store):
    h = demo_harness()
    h.fake.pr_ci_plans = [GREEN]
    inv_id = until_approval(store, h)

    async def server_stops_while_polling():
        async with h.serving():
            polling = asyncio.Event()

            async def hangs(seconds):
                h.polls.append(seconds)
                polling.set()
                await asyncio.Event().wait()

            h._poll_sleep = hangs
            task = asyncio.create_task(h.answer(store, inv_id))
            await polling.wait()
            task.cancel()  # what a shutdown does to the running task
            await asyncio.gather(task, return_exceptions=True)
            del h._poll_sleep
    run(server_stops_while_polling())
    assert store.status(inv_id) == "waiting_ci"  # not "interrupted": startup resumes it
    assert write_kinds(h) == ["create_branch", "update_file", "create_draft_pr"]

    async def startup():
        async with h.serving():
            await resume_investigation(inv_id, h.provider, h.checkpointer)
    run(startup())
    assert write_kinds(h) == ["create_branch", "update_file", "create_draft_pr"]  # executed once
    assert len(store.payloads(inv_id, "action_executed")) == 1
    assert outcome(store, inv_id)["outcome"] == "verified_fixed"
    assert store.status(inv_id) == "completed"


# ---------------------------------------------------------------- the API: approve / reject / 409 / 429 / resume

@pytest.fixture
def api(main, store, monkeypatch):
    h = demo_harness()
    h.fake.pr_ci_plans = [GREEN, GREEN, GREEN]
    configure(main, monkeypatch, h, demo_repo=f"{OWNER}/{REPO}", max_actions_per_day="10",
              max_actions_per_ip_per_day="3")
    return h


async def call(main, method: str, path: str, json: dict | None = None, headers: dict | None = None):
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, json=json, headers=headers or {})


def start(main, api, run_url: str = DEMO_RUN_URL, headers: dict | None = None) -> uuid.UUID:
    async def scenario():
        async with api.serving():
            response = await call(main, "POST", "/investigations", {"run_url": run_url}, headers)
            await finish(main)
            return response
    response = run(scenario())
    assert response.status_code == 201, response.text
    assert response.json()["mode"] == "actionable"
    return uuid.UUID(response.json()["id"])


def decide(main, api, inv_id, action_id, verb="approve", body=None, headers=None) -> httpx.Response:
    async def scenario():
        async with api.serving():
            response = await call(main, "POST", f"/investigations/{inv_id}/actions/{action_id}/{verb}", body, headers)
            await finish(main)
            return response
    return run(scenario())


def test_api_approve_runs_the_action_to_a_verified_outcome(main, store, api):
    inv_id = start(main, api)
    assert store.status(inv_id) == "awaiting_approval"
    action_id = payload(store, inv_id, "approval_requested")["action_id"]
    response = decide(main, api, inv_id, action_id)
    assert response.status_code == 200 and response.json()["status"] == "approved"
    assert outcome(store, inv_id)["outcome"] == "verified_fixed" and store.status(inv_id) == "completed"
    assert store.actions[(inv_id, action_id)]["approver_ip_hash"]


def test_api_reject_with_a_reason(main, store, api):
    inv_id = start(main, api)
    action_id = payload(store, inv_id, "approval_requested")["action_id"]
    response = decide(main, api, inv_id, action_id, "reject", {"reason": "I'll fix it myself"})
    assert response.status_code == 200 and response.json()["status"] == "rejected"
    final = outcome(store, inv_id)
    assert final["outcome"] == "rejected_by_user" and "I'll fix it myself" in final["detail"]
    assert api.fake.writes == []


def test_api_stale_or_changed_action_ids_get_409(main, store, api):
    inv_id = start(main, api)
    action_id = payload(store, inv_id, "approval_requested")["action_id"]
    assert decide(main, api, inv_id, "0" * 20).status_code == 409  # unknown / changed payload
    store.actions[(inv_id, action_id)]["payload"]["diff"] += "+tampered\n"  # payload no longer matches its id
    assert decide(main, api, inv_id, action_id).status_code == 409
    store.actions[(inv_id, action_id)]["payload"]["diff"] = payload(store, inv_id, "approval_requested")["diff"]
    assert decide(main, api, inv_id, action_id).status_code == 200
    again = decide(main, api, inv_id, action_id)  # no longer pending
    assert again.status_code == 409 and "no longer pending" in again.json()["detail"]
    assert decide(main, api, uuid.uuid4(), action_id).status_code == 404


def test_api_action_caps_return_429(main, store, api, monkeypatch):
    from app.config import Settings
    state = main.app.state._state
    ip = {"X-Forwarded-For": "203.0.113.9"}
    for _ in range(3):  # 3 approvals today from this client
        inv_id = start(main, api)
        action_id = payload(store, inv_id, "approval_requested")["action_id"]
        assert decide(main, api, inv_id, action_id, headers=ip).status_code == 200
    inv_id = start(main, api)
    action_id = payload(store, inv_id, "approval_requested")["action_id"]
    per_ip = decide(main, api, inv_id, action_id, headers=ip)
    assert per_ip.status_code == 429 and "3" in per_ip.json()["detail"]
    assert store.actions[(inv_id, action_id)]["status"] == "pending"  # still decidable later

    monkeypatch.setitem(state, "settings", Settings(demo_repo=f"{OWNER}/{REPO}", max_actions_per_day="3"))
    daily = decide(main, api, inv_id, action_id, headers={"X-Forwarded-For": "198.51.100.7"})
    assert daily.status_code == 429 and "per day" in daily.json()["detail"] and "all users" in daily.json()["detail"]


def test_api_resume_continues_an_interrupted_investigation_from_its_checkpoint(main, store, api):
    inv_id = None

    async def server_stops_mid_investigation():
        nonlocal inv_id
        async with api.serving():
            await call(main, "POST", "/investigations", {"run_url": DEMO_RUN_URL})
            ((inv_id, task),) = list(main._tasks.items())
            for _ in range(10_000):
                if "tool_result" in store.types(inv_id):
                    break
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    run(server_stops_mid_investigation())
    assert store.status(inv_id) == "interrupted" and store.types(inv_id)[-1] == "interrupted"
    assert "diagnosis_report" not in store.types(inv_id)

    async def resume():
        async with api.serving():
            response = await call(main, "POST", f"/investigations/{inv_id}/resume")
            await finish(main)
            return response
    response = run(resume())
    assert response.status_code == 200
    types = store.types(inv_id)
    assert "resumed" in types and types.count("started") == 1  # the thread continued, not restarted
    assert types.count("run_summary") == 1 and types.count("diagnosis_report") == 1
    assert store.status(inv_id) == "awaiting_approval"
    assert run(call(main, "POST", f"/investigations/{inv_id}/resume")).status_code == 409


def test_startup_recovery(main, store, api):
    inv_id = start(main, api)
    action_id = payload(store, inv_id, "approval_requested")["action_id"]
    decide(main, api, inv_id, action_id)
    waiting = run(store.create_investigation("u", OWNER, REPO, DEMO_RUN_18, "actionable"))
    running = run(store.create_investigation("u", OWNER, REPO, DEMO_RUN_18, "actionable"))
    pausing = run(store.create_investigation("u", OWNER, REPO, DEMO_RUN_18, "actionable"))
    run(store.set_status(waiting["id"], "waiting_ci"))
    run(store.set_status(running["id"], "running"))
    run(store.set_status(pausing["id"], "awaiting_approval"))
    resumed: list = []

    async def fake_resume(investigation_id, provider, checkpointer, answer=None):
        resumed.append(investigation_id)

    async def startup():
        main.resume_investigation, original = fake_resume, main.resume_investigation
        try:
            await main.recover_on_startup(main.app)
            await finish(main)
        finally:
            main.resume_investigation = original
    run(startup())
    assert resumed == [waiting["id"]]  # waiting for CI: polling resumes
    assert store.status(running["id"]) == "interrupted" and store.types(running["id"]) == ["interrupted"]
    assert store.status(pausing["id"]) == "awaiting_approval"  # keeps waiting for the user
    assert store.status(inv_id) == "completed"


# ---------------------------------------------------------------- cache hit: the diagnosis only, fresh actions

def test_cache_hit_replays_the_diagnosis_and_asks_for_a_fresh_approval(main, store, api):
    first = start(main, api)
    first_action = payload(store, first, "approval_requested")["action_id"]
    decide(main, api, first, first_action)
    assert outcome(store, first) ["outcome"] == "verified_fixed"
    llm_calls = len(api.script.calls)

    async def second():
        async with api.serving():
            response = await call(main, "POST", "/investigations", {"run_url": DEMO_RUN_URL})
            await finish(main)
            return response
    response = run(second())
    assert response.json()["cache_hit"] is True and response.json()["status"] == "running"
    inv_id = uuid.UUID(response.json()["id"])
    types = store.types(inv_id)
    assert "verification_result" not in types and "action_executed" not in types  # never replayed
    assert types[types.index("diagnosis_report") + 1:] == ["actions_proposed", "fix_generated",
                                                          "approval_requested"]
    assert store.status(inv_id) == "awaiting_approval" and len(api.script.calls) == llm_calls
    new_action = payload(store, inv_id, "approval_requested")["action_id"]
    assert (inv_id, new_action) in store.actions and store.actions[(inv_id, new_action)]["status"] == "pending"
