"""The action stage of the investigation graph: after the gated diagnosis, the SAME thread proposes the justified
action, pauses for a human, executes it, waits for the real CI result and verifies it, then retries once or
hands over to a human.

    summarize ─► propose_actions ─┬─(regression)─► generate_fix ─┬─(valid, actionable)─► request_approval
                                  │                 ▲  │ (invalid: regenerate once)        │
                                  │                 └──┘                                  ▼
                                  ├─(flaky, actionable)──────────────────────────► request_approval
                                  ├─(environment / insufficient)─► handover               │
                                  └─(nothing to do, or read-only)─► report                ▼
                                                                                    await_approval  (interrupt)
                                                                           (reject) ─► report      │ (approve)
                                                                                                   ▼
                                                                    handover ◄─(patch doesn't apply)─ execute_action
                                                                        ▲                          │
                                                                        └─(timeout, new failure, ── verify (real CI)
                                                                           failed again, 2nd fix fails)  │
                                    generate_fix ◄─(fix still failing, attempt 1)──────────────────────┤
                                    request_approval ◄─(red only from known-flaky tests: re-run the PR)─┤
                                    report ◄─(verified)─────────────────────────────────────────────────┘

No LLM decides anything here except the patch text in generate_fix, and the backend validates that patch.
Success is stated ONLY from verification_result, which comes from the real CI run's per-test outcomes.
"""

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from app.actions import ci, policy
from app.actions.fix import action_id_for, validate_fix
from app.agent import budget as b
from app.agent.llm import LLMCallFailed, call_with_retry
from app.agent.plain import plain_outcome
from app.agent.prompts import FIX_SYSTEM_PROMPT, fix_message
from app.agent.schemas import FixProposal
from app.db import repo
from app.github.client import GitHubError, GitHubNotFound
from app.github.log_extract import redact
from app.mcp_server.tool_cache import cached_run_tool

MAX_FIX_ATTEMPTS = 2
PATCH_CACHE_TTL_SECONDS = 24 * 3600
PER_TEST_OUTCOMES_MAX = 30

Emit = Callable[[dict, str, dict], Awaitable[None]]
Record = Callable[..., Awaitable[dict]]


def action_id_of(kind: str, payload: dict) -> str:
    """The action id from its payload: kind + attempt + diff for a fix, kind + run id + attempt for a re-run."""
    if kind == "fix_pr":
        return action_id_for(kind, f"{payload['attempt']}\n{payload['diff']}")
    return action_id_for(kind, f"{payload['run_id']}:{payload['run_attempt']}")


def _rerun_action(run_id: int, run_attempt: int, run_url: str, tests: list[str], noise: bool) -> dict:
    payload = {"kind": "rerun_failed_jobs", "run_id": run_id, "run_attempt": run_attempt, "run_url": run_url,
               "tests": tests, "noise": noise}
    return {"action_id": action_id_of("rerun_failed_jobs", payload), "kind": "rerun_failed_jobs", "payload": payload}


def _set_action(actions: list[dict], action_id: str, **changes: Any) -> list[dict]:
    return [{**a, **changes} if a["action_id"] == action_id else a for a in actions]


def _pr_title(tests: list[str]) -> str:
    more = f" (+{len(tests) - 1} more)" if len(tests) > 1 else ""
    return redact(f"[CI Investigator] Fix: {tests[0]}{more}")[:250]


def pr_body(investigation_url: str, findings: list[dict], fix: dict, known_flaky: list[str]) -> str:
    lines = ["Draft fix proposed by **CI Investigator** after a failed CI run, and approved by a person. "
             "It is never merged automatically.", ""]
    for f in findings:
        lines.append(f"**Failing test:** `{f['test_id']}` ({f['classification']}, {f.get('confidence')} confidence)")
        for check in f.get("rule_checks") or []:
            if check["rule"].startswith("regression."):
                lines.append(f"- {'✓' if check['passed'] else '✗'} {check['detail']}")
        lines.append("")
    lines += [f"**Rationale:** {fix['rationale']}", "", f"**Risks:** {fix['risk_notes']}", ""]
    if known_flaky:
        lines += [f"**Known flaky (watched in this PR's CI):** {', '.join(f'`{t}`' for t in known_flaky)}", ""]
    lines.append(f"Investigation: {investigation_url}")
    return redact("\n".join(lines))[:6000]


def add_action_stage(graph: Any, deps: Any, emit: Emit, record: Record) -> None:
    """Add the action-stage nodes and edges to ``graph`` (summarize → propose_actions is added by the caller)."""
    limits = deps.limits

    async def read_tool(tool: str, args: dict) -> dict | None:
        text, is_error, _ = await cached_run_tool(tool, args, deps.verifier_github, deps.log_cache, deps.tool_cache)
        return None if is_error else json.loads(text)

    def inv(state: dict) -> uuid.UUID:
        return uuid.UUID(state["investigation_id"])

    # -- propose_actions
    async def propose_actions(state: dict) -> dict:
        facts, findings = state["facts"], state.get("findings") or []
        await repo.set_status(inv(state), "running")
        plan = policy.propose(findings, facts["mode"])
        update: dict = {"plan": plan, "actions": [], "verifications": [], "fix_attempts": [], "decision": None,
                        "handover": None, "noise_rerun_offered": False, "fix": None}
        if not findings:
            return {**update, "next_step": "report"}
        await emit(state, "actions_proposed", {**plan, "mode": facts["mode"]})
        if plan["kind"] == "fix_pr":
            return {**update, "fix_round": {"attempt": 1, "generation": 1, "feedback": [], "previous": None},
                    "next_step": "generate_fix"}
        if plan["kind"] == "rerun_failed_jobs":
            run = facts["run"]
            action = _rerun_action(facts["run_id"], run["run_attempt"], run["html_url"], plan["tests"], noise=False)
            return {**update, "pending_action": action, "next_step": "request_approval"}
        if plan["human_check"]:
            return {**update, "handover_reason": "No automatic action fits these failures.",
                    "next_step": "handover"}
        return {**update, "next_step": "report"}

    # -- generate_fix (the only LLM call of the stage; the backend validates its patch)
    async def fix_inputs(state: dict, fix_round: dict) -> dict:
        facts, plan = state["facts"], state["plan"]
        owner, repo_name, run = facts["owner"], facts["repo"], facts["run"]
        jobs = {s["id"]: s["job_id"] for s in state["subjects"]}
        findings = [f for f in state["findings"] if f["test_id"] in plan["tests"]][:3]
        suspects = list(dict.fromkeys(f["suspected_file"] for f in findings if f.get("suspected_file")))[:2]
        async with deps.verifier_github() as gh:
            head_sha = await gh.get_branch_head(owner, repo_name, run["head_branch"])
            files = {}
            for path in suspects:
                try:
                    files[path] = (await gh.get_file(owner, repo_name, path, head_sha)).text
                except GitHubNotFound:
                    pass
        base = {"owner": owner, "repo": repo_name}
        compare = await read_tool("compare_commits", {**base, "run_id": facts["run_id"]}) or {}
        patches = [p for p in (compare.get("untrusted_content") or {}).get("patches") or [] if p["filename"] in suspects]
        tests = []
        for f in findings:
            excerpt = await read_tool("get_log_excerpt", {**base, "job_id": jobs[f["test_id"]], "test_id": f["test_id"]})
            code = await read_tool("get_file_snippet", {**base, "path": f["test_id"].split("::")[0],
                                                        "ref": run["head_sha"]})
            tests.append({
                "test_id": f["test_id"], "classification": f["classification"], "confidence": f.get("confidence"),
                "suspected_file": f.get("suspected_file"),
                "evidence": [f"{'✓' if c['passed'] else '✗'} {c['detail']}" for c in f.get("rule_checks") or []
                             if c["rule"].startswith("regression.")] + ([f"AI explanation: {f['explanation']}"]
                                                                        if f.get("explanation") else []),
                "excerpt": ((excerpt or {}).get("untrusted_content") or {}).get("log_excerpt"),
                "test_code": ((code or {}).get("untrusted_content") or {}).get("code"),
            })
        return {"branch": run["head_branch"], "head_sha": head_sha, "attempt": fix_round["attempt"], "tests": tests,
                "culprit_patches": patches, "files": files, "previous": fix_round.get("previous"),
                "feedback": fix_round.get("feedback") or []}

    async def generate_fix(state: dict, config: RunnableConfig) -> dict:
        fix_round, plan, facts = state["fix_round"], state["plan"], state["facts"]
        attempt, generation = fix_round["attempt"], fix_round["generation"]
        usage = dict(state["usage"])
        try:
            inputs = await fix_inputs(state, fix_round)
        except GitHubNotFound:
            return {"handover_reason": f"The branch {facts['run']['head_branch']} no longer exists, so no fix can be "
                                       "prepared for it.", "next_step": "handover"}
        message = fix_message(inputs)
        prompt = [SystemMessage(FIX_SYSTEM_PROMPT), HumanMessage(message)]
        cache_key = await _patch_cache_key(state, attempt, message)
        proposal, from_cache, failure = None, False, None
        if cache_key and deps.tool_cache is not None and (cached := await deps.tool_cache.get(cache_key)):
            proposal, from_cache = FixProposal.model_validate_json(cached), True
        else:
            prompt_chars = sum(len(m.content) for m in prompt) + len(json.dumps(FixProposal.model_json_schema()))
            estimate = b.estimate_tokens(prompt_chars, limits.max_output_tokens_fix)
            reason = b.check_call(usage, estimate, await repo.tokens_used_today(), b.fix_stage_limits(limits))
            if reason:
                await emit(state, "budget_limited", {"node": "generate_fix", "reason": reason})
                return {"handover_reason": f"No fix could be generated: {reason}", "next_step": "handover"}
            model = deps.model("fix", limits.max_output_tokens_fix).with_structured_output(
                FixProposal, method="json_schema", strict=True, include_raw=True)
            try:
                result = await call_with_retry(lambda: model.ainvoke(prompt, config), what="fix",
                                               sleep=deps.retry_sleep)
            except LLMCallFailed as exc:
                return {"handover_reason": str(exc), "next_step": "handover"}
            raw = result["raw"]
            usage = await record(state, "fix", usage, raw, prompt_chars, len(str(raw.content)))
            proposal = result.get("parsed")
            if proposal is None:
                failure = (b.output_limit_note("fix", "MAX_OUTPUT_TOKENS_FIX", limits.max_output_tokens_fix, raw,
                                               str(raw.content or ""))
                           or "the AI's answer did not match the fix schema")

        edits = [e.model_dump() for e in proposal.edits] if proposal else []
        originals: dict[str, str | None] = dict(inputs["files"])
        extra = [e["path"] for e in edits if e["path"] not in originals]
        if extra:
            async with deps.verifier_github() as gh:
                for path in dict.fromkeys(extra):
                    try:
                        originals[path] = (await gh.get_file(facts["owner"], facts["repo"], path,
                                                             inputs["head_sha"])).text
                    except (GitHubError, ValueError):
                        originals[path] = None
        validation = validate_fix(edits, originals)
        checks = list(validation.checks)
        if failure:
            checks.insert(0, {"check": "answer.schema", "passed": False, "detail": failure})
        previous = (fix_round.get("previous") or {}).get("diff")
        if previous is not None and validation.diff:
            same = validation.diff == previous
            checks.append({"check": "edits.differs_from_previous_attempt", "passed": not same,
                           "detail": "the same patch already failed in CI" if same else "a different patch"})
        ok = bool(checks) and all(c["passed"] for c in checks)
        fix = {"attempt": attempt, "generation": generation, "ok": ok, "edits": edits, "diff": validation.diff,
               "files": validation.files, "lines_changed": validation.lines_changed, "validation_checks": checks,
               "rationale": redact(proposal.rationale) if proposal else "",
               "risk_notes": redact(proposal.risk_notes) if proposal else "",
               "branch": inputs["branch"], "head_sha": inputs["head_sha"], "from_cache": from_cache}
        await emit(state, "fix_generated", {k: v for k, v in fix.items() if k != "edits"}
                   | {"suggested_only": not plan["executable"]})
        if ok and cache_key and not from_cache and deps.tool_cache is not None:
            await deps.tool_cache.put(cache_key, "fix_patch", proposal.model_dump_json(), PATCH_CACHE_TTL_SECONDS)
        update = {"usage": usage, "fix": fix, "fix_attempts": (state.get("fix_attempts") or []) + [fix]}
        if ok and not plan["executable"]:
            return {**update, "next_step": "report"}  # read-only: a suggested patch, never executed
        if ok:
            payload = {"kind": "fix_pr", "attempt": attempt, "diff": fix["diff"], "edits": edits,
                       "files": fix["files"], "lines_changed": fix["lines_changed"], "base_branch": inputs["branch"],
                       "base_head_sha": inputs["head_sha"], "tests": plan["tests"], "known_flaky": plan["known_flaky"],
                       "title": _pr_title(plan["tests"]), "rationale": fix["rationale"],
                       "risk_notes": fix["risk_notes"], "validation_checks": checks}
            action = {"action_id": action_id_of("fix_pr", payload), "kind": "fix_pr", "payload": payload}
            return {**update, "pending_action": action, "next_step": "request_approval"}
        errors = [f"{c['check']}: {c['detail']}" for c in checks if not c["passed"]]
        if generation == 1:
            return {**update, "fix_round": {**fix_round, "generation": 2, "feedback": errors},
                    "next_step": "generate_fix"}
        return {**update, "handover_reason": f"Fix attempt {attempt} failed the fix rules twice: " + "; ".join(errors),
                "next_step": "handover"}

    async def _patch_cache_key(state: dict, attempt: int, message: str) -> str | None:
        """The generated patch may be reused: key = the diagnosis cache key + attempt + the exact fix inputs."""
        row = await repo.get_investigation(inv(state))
        key = (row or {}).get("cache_key")
        if not key:
            return None
        digest = hashlib.sha256(message.encode()).hexdigest()[:16]
        return f"fix_patch:v1:{key}:attempt{attempt}:{digest}"

    # -- request_approval / await_approval (LangGraph interrupt)
    async def request_approval(state: dict) -> dict:
        action = state["pending_action"]
        await repo.create_action(inv(state), action["action_id"], action["kind"], action["payload"])
        p = action["payload"]
        facts = state["facts"]
        if action["kind"] == "fix_pr":
            links = [{"label": "Failing run", "url": facts["run"]["html_url"]}]
            for f in state["findings"]:
                if f["test_id"] in p["tests"]:
                    links += [{"label": f"Suspected commit {f['suspected_commit_sha'][:7]}", "url": f["suspected_commit_url"]}
                              ] if f.get("suspected_commit_url") else []
                    links += [{"label": f["suspected_file"], "url": f["suspected_file_url"]}] if f.get("suspected_file_url") else []
            summary = (f"Open a draft PR into {p['base_branch']} that changes {', '.join(p['files'])} "
                       f"({p['lines_changed']} lines) to fix {', '.join(p['tests'])}.")
            event = {"diff": p["diff"], "files": p["files"], "lines_changed": p["lines_changed"],
                     "validation_checks": p["validation_checks"], "rationale": p["rationale"],
                     "risks": p["risk_notes"], "attempt": p["attempt"], "known_flaky": p["known_flaky"]}
        else:
            links = [{"label": "Run to re-run", "url": p["run_url"]}]
            what = "the fix PR's CI run" if p["noise"] else "the failed run"
            summary = (f"Re-run the failed jobs of {what} (run {p['run_id']}, attempt {p['run_attempt']} → "
                       f"{p['run_attempt'] + 1}) to check {', '.join(p['tests'])}.")
            event = {"run_id": p["run_id"], "run_attempt": p["run_attempt"], "noise": p["noise"],
                     "risks": "None for the code: the same commit runs again."}
        await emit(state, "approval_requested", {"action_id": action["action_id"], "kind": action["kind"],
                                                 "summary": summary, "tests": p["tests"], "evidence_links": links,
                                                 **event})
        actions = [a for a in state.get("actions") or [] if a["action_id"] != action["action_id"]]
        actions.append({"action_id": action["action_id"], "kind": action["kind"], "status": "pending",
                        "attempt": p.get("attempt"), "tests": p["tests"], "noise": p.get("noise", False)})
        await repo.set_status(inv(state), "awaiting_approval")
        return {"actions": actions}

    async def await_approval(state: dict) -> dict:
        action = state["pending_action"]
        # Nothing may run before interrupt(): on resume LangGraph runs this node again from the start.
        answer = interrupt({"action_id": action["action_id"], "kind": action["kind"]})
        answer = answer if isinstance(answer, dict) else {}
        decision = answer.get("decision") if answer.get("action_id") == action["action_id"] else "reject"
        decision = "approve" if decision == "approve" else "reject"
        reason = None if decision == "approve" else (answer.get("reason") or None)
        await emit(state, "approval_decided", {"action_id": action["action_id"], "kind": action["kind"],
                                               "decision": decision, "reason": redact(reason) if reason else None})
        await repo.set_status(inv(state), "running")
        actions = _set_action(state.get("actions") or [], action["action_id"],
                              status="approved" if decision == "approve" else "rejected", reason=reason)
        return {"decision": {"action_id": action["action_id"], "decision": decision, "reason": reason},
                "actions": actions}

    def after_approval(state: dict) -> str:
        return "execute_action" if state["decision"]["decision"] == "approve" else "report"

    # -- execute_action (plain code, demo repo only)
    async def execute_action(state: dict) -> dict:
        action, facts = state["pending_action"], state["facts"]
        p, inv_id = action["payload"], inv(state)
        if facts["mode"] != "actionable":  # never reached: read-only plans have no executable action
            raise PermissionError("Actions are disabled for this repository.")
        try:
            async with deps.write_github() as gh:
                if action["kind"] == "fix_pr":
                    url = f"{deps.app_url}/investigations/{state['investigation_id']}"
                    findings = [f for f in state["findings"] if f["test_id"] in p["tests"]]
                    result = await ci.execute_fix_pr(
                        gh, owner=facts["owner"], repo=facts["repo"], base_branch=p["base_branch"],
                        branch=ci.fix_branch_name(state["investigation_id"], p["attempt"]), edits=p["edits"],
                        approved_diff=p["diff"], title=p["title"],
                        body=pr_body(url, findings, state["fix"], p["known_flaky"]),
                        message=f"Fix {p['tests'][0]} (CI Investigator, attempt {p['attempt']})")
                else:
                    result = await ci.execute_rerun(gh, owner=facts["owner"], repo=facts["repo"], run_id=p["run_id"],
                                                    saved_attempt=p["run_attempt"])
        except (ci.PatchDoesNotApply, GitHubError, PermissionError) as exc:
            reason = str(exc) if isinstance(exc, ci.PatchDoesNotApply) else f"GitHub refused the action: {exc}"
            await repo.update_action(inv_id, action["action_id"], "failed", {"error": redact(reason)})
            actions = _set_action(state["actions"], action["action_id"], status="failed", error=redact(reason))
            return {"actions": actions, "handover_reason": f"Nothing was pushed: {redact(reason)}.",
                    "next_step": "handover"}
        await repo.update_action(inv_id, action["action_id"], "executed", result)
        actions = _set_action(state["actions"], action["action_id"], status="executed",
                              pr_url=result.get("pr_url"), branch=result.get("branch"), run_url=result.get("run_url"))
        event = {"action_id": action["action_id"], "kind": action["kind"]}
        if action["kind"] == "fix_pr":
            event |= {"attempt": p["attempt"], "pr_url": result["pr_url"], "pr_number": result["pr_number"],
                      "branch": result["branch"], "commit_sha": result["head_sha"], "reused": result["reused"]}
        else:
            event |= {"run_id": p["run_id"], "run_url": result["run_url"], "rerun_attempt": result["expected_attempt"],
                      "triggered": result["triggered"]}
        await emit(state, "action_executed", event)
        await repo.set_status(inv_id, "waiting_ci")
        return {"actions": actions, "executed": {**result, "action_id": action["action_id"], "kind": action["kind"]},
                "next_step": "verify"}

    # -- verify (plain code: the real CI run decides)
    async def verify(state: dict) -> dict:
        action, facts, plan, executed = state["pending_action"], state["facts"], state["plan"], state["executed"]
        p = action["payload"]
        owner, repo_name = facts["owner"], facts["repo"]
        if action["kind"] == "fix_pr":
            lookup = ci.pr_run_lookup(deps.verifier_github, owner, repo_name, executed["head_sha"],
                                      facts["run"].get("workflow_id"))
        else:
            lookup = ci.rerun_lookup(deps.verifier_github, owner, repo_name, p["run_id"], executed["expected_attempt"])

        async def on_change(run: Any) -> None:
            await emit(state, "ci_status", {
                "action_id": action["action_id"], "kind": action["kind"],
                "status": run.status if run else "pending", "conclusion": run.conclusion if run else None,
                "run_id": run.id if run else None, "run_attempt": run.run_attempt if run else None,
                "run_url": run.html_url if run else None, "pr_url": executed.get("pr_url"),
                "detail": None if run else ("waiting for GitHub to start the PR's checks" if action["kind"] == "fix_pr"
                                            else "waiting for GitHub to start the re-run")})

        run = await ci.wait_for_run(lookup, on_change, deps.poll_sleep, deps.ci_poll_seconds, deps.ci_timeout_seconds)
        targets = p["tests"]
        if run is None:
            outcome, detail, read = policy.TIMEOUT, (f"no CI result within {int(deps.ci_timeout_seconds // 60)} "
                                                     "minutes"), {"per_test": {}, "sections": {}}
        else:
            async with deps.verifier_github() as gh:
                read = await ci.read_outcomes(gh, owner, repo_name, run)
            if action["kind"] == "fix_pr":
                outcome, detail = policy.fix_outcome(targets, plan["known_flaky"], read["per_test"], run.conclusion,
                                                     read["failed_jobs_without_tests"])
            else:
                outcome, detail = policy.rerun_outcome(targets, read["per_test"])
        per_test = read["per_test"]
        ordered = targets + sorted(t for t, o in per_test.items() if o == "failed" and t not in targets)
        result = {"action_id": action["action_id"], "kind": action["kind"], "attempt": p.get("attempt"),
                  "noise": p.get("noise", False), "outcome": outcome, "detail": detail,
                  "run_id": run.id if run else None, "run_attempt": run.run_attempt if run else None,
                  "run_url": run.html_url if run else None, "conclusion": run.conclusion if run else None,
                  "pr_url": executed.get("pr_url"), "pr_number": executed.get("pr_number"),
                  "per_test_outcomes": [{"test_id": t, "outcome": per_test.get(t, "not run")}
                                        for t in ordered[:PER_TEST_OUTCOMES_MAX]]}
        fix_verification = next((v for v in reversed(state.get("verifications") or []) if v["kind"] == "fix_pr"),
                                None) if p.get("noise") else None
        await emit(state, "verification_result", {**result, "plain_outcome": plain_outcome(result, fix_verification)})
        await repo.update_action(inv(state), action["action_id"], "executed", {**executed, "verification": result})
        await repo.set_status(inv(state), "running")
        verifications = (state.get("verifications") or []) + [result]
        actions = _set_action(state["actions"], action["action_id"], outcome=outcome, ci_run_url=result["run_url"])
        update: dict = {"verifications": verifications, "actions": actions}

        if action["kind"] == "fix_pr" and outcome == policy.STILL_FAILING:
            if p["attempt"] < MAX_FIX_ATTEMPTS:
                failure = "\n".join(line for t in targets for line in read["sections"].get(t, []))
                previous = {"diff": p["diff"], "failure": failure, "pr_url": executed.get("pr_url")}
                return {**update, "fix_round": {"attempt": p["attempt"] + 1, "generation": 1, "feedback": [],
                                                "previous": previous}, "next_step": "generate_fix"}
            return {**update, "handover_reason": f"Both fix attempts still fail: {detail}.", "next_step": "handover"}
        if outcome == policy.VERIFIED_FIXED_FLAKY_NOISE and not state.get("noise_rerun_offered") and run is not None:
            flaky = [t for t, o in per_test.items() if o == "failed" and t not in targets]
            rerun = _rerun_action(run.id, run.run_attempt, run.html_url, flaky, noise=True)
            return {**update, "pending_action": rerun, "noise_rerun_offered": True, "next_step": "request_approval"}
        if outcome in policy.SUCCESS_OUTCOMES or p.get("noise"):
            return {**update, "next_step": "report"}  # whatever the PR's re-run shows, the fix itself was verified
        return {**update, "handover_reason": f"CI result: {detail}.", "next_step": "handover"}

    # -- handover
    async def handover(state: dict) -> dict:
        facts, plan = state["facts"], state.get("plan") or {}
        tried, links = [], [{"label": "Failing run", "url": facts["run"]["html_url"]}]
        for fix in state.get("fix_attempts") or []:
            status = "passed the fix rules" if fix["ok"] else "rejected by the fix rules: " + "; ".join(
                c["detail"] for c in fix["validation_checks"] if not c["passed"])
            tried.append(f"Fix attempt {fix['attempt']} (generation {fix['generation']}): {status}")
        for a in state.get("actions") or []:
            what = "draft PR" if a["kind"] == "fix_pr" else "re-run of the failed jobs"
            tried.append(f"{what}: {a['status']}" + (f", CI: {a['outcome']}" if a.get("outcome") else "")
                         + (f" ({a['error']})" if a.get("error") else ""))
            links += [{"label": f"Draft PR (attempt {a.get('attempt')})", "url": a["pr_url"]}] if a.get("pr_url") else []
            links += [{"label": "CI run", "url": a["ci_run_url"]}] if a.get("ci_run_url") else []
        evidence = [f"{f['test_id']}: {f['classification'].replace('_', ' ')}"
                    + (f" ({f['confidence']} confidence)" if f.get("confidence") else "")
                    + (f"; {f['adjusted_reason']}" if f.get("adjusted_reason") else "")
                    for f in state.get("findings") or []]
        look_at = list(plan.get("human_check") or [])
        if plan.get("kind") == "fix_pr":
            files = sorted({f["suspected_file"] for f in state["findings"]
                            if f["test_id"] in plan["tests"] and f.get("suspected_file")})
            look_at.append(f"{', '.join(plan['tests'])}: the failing assertion and {', '.join(files) or 'the code it calls'}")
        if any(a.get("pr_url") for a in state.get("actions") or []):
            look_at.append("Close the draft PR(s) above if they are not useful: nothing is ever merged automatically.")
        payload = {"reason": state.get("handover_reason") or "A person needs to look at this.", "tried": tried,
                   "evidence": evidence, "links": links, "look_at": look_at}
        await emit(state, "handover", payload)
        return {"handover": payload}

    graph.add_node("propose_actions", propose_actions)
    graph.add_node("generate_fix", generate_fix)
    graph.add_node("request_approval", request_approval)
    graph.add_node("await_approval", await_approval)
    graph.add_node("execute_action", execute_action)
    graph.add_node("verify", verify)
    graph.add_node("handover", handover)

    def step(state: dict) -> str:
        return state["next_step"]

    graph.add_conditional_edges("propose_actions", step, ["generate_fix", "request_approval", "handover", "report"])
    graph.add_conditional_edges("generate_fix", step, ["generate_fix", "request_approval", "handover", "report"])
    graph.add_edge("request_approval", "await_approval")
    graph.add_conditional_edges("await_approval", after_approval, ["execute_action", "report"])
    graph.add_conditional_edges("execute_action", step, ["verify", "handover"])
    graph.add_conditional_edges("verify", step, ["generate_fix", "request_approval", "handover", "report"])
    graph.add_edge("handover", "report")


def verified_outcome(state: dict) -> dict | None:
    """The outcome section of the final report, built ONLY from verification results and recorded decisions."""
    plan = state.get("plan")
    if not plan:
        return None
    verifications = state.get("verifications") or []
    decision = state.get("decision") or {}
    handover = state.get("handover")
    fix = state.get("fix")
    if verifications:
        last = verifications[-1]
        if last["noise"]:  # the re-run of the fix PR's CI, offered because only known-flaky tests failed there
            fixed = next(v for v in reversed(verifications) if v["kind"] == "fix_pr")
            targets = [t["test_id"] for t in fixed.get("per_test_outcomes") or []][:1]
            flaky = ((last.get("per_test_outcomes") or [{}])[0]).get("test_id")  # the re-run's target comes first
            pr = f"PR #{fixed['pr_number']}" if fixed.get("pr_number") else "the fix PR"
            if last["outcome"] == policy.VERIFIED_PASSED_ON_RERUN:  # the final state goes last
                outcome = policy.VERIFIED_FIXED
                detail = (f"{', '.join(targets) or 'the target test'} passed in {pr}'s CI, and the known flaky "
                          f"{flaky or 'test'} passed when re-run, so {pr}'s checks are green")
            else:
                outcome = policy.VERIFIED_FIXED_FLAKY_NOISE
                detail = (f"{', '.join(targets) or 'the target test'} passed in {pr}'s CI; the known flaky "
                          f"{flaky or 'test'} failed again when re-run, so {pr}'s checks stay red because of it")
        else:
            outcome, detail = last["outcome"], last["detail"]
    elif handover:
        outcome, detail = "handed_over", handover["reason"]
    elif decision.get("decision") == "reject":
        outcome, detail = "rejected_by_user", "rejected by user" + (f": {decision['reason']}" if decision.get("reason")
                                                                     else "")
    elif plan.get("kind") == "fix_pr" and not plan.get("executable") and fix and fix.get("ok"):
        outcome, detail = "suggested_patch", "actions are disabled for this repository; the patch is only suggested"
    else:
        outcome, detail = "no_action", plan.get("why") or "no action"
    if verifications and decision.get("decision") == "reject":
        detail += " (the re-run offered afterwards was rejected by user)"
    return {"outcome": outcome, "detail": detail, "verifications": verifications, "handover": handover,
            "fix_attempts": len({f["attempt"] for f in state.get("fix_attempts") or []})}
