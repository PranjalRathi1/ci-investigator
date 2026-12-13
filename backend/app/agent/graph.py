"""The investigation graph (LangGraph). thread_id = investigation id. One thread from the run URL to the
verified outcome:

    START ─(new)──► ingest ─(no failed jobs)─────────────────────────┐
      │               │                                             │
      │               ▼                                             │
      │             agent ⇄ tools   (MCP tools; budget + call limits)
      │               │                                             │
      │               ▼                                             │
      │            diagnose   (1 structured-output call; skipped when over budget)
      │               │                                             │
      │               ▼                                             │
      │          evidence_gate  (pure Python rules decide; zero LLM)│
      │               │                                             ▼
      │               ▼
      │           summarize   (summary: 1 streamed call or a template; "diagnosis_report"; L1 cache)
      │               │
      └─(cache hit)─► propose_actions → [generate_fix] → request_approval → await_approval (interrupt)
                        → execute_action → verify → retry / handover   (app/agent/action_stage.py)
                                    │
                                    ▼
                                  report   (the final report with the verified outcome) → END

Every node appends events for the UI. The model never sees more than 3000 characters of a tool
result; the full payload stays in the state for the UI and the gate. Repeated identical tool calls
are not run again. Hidden reasoning is never streamed: only tool calls, results and the final text.
"""

import asyncio
import json
import operator
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from app.agent import plain
from app.agent.action_stage import add_action_stage, verified_outcome

from app.agent import budget as b
from app.agent.llm import LOWEST, LiveLLMDisabled, ModelFactory, call_with_retry
from app.agent.prompts import (
    DIAGNOSE_INSTRUCTION,
    SUMMARY_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    TOOL_RESULT_MAX_CHARS,
    context_message,
    summary_message,
    truncate,
    without_model_marks,
)
from app.agent.schemas import Diagnosis, Finding, Report, TestDiagnosis, Usage
from app.agent.version import AGENT_VERSION
from app.db import repo
from app.mcp_server.log_cache import LogCache
from app.mcp_server.registry import GitHubFactory
from app.mcp_server.server import CACHE_FLAG
from app.mcp_server.tool_cache import ToolCache, cached_run_tool, call_key
from app.pipeline.ingest import ingest_run
from app.rules.evidence import EvidenceSource, Gathering, decide

MAX_SUBJECTS = 8  # failing tests analysed per investigation (each one costs history lookups)
UI_PAYLOAD_MAX_CHARS = 2000  # the raw payload behind "Payload" in a timeline row (the summary line is never cut)
SUMMARY_MAX_WORDS = 120
SUMMARY_PROMPT_CHARS_ESTIMATE = 3000 + plain.PROJECT_CONTEXT_MAX_CHARS
DUPLICATE_CALL_TEXT = "(already retrieved above)"


@dataclass
class AgentDeps:
    model_factory: ModelFactory
    model_name: str
    tools: list[BaseTool]  # the MCP tools, from langchain-mcp-adapters
    github_factory: GitHubFactory  # ingest
    verifier_github: GitHubFactory  # read-only client for the gate's own tool calls
    log_cache: LogCache
    tool_cache: ToolCache | None
    limits: b.BudgetLimits
    prices: b.Prices | None = None
    report_delta_seconds: float = 0.5
    retry_sleep: Any = asyncio.sleep
    # the action stage
    write_github: GitHubFactory | None = None  # executes approved actions (the client's write guard: demo repo only)
    app_url: str = "http://localhost:3000"  # the frontend, for the link back from a fix PR
    ci_poll_seconds: float = 15.0
    ci_timeout_seconds: float = 600.0
    poll_sleep: Any = asyncio.sleep
    _models: dict = field(default_factory=dict)

    def model(self, role: str, max_tokens: int, reasoning_effort: str | None = None):
        """The role's model (its own output cap and reasoning effort); ``reasoning_effort`` overrides the role's
        setting, e.g. "lowest" for the summary's one retry."""
        key = (role, reasoning_effort)
        if key not in self._models:
            self._models[key] = (self.model_factory(role, max_tokens, reasoning_effort) if reasoning_effort
                                 else self.model_factory(role, max_tokens))
        return self._models[key]


class _Borrowed:
    """A client lent for one tool call: entering gives the client, leaving does not close it (its owner does)."""

    def __init__(self, client: Any):
        self.client = client

    async def __aenter__(self) -> Any:
        return self.client

    async def __aexit__(self, *exc: Any) -> None:
        return None


class State(TypedDict, total=False):
    investigation_id: str
    facts: dict
    subjects: list[dict]
    subjects_skipped: int
    messages: Annotated[list[AnyMessage], add_messages]
    tool_results: Annotated[list[dict], operator.add]
    usage: dict
    budget_limited: bool
    budget_reason: str | None
    agent_stop: str | None
    tool_limit_reached: bool
    diagnosis: dict | None
    notes: Annotated[list[str], operator.add]
    findings: list[dict]
    summary: str
    summary_source: str
    from_cache: bool  # started from a cached diagnosis: only the action stage runs
    cached_from: str | None
    # the action stage (app/agent/action_stage.py)
    plan: dict | None
    next_step: str
    fix_round: dict
    fix: dict | None
    fix_attempts: list[dict]
    pending_action: dict | None
    decision: dict | None
    actions: list[dict]
    executed: dict | None
    verifications: list[dict]
    noise_rerun_offered: bool
    handover_reason: str | None
    handover: dict | None


# ---------------------------------------------------------------- helpers

def build_subjects(facts: dict) -> list[dict]:
    """One subject per failing test (first job that reports it), plus one per failed job without tests."""
    subjects, seen = [], set()
    for job in facts["jobs"]:
        base = {"job_id": job["job_id"], "job_name": job["job_name"], "step_name": job["step_name"]}
        for test_id in job["failing_tests"]:
            if test_id not in seen:
                seen.add(test_id)
                subjects.append({"id": test_id, "kind": "test", **base})
        if not job["failing_tests"]:
            subjects.append({"id": f"job {job['job_name']}: {job['step_name'] or 'no failed step'}",
                             "kind": "job", **base})
    return subjects


def _chars(messages: list[AnyMessage]) -> int:
    total = 0
    for m in messages:
        total += len(m.content) if isinstance(m.content, str) else len(json.dumps(m.content))
        for call in getattr(m, "tool_calls", None) or []:
            total += len(json.dumps(call.get("args", {}))) + len(call.get("name", ""))
    return total


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return str(content)


def _parse_tool_text(text: str) -> tuple[dict, str | None]:
    """(payload, cache flag). Non-JSON text (a transport error) becomes an error payload."""
    try:
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError
    except ValueError:
        return {"error": {"code": "tool_error", "message": truncate(text, 500)}}, None
    flag = payload.pop(CACHE_FLAG, None)
    return payload, flag


def summarize_result(tool: str, payload: dict) -> str:
    """The human summary of a tool result for the timeline: shown in full, never cut, and without the
    "...[truncated: N more characters]" marks that only the model's input carries."""
    if "error" in payload:
        err = payload["error"]
        return without_model_marks(f"{err.get('code', 'error')}: {err.get('message', '')}")
    data = payload.get("data") or {}
    if tool == "get_failed_run_summary":
        tests = data.get("failing_tests") or []
        text = f"{data.get('failed_job_count', 0)} failed job(s); failing tests: {', '.join(tests[:4]) or 'none'}"
        if len(tests) > 4:
            text += f" (+{len(tests) - 4} more)"
    elif tool == "get_log_excerpt":
        text = f"{data.get('lines_returned', 0)} lines of job {data.get('job_name')!r}"
        if data.get("test_id"):
            text += ", test section found" if data.get("test_section_found") else ", test section not found"
    elif tool == "compare_commits":
        green = data.get("last_green_run")
        window = data.get("window") or {}
        text = (f"last green run {green['run_id']} ({green['head_sha'][:7]}); {window.get('total_commits', 0)} "
                f"commit(s), {window.get('files_changed', 0)} file(s) changed; "
                f"{data.get('red_runs_skipped', 0)} red run(s) skipped") if green else \
            (data.get("message") or "no green run before this one")
    elif tool == "get_file_snippet":
        sym = data.get("symbol")
        where = f"{sym['name']} (lines {sym['start_line']}–{sym['end_line']})" if sym else \
            f"lines {data.get('start_line')}–{data.get('end_line')}"
        text = f"{data.get('path')} {where} at {str(data.get('ref', ''))[:12]}"
    elif tool == "get_test_history":
        window = data.get("window") or {}
        rate = (data.get("per_commit") or {}).get("failure_rate")
        text = (f"{window.get('runs', 0)} runs / {window.get('attempts', 0)} attempts: "
                f"{data.get('outcome_counts')}; per-commit failure rate "
                f"{'n/a' if rate is None else f'{rate:.0%}'}; same commit pass+fail: "
                f"{len(data.get('same_sha_pass_and_fail') or [])}")
    else:
        text = "ok"
    return without_model_marks(text)


def progress_facts(tool: str, payload: dict) -> dict:
    """A few numbers from a tool result for the plain progress line in the UI ("it failed 2 of the last 18
    times"), so the UI never has to parse the (possibly cut) payload text."""
    data = payload.get("data") or {}
    if tool == "get_test_history":
        per_commit = data.get("per_commit") or {}
        return {"test_id": data.get("test_id"), "commits_failed": per_commit.get("commits_failed"),
                "commits_counted": per_commit.get("commits_counted")}
    if tool == "compare_commits":
        fallback = data.get("default_branch_comparison") or {}
        window = data.get("window") or fallback
        return {"green_run": bool(data.get("last_green_run")), "commits": window.get("total_commits"),
                "compared_with": fallback.get("label"), "base_branch": fallback.get("base_branch")}
    if tool == "get_log_excerpt":
        return {"test_id": data.get("test_id")}
    if tool == "get_file_snippet":
        return {"path": data.get("path")}
    return {}


def ui_result(tool: str, payload: dict) -> dict:
    """The tool_result event's UI fields: the full summary, the progress facts and the raw payload. A long
    payload is cut at UI_PAYLOAD_MAX_CHARS with ``payload_shortened`` set, never with the model's mark."""
    text = without_model_marks(json.dumps(payload, ensure_ascii=False, indent=1))
    shortened = len(text) > UI_PAYLOAD_MAX_CHARS
    return {"summary": summarize_result(tool, payload), "facts": progress_facts(tool, payload),
            "payload": text[:UI_PAYLOAD_MAX_CHARS] if shortened else text, "payload_shortened": shortened}


def _cap_words(text: str, limit: int) -> str:
    words = text.split()
    return text.strip() if len(words) <= limit else " ".join(words[:limit]) + " …"


def report_facts(findings: list[dict], budget_limited: bool) -> dict:
    """The report's facts the summary call gets (with the project-context block after them)."""
    keys = ("test_id", "classification", "confidence", "recommended_action", "suspected_file", "adjusted_reason")
    rows = []
    for n, f in enumerate(findings, 1):
        row = {"n": n, **{k: f.get(k) for k in keys}}
        setup = f.get("setup_fix") or {}
        if setup.get("recommendation") and setup["recommendation"] != row["recommended_action"]:
            row["setup_problem"] = setup["recommendation"]
        rows.append(row)
    return {"findings": rows, "budget_limited": budget_limited}


def template_summary(findings: list[dict]) -> str:
    if not findings:
        return "The latest attempt of this run has no failed jobs, so there is nothing to diagnose."
    parts = []
    for f in findings:
        conf = f" ({f['confidence']} confidence)" if f.get("confidence") else ""
        parts.append(f"{f['test_id']}: {f['classification'].replace('_', ' ')}{conf}, "
                     f"action: {f['recommended_action']}")
    return _cap_words(f"{len(findings)} subject(s) analysed. " + "; ".join(parts) + ".", SUMMARY_MAX_WORDS)


# ---------------------------------------------------------------- the graph

def build_graph(deps: AgentDeps, checkpointer: Any = None):
    limits = deps.limits
    tools_by_name = {t.name: t for t in deps.tools}
    tool_schema_chars = sum(len(json.dumps(t.args_schema if isinstance(t.args_schema, dict)
                                           else t.get_input_schema().model_json_schema())) + len(t.description or "")
                            for t in deps.tools)

    async def emit(state: State, type_: str, payload: dict) -> None:
        await repo.append_event(uuid.UUID(state["investigation_id"]), type_, payload)

    async def record(state: State, node: str, usage: dict, message: Any, prompt_chars: int,
                     output_chars: int) -> dict:
        inp, cached, out, reasoning = b.usage_from(message, prompt_chars, output_chars)
        await repo.record_llm_usage(uuid.UUID(state["investigation_id"]), node, deps.model_name, inp, cached, out,
                                    reasoning)
        return b.add_usage(usage, inp, cached, out, reasoning)

    # -- 1. ingest
    async def ingest(state: State) -> dict:
        facts = await ingest_run(uuid.UUID(state["investigation_id"]), deps.github_factory, deps.log_cache)
        subjects = build_subjects(facts)
        return {"facts": facts, "subjects": subjects[:MAX_SUBJECTS],
                "subjects_skipped": max(0, len(subjects) - MAX_SUBJECTS),
                "usage": b.empty_usage(), "budget_limited": False, "budget_reason": None,
                "agent_stop": None, "tool_limit_reached": False, "diagnosis": None, "findings": [],
                "notes": ([f"Only the first {MAX_SUBJECTS} of {len(subjects)} failing tests were analysed."]
                          if len(subjects) > MAX_SUBJECTS else [])}

    def after_ingest(state: State) -> str:
        return "agent" if state["subjects"] else "summarize"

    # -- 2. agent ⇄ tools
    async def agent(state: State, config: RunnableConfig) -> dict:
        new: list[AnyMessage] = []
        if not state.get("messages"):
            new = [SystemMessage(SYSTEM_PROMPT), HumanMessage(context_message(state["facts"], state["subjects"]))]
        convo = list(state.get("messages") or []) + new
        prompt_chars = _chars(convo) + tool_schema_chars
        estimate = b.estimate_tokens(prompt_chars, limits.max_output_tokens_agent_step)
        reserve = (b.estimate_tokens(prompt_chars + len(DIAGNOSE_INSTRUCTION), limits.max_output_tokens_diagnose)
                   + b.estimate_tokens(SUMMARY_PROMPT_CHARS_ESTIMATE, limits.max_output_tokens_summary)
                   + limits.fix_stage_reserve_tokens)
        reason = b.check_call(state["usage"], estimate, await repo.tokens_used_today(), limits,
                              reserve_tokens=reserve, reserve_calls=2)
        if reason:
            stop = f"Stopped gathering evidence to keep room for the diagnosis: {reason}"
            await emit(state, "agent_done", {"reason": stop, **_counts(state["usage"])})
            return {"messages": new, "agent_stop": stop, "notes": [stop]}

        model = deps.model("agent", limits.max_output_tokens_agent_step).bind_tools(deps.tools)
        ai: AIMessage = await call_with_retry(lambda: model.ainvoke(convo, config), what="agent step",
                                              sleep=deps.retry_sleep)
        usage = await record(state, "agent", state["usage"], ai, prompt_chars, len(_text_of(ai.content)))
        note = b.output_limit_note("evidence step", "MAX_OUTPUT_TOKENS_AGENT_STEP", limits.max_output_tokens_agent_step,
                                   ai, _text_of(ai.content))
        if not ai.tool_calls:
            await emit(state, "agent_done", {"reason": note or "Enough evidence gathered.", **_counts(usage)})
        return {"messages": new + [ai], "usage": usage, **({"notes": [note]} if note else {})}

    def after_agent(state: State) -> str:
        if state.get("agent_stop"):
            return "diagnose"
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else "diagnose"

    async def tools(state: State, config: RunnableConfig) -> dict:
        ai: AIMessage = state["messages"][-1]
        usage = dict(state["usage"])
        seen = {call_key(r["tool"], r["args"]) for r in state.get("tool_results") or []}
        messages, results, limit_hit = [], [], False
        for call in ai.tool_calls:
            name, args, call_id = call["name"], call.get("args") or {}, call["id"]
            await emit(state, "agent_step", {"tool": name, "args": args})
            key = call_key(name, args)
            if key in seen:
                messages.append(ToolMessage(DUPLICATE_CALL_TEXT, tool_call_id=call_id, name=name))
                await emit(state, "tool_result", {"tool": name, "ok": True, "cache_hit": True, "duplicate": True,
                                                  "summary": "Same call as before: not run again.", "payload": ""})
                continue
            if usage["tool_calls"] >= limits.max_tool_calls_per_investigation:
                limit_hit = True
                text = (f"Not run: the limit of {limits.max_tool_calls_per_investigation} tool calls per "
                        "investigation is reached. Answer with the evidence above.")
                messages.append(ToolMessage(text, tool_call_id=call_id, name=name, status="error"))
                await emit(state, "tool_result", {"tool": name, "ok": False, "cache_hit": False,
                                                  "summary": text, "payload": ""})
                continue
            tool = tools_by_name.get(name)
            if tool is None:
                payload, flag = {"error": {"code": "unknown_tool", "message": f"No tool named {name!r}."}}, None
            else:
                try:
                    reply = await tool.ainvoke({"type": "tool_call", "name": name, "args": args, "id": call_id},
                                               config)
                    payload, flag = _parse_tool_text(_text_of(reply.content))
                    if getattr(reply, "status", "success") == "error" and "error" not in payload:
                        payload = {"error": {"code": "tool_error", "message": truncate(_text_of(reply.content), 500)}}
                except Exception as exc:  # transport failure: report it to the model, never crash the graph
                    payload, flag = {"error": {"code": "tool_unavailable",
                                               "message": f"The tool could not be reached ({type(exc).__name__})."}}, None
            ok = "error" not in payload
            usage["tool_calls"] += 1
            seen.add(key)
            messages.append(ToolMessage(truncate(json.dumps(payload, ensure_ascii=False), TOOL_RESULT_MAX_CHARS),
                                        tool_call_id=call_id, name=name, status="success" if ok else "error"))
            results.append({"tool": name, "args": args, "payload": payload, "ok": ok,
                            "cache_hit": flag == "hit", "source": "agent"})
            await emit(state, "tool_result", {"tool": name, "ok": ok, "cache_hit": flag == "hit",
                                              **ui_result(name, payload)})
        update: dict = {"messages": messages, "tool_results": results, "usage": usage}
        if limit_hit:
            stop = f"Tool-call limit reached ({limits.max_tool_calls_per_investigation})."
            update.update(tool_limit_reached=True, agent_stop=stop, notes=[stop])
            await emit(state, "agent_done", {"reason": stop, **_counts(usage)})
        return update

    def after_tools(state: State) -> str:
        return "diagnose" if state.get("tool_limit_reached") else "agent"

    # -- 3. diagnose
    async def diagnose(state: State, config: RunnableConfig) -> dict:
        convo = list(state["messages"]) + [HumanMessage(DIAGNOSE_INSTRUCTION)]
        prompt_chars = _chars(convo) + len(json.dumps(Diagnosis.model_json_schema()))
        estimate = b.estimate_tokens(prompt_chars, limits.max_output_tokens_diagnose)
        reason = b.check_call(state["usage"], estimate, await repo.tokens_used_today(), limits,
                              reserve_tokens=limits.fix_stage_reserve_tokens)
        if reason:
            await emit(state, "budget_limited", {"node": "diagnose", "reason": reason})
            return {"budget_limited": True, "budget_reason": reason, "diagnosis": None}

        model = deps.model("diagnose", limits.max_output_tokens_diagnose).with_structured_output(
            Diagnosis, method="json_schema", strict=True, include_raw=True)
        result = await call_with_retry(lambda: model.ainvoke(convo, config), what="diagnosis",
                                       sleep=deps.retry_sleep)
        raw = result["raw"]
        usage = await record(state, "diagnose", state["usage"], raw, prompt_chars, len(_text_of(raw.content)))
        limit_note = b.output_limit_note("diagnosis", "MAX_OUTPUT_TOKENS_DIAGNOSE", limits.max_output_tokens_diagnose,
                                         raw, _text_of(raw.content))
        parsed: Diagnosis | None = result.get("parsed")
        if parsed is None:
            note = "The AI's diagnosis could not be parsed; every test is judged by the rules alone."
            if limit_note:
                note = f"{limit_note} {note}"
            await emit(state, "diagnosis_proposed", {"tests": [], "error": note})
            return {"usage": usage, "diagnosis": None, "notes": [note]}
        ids = {s["id"] for s in state["subjects"]}
        tests = list({t.test_id: t for t in parsed.tests if t.test_id in ids}.values())
        await emit(state, "diagnosis_proposed", {"tests": [t.model_dump() for t in tests]})
        return {"usage": usage, "diagnosis": {"tests": [t.model_dump() for t in tests]}}

    # -- 4. evidence gate (no LLM)
    async def evidence_gate(state: State) -> dict:
        """Every subject's facts are gathered at once, through one GitHub client, and each verifier fetch is
        reported the moment it returns. The findings are decided in subject order, and each subject's
        fetched_by_verifier is what a sequential run would have fetched, so neither depends on timing."""
        facts = state["facts"]
        usage = dict(state["usage"])
        verifier_results: list[dict] = []
        async with deps.verifier_github() as gh:
            borrowed = _Borrowed(gh)  # one client (one connection pool) for every fetch of the gate

            async def fetch(tool: str, args: dict) -> dict | None:
                text, is_error, hit = await cached_run_tool(tool, args, lambda: borrowed, deps.log_cache,
                                                            deps.tool_cache)
                payload, _ = _parse_tool_text(text)
                verifier_results.append({"tool": tool, "args": args, "payload": payload, "ok": not is_error,
                                         "cache_hit": hit, "source": "verifier"})
                usage["verifier_tool_calls"] += 1
                await emit(state, "tool_result", {"tool": tool, "ok": not is_error, "cache_hit": hit,
                                                  "by": "verifier", **ui_result(tool, payload)})
                return None if is_error else payload

            source = EvidenceSource(facts["owner"], facts["repo"], list(state.get("tool_results") or []), fetch)
            proposals = {t["test_id"]: TestDiagnosis.model_validate(t)
                         for t in (state.get("diagnosis") or {}).get("tests", [])}
            jobs = {j["job_id"]: j for j in facts["jobs"]}
            items = [(s, jobs.get(s["job_id"]), proposals.get(s["id"])) for s in state["subjects"]]
            gathering = Gathering(items, facts["run"], source, facts["run_id"])
            findings = []
            try:
                for index, (subject, _job, proposal) in enumerate(items):
                    gathered = await gathering.facts(index)
                    if proposal is None:
                        gathered.notes.append(f"budget limited: {state['budget_reason']}"
                                              if state.get("budget_limited") else "the AI gave no diagnosis for it")
                    finding: Finding = decide(gathered, proposal, owner=facts["owner"], repo=facts["repo"],
                                              head_sha=facts["run"]["head_sha"])
                    findings.append(finding.model_dump())
                    await emit(state, "evidence_check", {
                        "test_id": finding.test_id, "proposed_classification": finding.proposed_classification,
                        "classification": finding.classification, "confidence": finding.confidence,
                        "rule_checks": [c.model_dump() for c in finding.rule_checks],
                        "alternatives_considered": [a.model_dump() for a in finding.alternatives_considered],
                        "adjusted_reason": finding.adjusted_reason,
                        "fetched_by_verifier": finding.fetched_by_verifier,
                    })
            finally:
                gathering.cancel()  # only still-running ones (after an error or a stop); finished tasks ignore it
        return {"findings": findings, "tool_results": verifier_results, "usage": usage}

    # -- 5. summarize: the end of the diagnosis (the level-1 cache stores and replays up to here)
    async def summarize(state: State, config: RunnableConfig) -> dict:
        findings = state.get("findings") or []
        usage = dict(state.get("usage") or b.empty_usage())
        notes: list[str] = []
        summary, source = template_summary(findings), "template"
        answer: str | None = None
        if findings and state.get("budget_limited"):
            notes.append("Template summary: the investigation is budget-limited, so no further AI calls are made.")
        elif findings:
            evidence: dict[str, dict] = {}
            model_input = summary_message(report_facts(findings, state.get("budget_limited", False)),
                                          await plain.project_context(state, deps, evidence))
            prompt = [SystemMessage(SUMMARY_SYSTEM_PROMPT), HumanMessage(model_input)]
            prompt_chars = _chars(prompt)
            estimate = b.estimate_tokens(prompt_chars, limits.max_output_tokens_summary)
            reason = b.check_call(usage, estimate, await repo.tokens_used_today(), limits,
                                  reserve_tokens=limits.fix_stage_reserve_tokens)
            if reason:
                notes.append(f"Template summary instead of an AI summary: {reason}")
            else:
                answer, usage = await _summary_call(state, prompt, prompt_chars, usage, config, notes)
                if answer is not None and not answer.strip():
                    # Nothing visible (e.g. reasoning took the whole output cap): one retry with the lowest
                    # reasoning effort, checked against the budget like any call, before the template.
                    retry_reason = b.check_call(usage, estimate, await repo.tokens_used_today(), limits,
                                                reserve_tokens=limits.fix_stage_reserve_tokens)
                    if retry_reason:
                        notes.append(f"The empty summary was not retried: {retry_reason}")
                    else:
                        notes.append("The summary came back empty, so it was retried once with the lowest "
                                     "reasoning effort.")
                        retried, usage = await _summary_call(state, prompt, prompt_chars, usage, config, notes,
                                                             LOWEST)
                        answer = retried if retried is not None else answer
            if answer is not None:
                text, findings, answer_notes = plain.read_answer(answer, findings, model_input, evidence)
                notes += answer_notes
                if text:  # never an empty summary: otherwise the template above stays
                    summary, source = _cap_words(text, SUMMARY_MAX_WORDS), "llm"
        if answer is None:
            findings, _ = plain.plain_summaries(findings, None, "", answered=False)
        state = {**state, "findings": findings}

        update = {"usage": usage, "summary": summary, "summary_source": source, "notes": notes, "findings": findings}
        result = _report({**state, **update, "notes": list(state.get("notes") or []) + notes})
        await emit(state, "diagnosis_report", result.model_dump())
        if not result.budget_limited:
            investigation_id = uuid.UUID(state["investigation_id"])
            inv = await repo.get_investigation(investigation_id)
            if inv and inv.get("cache_key"):
                snapshot = {k: state.get(k) for k in ("facts", "subjects", "subjects_skipped", "findings",
                                                     "budget_limited", "budget_reason")}
                snapshot |= {"summary": summary, "summary_source": source,
                             "notes": list(state.get("notes") or []) + notes}
                await repo.put_investigation_cache(inv["cache_key"], investigation_id, snapshot)
        return update

    def _report(state: dict) -> Report:
        facts = state["facts"]
        run = facts["run"]
        usage = dict(state.get("usage") or b.empty_usage())
        budget_limited = bool(state.get("budget_limited"))
        return Report(
            owner=facts["owner"], repo=facts["repo"], run_id=facts["run_id"], run_attempt=run["run_attempt"],
            head_sha=run["head_sha"], findings=[Finding.model_validate(f) for f in state.get("findings") or []],
            summary=state["summary"], summary_source=state["summary_source"], budget_limited=budget_limited,
            budget_reason=state.get("budget_reason"),
            usage=Usage(**usage, estimated_cost_usd=b.estimated_cost_usd(usage, deps.prices),
                        budget_limited=budget_limited, budget_reason=state.get("budget_reason")),
            agent_version=AGENT_VERSION, model=deps.model_name, notes=list(state.get("notes") or []),
        )

    # -- 6. report: the final report, with the verified outcome (built only from verification results)
    async def report(state: State) -> dict:
        result = _report(state)
        result.actions = list(state.get("actions") or [])
        result.verified_outcome = verified_outcome(state)
        result.plain_outcome = plain_outcome_of(state.get("verifications") or [])
        payload = result.model_dump()
        if state.get("cached_from"):
            payload["cached_from_investigation_id"] = state["cached_from"]
        await emit(state, "report", payload)
        await repo.set_status(uuid.UUID(state["investigation_id"]), "completed")
        return {}

    async def _summary_call(state: State, prompt: list, prompt_chars: int, usage: dict, config: RunnableConfig,
                            notes: list[str], reasoning_effort: str | None = None) -> tuple[str | None, dict]:
        """One summary call: (the answer, or None if the call failed; usage). Adds its notes to ``notes``."""
        try:
            answer, usage, total = await _stream_summary(state, prompt, prompt_chars, usage, config, reasoning_effort)
        except LiveLLMDisabled:
            raise
        except Exception as exc:
            notes.append(f"Template summary instead of an AI summary: the call failed ({type(exc).__name__}).")
            return None, usage
        effort = f" (reasoning effort: {reasoning_effort})" if reasoning_effort else ""
        if note := b.output_limit_note(f"summary{effort}", "MAX_OUTPUT_TOKENS_SUMMARY",
                                       limits.max_output_tokens_summary, total, answer):
            notes.append(note)
        return answer, usage

    async def _stream_summary(state: State, prompt: list, prompt_chars: int, usage: dict,
                              config: RunnableConfig, reasoning_effort: str | None = None) -> tuple[str, dict, Any]:
        """Stream the overall summary as report_delta events; the plain part after the marker is not
        streamed (it is checked first). A possible partial marker at the end is held back.
        Returns (the whole answer, usage, the aggregated response: its finish reason and reasoning tokens)."""
        model = deps.model("summary", limits.max_output_tokens_summary, reasoning_effort)
        text, sent, total = "", 0, None
        last_emit = time.monotonic()

        def visible_end(final: bool) -> int:
            if final and plain.find_marker(text) is None:
                return len(text)
            return max(sent, plain.stream_safe_end(text))

        async for chunk in model.astream(prompt, config):
            total = chunk if total is None else total + chunk
            text += _text_of(chunk.content)
            end = visible_end(False)
            if end > sent and time.monotonic() - last_emit >= deps.report_delta_seconds:
                await emit(state, "report_delta", {"text": text[sent:end]})
                sent, last_emit = end, time.monotonic()
        end = visible_end(True)
        if end > sent:
            await emit(state, "report_delta", {"text": text[sent:end]})
        usage = await record(state, "summary", usage, total, prompt_chars, len(text))
        return text, usage, total

    graph = StateGraph(State)
    graph.add_node("ingest", ingest)
    graph.add_node("agent", agent)
    graph.add_node("tools", tools)
    graph.add_node("diagnose", diagnose)
    graph.add_node("evidence_gate", evidence_gate)
    graph.add_node("summarize", summarize)
    graph.add_node("report", report)
    graph.add_conditional_edges(START, lambda s: "propose_actions" if s.get("from_cache") else "ingest",
                                ["ingest", "propose_actions"])
    graph.add_conditional_edges("ingest", after_ingest, ["agent", "summarize"])
    graph.add_conditional_edges("agent", after_agent, ["tools", "diagnose"])
    graph.add_conditional_edges("tools", after_tools, ["agent", "diagnose"])
    graph.add_edge("diagnose", "evidence_gate")
    graph.add_edge("evidence_gate", "summarize")
    graph.add_edge("summarize", "propose_actions")
    add_action_stage(graph, deps, emit, record)
    graph.add_edge("report", END)
    return graph.compile(checkpointer=checkpointer)


def plain_outcome_of(verifications: list[dict]) -> str | None:
    """Built fresh from this investigation's own verification results (never from a cache)."""
    if not verifications:
        return None
    last = verifications[-1]
    fix = next((v for v in reversed(verifications) if v["kind"] == "fix_pr"), None) if last["noise"] else None
    return plain.plain_outcome(last, fix)


def _counts(usage: dict) -> dict:
    return {"llm_calls": usage["llm_calls"], "tool_calls": usage["tool_calls"]}
