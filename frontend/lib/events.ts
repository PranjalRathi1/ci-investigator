/**
 * Investigation events as they arrive over SSE, and everything derived from them.
 * The backend sends every event as a default "message" with data = {seq, type, payload, created_at}.
 * New event types will be added by the agent; anything unknown is kept and shown generically.
 */

import type { InvestigationStatus } from "@/lib/api";

/** Event types that end an investigation (until a "resumed" event continues an interrupted one). */
export const TERMINAL_EVENT_TYPES: ReadonlySet<string> = new Set(["report", "error", "stopped", "interrupted"]);

/** True when the latest ending event is not followed by a "resumed" one. */
export function hasEnded(events: InvestigationEvent[]): boolean {
  for (let i = events.length - 1; i >= 0; i--) {
    if (TERMINAL_EVENT_TYPES.has(events[i].type)) return true;
    if (events[i].type === "resumed") return false;
  }
  return false;
}

export interface InvestigationEvent {
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  createdAt: string | null;
}

/** Parse one SSE message; null if it is not a valid envelope. */
export function parseEnvelope(data: string): InvestigationEvent | null {
  try {
    const raw = JSON.parse(data) as Record<string, unknown>;
    const seq = Number(raw.seq);
    if (!Number.isInteger(seq) || seq < 1 || typeof raw.type !== "string") return null;
    const payload = raw.payload && typeof raw.payload === "object" ? (raw.payload as Record<string, unknown>) : {};
    return { seq, type: raw.type, payload, createdAt: typeof raw.created_at === "string" ? raw.created_at : null };
  } catch {
    return null;
  }
}

/** Insert keeping seq order; an event already present (same seq) is ignored. */
export function insertEvent(events: InvestigationEvent[], event: InvestigationEvent): InvestigationEvent[] {
  if (events.some((e) => e.seq === event.seq)) return events;
  const last = events[events.length - 1];
  if (!last || last.seq < event.seq) return [...events, event];
  return [...events, event].sort((a, b) => a.seq - b.seq);
}

// ---------------------------------------------------------------- typed payloads

export interface RunSummary {
  run_id?: number;
  name?: string | null;
  conclusion?: string | null;
  head_sha?: string;
  head_branch?: string | null;
  run_attempt?: number;
  html_url?: string;
  commit_title?: string;
}

export interface FailedStep {
  job_id?: number;
  job_name?: string;
  job_url?: string | null;
  step_name?: string | null;
  step_number?: number | null;
}

export interface LogExcerpt {
  job_id?: number;
  job_name?: string;
  step_name?: string | null;
  scoped_to_step?: boolean;
  lines?: string[];
  truncated?: boolean;
  failing_tests?: string[];
}

export function str(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

export function strList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

// ---------------------------------------------------------------- derived state

/** Status changes the events imply. The latest one wins over the status fetched on load. */
const STATUS_FROM_EVENT: Record<string, InvestigationStatus> = {
  started: "running",
  resumed: "running",
  approval_requested: "awaiting_approval",
  approval_decided: "running",
  action_executed: "waiting_ci",
  verification_result: "running",
  report: "completed",
  error: "failed",
  stopped: "stopped",
  interrupted: "interrupted",
};

export function deriveStatus(initial: InvestigationStatus, events: InvestigationEvent[]): InvestigationStatus {
  for (let i = events.length - 1; i >= 0; i--) {
    const status = STATUS_FROM_EVENT[events[i].type];
    if (status) return status;
  }
  return initial;
}

export function isLive(status: InvestigationStatus): boolean {
  return status === "queued" || status === "running" || status === "waiting_ci";
}

export function isStoppable(status: InvestigationStatus): boolean {
  return status === "queued" || status === "running" || status === "awaiting_approval" || status === "waiting_ci";
}

export function lastOfType(events: InvestigationEvent[], type: string): InvestigationEvent | undefined {
  for (let i = events.length - 1; i >= 0; i--) if (events[i].type === type) return events[i];
  return undefined;
}

export interface FailedStepFinding {
  jobName: string;
  stepName: string | null;
  stepNumber: number | null;
  jobUrl: string | null;
}

// ---------------------------------------------------------------- diagnosis, evidence, report

export type Classification = "regression" | "flaky" | "suspected_flaky" | "environment" | "insufficient_evidence";
export type Confidence = "high" | "medium" | "low";

export interface RuleCheck {
  rule: string;
  passed: boolean;
  detail: string;
}

/** One failing test (or failed job without tests) as the evidence rules decided it. */
export interface FindingCard {
  testId: string;
  kind: "test" | "job";
  jobName: string | null;
  proposed: Classification | null;
  classification: Classification;
  confidence: Confidence | null;
  commitSha: string | null;
  commitUrl: string | null;
  file: string | null;
  lines: { start: number; end: number } | null;
  fileUrl: string | null;
  ruleChecks: RuleCheck[];
  action: string;
  explanation: string;
  /** Other classes the AI considered for this test, and why it rejected each (at most 2). */
  alternatives: { classification: Classification; whyRejected: string }[];
  adjustedReason: string | null;
  /** "In simple terms" for this test (from the report): the model's text or the template */
  plain: PlainText | null;
  /** Environment failures: what in the setup broke, from the log and the diff (a recommendation only) */
  setupFix: SetupFix | null;
  /** false while only the evidence check is in (the report adds links and the action) */
  final: boolean;
}

export interface SetupFix {
  recommendation: string;
  file: string | null;
  line: string | null;
  commitSha: string | null;
  commitTitle: string | null;
  comparedWith: string | null;
  package: string | null;
  requested: string | null;
}

function setupFix(value: unknown): SetupFix | null {
  if (!value || typeof value !== "object") return null;
  const v = value as Record<string, unknown>;
  const recommendation = str(v.recommendation);
  if (!recommendation) return null;
  return {
    recommendation,
    file: str(v.file),
    line: str(v.line),
    commitSha: str(v.commit_sha),
    commitTitle: str(v.commit_title),
    comparedWith: str(v.compared_with),
    package: str(v.package),
    requested: str(v.requested),
  };
}

export interface PlainText {
  whatBroke: string;
  whatToDo: string;
  source: "llm" | "template";
}

function plainText(value: unknown): PlainText | null {
  if (!value || typeof value !== "object") return null;
  const v = value as Record<string, unknown>;
  const whatBroke = str(v.what_broke);
  const whatToDo = str(v.what_to_do);
  return whatBroke && whatToDo ? { whatBroke, whatToDo, source: v.source === "llm" ? "llm" : "template" } : null;
}

/** "tests/test_cart.py::test_total_with_tax[eu]" → "Total with tax"; a failed job without tests
 * ("job test (3.13): Install") → "The “Install” step". */
export function humanTestName(testId: string): string {
  const job = /^job .*: (.+)$/.exec(testId);
  if (job && !testId.includes("::")) return `The “${job[1]}” step`;
  const name = (testId.split("::").pop() ?? testId).replace(/\[.*$/, "").replace(/^test_/, "").replaceAll("_", " ").trim();
  return name.charAt(0).toUpperCase() + name.slice(1);
}

export interface UsageSummary {
  llmCalls: number;
  toolCalls: number;
  inputTokens: number;
  cachedInputTokens: number;
  outputTokens: number;
  /** The part of outputTokens the model spent on hidden reasoning (0 when not reported). */
  reasoningTokens: number;
  costUsd: number | null;
}

export interface ReportInfo {
  summary: string;
  budgetLimited: boolean;
  budgetReason: string | null;
  usage: UsageSummary;
  notes: string[];
}

export interface CacheHit {
  cachedFrom: string;
  cachedAt: string | null;
}

const CLASSIFICATIONS: ReadonlySet<string> = new Set([
  "regression", "flaky", "suspected_flaky", "environment", "insufficient_evidence",
]);

function classification(value: unknown): Classification | null {
  return typeof value === "string" && CLASSIFICATIONS.has(value) ? (value as Classification) : null;
}

function confidence(value: unknown): Confidence | null {
  return value === "high" || value === "medium" || value === "low" ? value : null;
}

function num(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function ruleChecks(value: unknown): RuleCheck[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((c): c is Record<string, unknown> => !!c && typeof c === "object")
    .map((c) => ({ rule: str(c.rule) ?? "rule", passed: c.passed === true, detail: str(c.detail) ?? "" }));
}

function alternatives(value: unknown): FindingCard["alternatives"] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((a) => {
    const v = a && typeof a === "object" ? (a as Record<string, unknown>) : {};
    const cls = classification(v.classification);
    const why = str(v.why_rejected);
    return cls && why ? [{ classification: cls, whyRejected: why }] : [];
  });
}

function lineRange(value: unknown): FindingCard["lines"] {
  if (!value || typeof value !== "object") return null;
  const v = value as Record<string, unknown>;
  return typeof v.start === "number" && typeof v.end === "number" ? { start: v.start, end: v.end } : null;
}

function cardFrom(p: Record<string, unknown>, final: boolean, explanation = ""): FindingCard | null {
  const testId = str(p.test_id);
  const cls = classification(p.classification);
  if (!testId || !cls) return null;
  return {
    testId,
    kind: p.kind === "job" ? "job" : "test",
    jobName: str(p.job_name),
    proposed: classification(p.proposed_classification),
    classification: cls,
    confidence: confidence(p.confidence),
    commitSha: str(p.suspected_commit_sha),
    commitUrl: str(p.suspected_commit_url),
    file: str(p.suspected_file),
    lines: lineRange(p.suspected_lines),
    fileUrl: str(p.suspected_file_url),
    ruleChecks: ruleChecks(p.rule_checks),
    action: str(p.recommended_action) ?? "",
    explanation: str(p.explanation) ?? explanation,
    alternatives: alternatives(p.alternatives_considered),
    adjustedReason: str(p.adjusted_reason),
    plain: plainText(p.plain_summary),
    setupFix: setupFix(p.setup_fix),
    final,
  };
}

function usageFrom(value: unknown): UsageSummary {
  const u = value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  return {
    llmCalls: num(u.llm_calls),
    toolCalls: num(u.tool_calls),
    inputTokens: num(u.input_tokens),
    cachedInputTokens: num(u.cached_input_tokens),
    outputTokens: num(u.output_tokens),
    reasoningTokens: num(u.reasoning_tokens),
    costUsd: typeof u.estimated_cost_usd === "number" ? u.estimated_cost_usd : null,
  };
}

/** Everything the Findings panel shows. Later: approval. */
export interface Findings {
  failingTests: string[];
  failedSteps: FailedStepFinding[];
  failedJobsCount: number | null; // known once ingest_done arrives
  errorMessage: string | null;
  stoppedMessage: string | null;
  cards: FindingCard[];
  summaryDraft: string; // the summary as it streams in
  report: ReportInfo | null;
  cacheHit: CacheHit | null;
  /** One plain sentence about the verified outcome (only after CI verified an action). */
  plainOutcome: string | null;
}

export function deriveFindings(events: InvestigationEvent[]): Findings {
  const failingTests: string[] = [];
  const failedSteps: FailedStepFinding[] = [];
  let failedJobsCount: number | null = null;
  let errorMessage: string | null = null;
  let stoppedMessage: string | null = null;
  let cards: FindingCard[] = [];
  let summaryDraft = "";
  let report: ReportInfo | null = null;
  let cacheHit: CacheHit | null = null;
  let plainOutcome: string | null = null;
  const explanations = new Map<string, string>();

  for (const event of events) {
    const p = event.payload;
    switch (event.type) {
      case "failed_step":
        failedSteps.push({
          jobName: str(p.job_name) ?? "Unnamed job",
          stepName: str(p.step_name),
          stepNumber: typeof p.step_number === "number" ? p.step_number : null,
          jobUrl: str(p.job_url),
        });
        break;
      case "log_excerpt":
        for (const id of strList(p.failing_tests)) if (!failingTests.includes(id)) failingTests.push(id);
        break;
      case "ingest_done":
        failedJobsCount = typeof p.failed_jobs === "number" ? p.failed_jobs : null;
        for (const id of strList(p.failing_tests)) if (!failingTests.includes(id)) failingTests.push(id);
        break;
      case "error":
        errorMessage = str(p.message) ?? "The investigation failed.";
        break;
      case "stopped":
      case "interrupted":
        stoppedMessage = str(p.message);
        break;
      case "cache_hit":
        cacheHit = { cachedFrom: str(p.cached_from_investigation_id) ?? "", cachedAt: str(p.cached_at) };
        break;
      case "diagnosis_proposed":
        if (Array.isArray(p.tests)) {
          for (const t of p.tests as Record<string, unknown>[]) {
            const id = str(t?.test_id);
            if (id) explanations.set(id, str(t.explanation) ?? "");
          }
        }
        break;
      case "evidence_check": {
        const card = cardFrom(p, false, explanations.get(str(p.test_id) ?? "") ?? "");
        if (card) cards = [...cards.filter((c) => c.testId !== card.testId), card];
        break;
      }
      case "report_delta":
        summaryDraft += str(p.text) ?? "";
        break;
      case "verification_result":
        plainOutcome = str(p.plain_outcome) ?? plainOutcome;
        break;
      case "diagnosis_report": // the end of the diagnosis; the final "report" repeats it with the outcome
      case "report": {
        if (event.type === "report") plainOutcome = str(p.plain_outcome) ?? plainOutcome;
        const list = Array.isArray(p.findings) ? (p.findings as Record<string, unknown>[]) : [];
        cards = list.map((f) => cardFrom(f, true)).filter((c): c is FindingCard => c !== null);
        report = {
          summary: str(p.summary) ?? "",
          budgetLimited: p.budget_limited === true,
          budgetReason: str(p.budget_reason),
          usage: usageFrom(p.usage),
          notes: strList(p.notes),
        };
        break;
      }
    }
  }
  return {
    failingTests, failedSteps, failedJobsCount, errorMessage, stoppedMessage, cards, summaryDraft, report, cacheHit,
    plainOutcome,
  };
}

/**
 * The summary streams as many small report_delta events. The timeline shows them as ONE row that grows
 * (at the first delta's place); once the final report is in, that row is dropped (the report row has it).
 */
export function collapseSummaryDeltas(events: InvestigationEvent[]): InvestigationEvent[] {
  const deltas = events.filter((e) => e.type === "report_delta");
  if (deltas.length === 0) return events;
  if (events.some((e) => e.type === "report" || e.type === "diagnosis_report")) {
    return events.filter((e) => e.type !== "report_delta");
  }
  const merged: InvestigationEvent = {
    ...deltas[0],
    payload: { text: deltas.map((e) => str(e.payload.text) ?? "").join("") },
  };
  return events.filter((e) => e.type !== "report_delta" || e === deltas[0]).map((e) => (e === deltas[0] ? merged : e));
}

// ---------------------------------------------------------------- display helpers

/**
 * A rule check's `passed` says whether the CONDITION named by its rule id holds; `detail` is the fact observed.
 * So the mark goes with the condition, and the fact follows as evidence.
 */
const RULE_LABELS: Record<string, string> = {
  "environment.failed_before_tests": "Failed before any test ran",
  "environment.setup_error_pattern": "Install/setup error in the log",
  "environment.installed_package_error": "Error raised inside an installed package; project code unchanged",
  "flaky.test_history": "Test history available",
  "flaky.same_sha_pass_and_fail": "Passed and failed on the same commit",
  "flaky.unexplained_failures_on_2_or_more_commits": "Unexplained failures on 2 or more commits",
  "flaky.failed_on_2_or_more_commits": "Failed on 2 or more commits", // rules v1 (older reports)
  "flaky.failure_rate_5_to_60_percent": "Failure rate between 5% and 60%",
  "flaky.test_file_unchanged": "Test file unchanged",
  "regression.last_green_run_exists": "A green run exists before this one",
  "regression.suspected_file_in_green_to_red_diff": "Suspected file changed since the last green run",
  "regression.file_in_traceback_or_imported_by_test": "Suspected file in the traceback or imported by the test",
  "regression.stable_before_window": "Passed in 3+ runs in a row before the window",
  "regression.never_failed_before_window": "Never failed at or before the last green run", // rules v1
  "regression.suspected_commit_in_window (info)": "Suspected commit is in that window (info only)",
  "environment.dependency_file_changed": "A dependency file changed",
  "environment.pip_version_not_found": "pip found no such version",
};

export function ruleLabel(rule: string): string {
  return RULE_LABELS[rule] ?? rule.replaceAll("_", " ");
}

/** The classification a rule tests, from its name: "regression.stable_before_window" → "regression". */
export function ruleFamily(rule: string): string {
  return rule.split(".")[0];
}

/** Rule checks for the card: the rules of the final class first (suspected flaky uses the flaky rules;
 * insufficient evidence shows the rules of the class the AI proposed), then the others, grouped. */
export function groupRuleChecks(card: FindingCard): {
  family: string | null;
  primary: RuleCheck[];
  others: { family: string; checks: RuleCheck[] }[];
} {
  const familyOf = (c: Classification | null) =>
    c === "suspected_flaky" ? "flaky" : c === "insufficient_evidence" ? null : c;
  const family = familyOf(card.classification) ?? familyOf(card.proposed);
  const primary = card.ruleChecks.filter((c) => ruleFamily(c.rule) === family);
  if (family === null || primary.length === 0) return { family: null, primary: card.ruleChecks, others: [] };
  const others: { family: string; checks: RuleCheck[] }[] = [];
  for (const check of card.ruleChecks) {
    const name = ruleFamily(check.rule);
    if (name === family) continue;
    const group = others.find((g) => g.family === name);
    if (group) group.checks.push(check);
    else others.push({ family: name, checks: [check] });
  }
  return { family, primary, others };
}

export const CLASSIFICATION_DISPLAY: Record<Classification, { label: string; tone: "fail" | "warn" | "env" | "info" }> = {
  regression: { label: "Regression", tone: "fail" },
  flaky: { label: "Flaky", tone: "warn" },
  suspected_flaky: { label: "Suspected flaky", tone: "warn" },
  environment: { label: "Environment", tone: "env" },
  insufficient_evidence: { label: "Insufficient evidence", tone: "info" },
};

/** The recommended action as text (the Action section below the cards offers the buttons). */
/** The backend cuts text for the model's input with "...[truncated: N more characters]". That mark is for the model
 * only; events stored before it was kept out of the UI may still carry it, so it is removed from anything shown. */
export function withoutModelMarks(text: string): string {
  return text.replace(/\n?\.\.\.\[truncated: \d+ more characters\]/g, "");
}

export function actionText(action: string): string {
  switch (action) {
    case "fix":
      return "Fix the code: see the proposed patch in Action.";
    case "rerun":
      return "Re-run the failed jobs.";
    case "human review":
      return "Needs a human review: the evidence doesn't settle it.";
    default:
      return action.startsWith("none") ? "No code change: fix the setup problem." : action;
  }
}

/** "N AI calls · N tool calls · ~X tokens (~R reasoning) · ~$Y": the reasoning part only when the model reported
 * some (it is already inside the total), the cost only when prices are configured. */
export function usageLine(usage: UsageSummary): string {
  const reasoning = usage.reasoningTokens > 0 ? ` (~${usage.reasoningTokens.toLocaleString("en-US")} reasoning)` : "";
  const parts = [
    `${usage.llmCalls} AI ${usage.llmCalls === 1 ? "call" : "calls"}`,
    `${usage.toolCalls} tool ${usage.toolCalls === 1 ? "call" : "calls"}`,
    `~${(usage.inputTokens + usage.outputTokens).toLocaleString("en-US")} tokens${reasoning}`,
  ];
  if (usage.costUsd === 0) parts.push("$0");
  else if (usage.costUsd !== null) parts.push(`~$${usage.costUsd.toFixed(usage.costUsd < 0.01 ? 4 : 2)}`);
  return parts.join(" · ");
}

/** Link to a job log, opened at the failed step when its number is known. */
export function stepLogUrl(step: FailedStepFinding): string | null {
  if (!step.jobUrl) return null;
  return step.stepNumber ? `${step.jobUrl}#step:${step.stepNumber}:1` : step.jobUrl;
}

// ---------------------------------------------------------------- the action stage

export type ActionKind = "fix_pr" | "rerun_failed_jobs";

export interface ValidationCheck {
  check: string;
  passed: boolean;
  detail: string;
}

export interface ActionProposal {
  kind: ActionKind | null;
  executable: boolean;
  /** regressions that get no patch (not Python: the safety checks read Python only) */
  noPatch: string[];
  tests: string[];
  knownFlaky: string[];
  why: string;
  whyNot: string;
  humanCheck: string[];
}

export interface FixView {
  seq: number;
  attempt: number;
  generation: number;
  ok: boolean;
  suggestedOnly: boolean;
  diff: string;
  files: string[];
  linesChanged: number;
  checks: ValidationCheck[];
  rationale: string;
  riskNotes: string;
}

export interface Link {
  label: string;
  url: string;
}

export interface ApprovalView {
  seq: number;
  actionId: string;
  kind: ActionKind;
  summary: string;
  tests: string[];
  diff: string | null;
  files: string[];
  linesChanged: number | null;
  checks: ValidationCheck[];
  rationale: string | null;
  risks: string | null;
  attempt: number | null;
  noise: boolean;
  links: Link[];
}

export interface CiStatusView {
  kind: ActionKind;
  status: string;
  conclusion: string | null;
  runUrl: string | null;
  prUrl: string | null;
  detail: string | null;
}

export interface VerificationView {
  seq: number;
  kind: ActionKind;
  attempt: number | null;
  noise: boolean;
  outcome: string;
  detail: string;
  runUrl: string | null;
  prUrl: string | null;
  prNumber: number | null;
  perTest: { testId: string; outcome: string }[];
}

export interface HandoverView {
  reason: string;
  tried: string[];
  evidence: string[];
  links: Link[];
  lookAt: string[];
}

export interface ExecutedView {
  kind: ActionKind;
  prUrl: string | null;
  prNumber: number | null;
  branch: string | null;
  runUrl: string | null;
  rerunAttempt: number | null;
}

export type ActionPhase =
  | "none" // nothing proposed (yet)
  | "preparing" // proposed; a patch is being generated
  | "suggested" // read-only: a suggested patch, never executed
  | "awaiting_approval"
  | "executing" // approved; pushing or triggering
  | "waiting_ci"
  | "done"; // a final report is in

export interface ActionState {
  phase: ActionPhase;
  proposal: ActionProposal | null;
  fix: FixView | null; // the latest generated patch
  fixes: FixView[];
  approval: ApprovalView | null; // the pending one, if any
  rejected: { reason: string | null } | null;
  executed: ExecutedView | null; // the latest executed action
  ci: CiStatusView | null; // the latest CI status of the latest executed action
  verifications: VerificationView[];
  handover: HandoverView | null;
  outcome: { outcome: string; detail: string } | null; // from the final report
}

function actionKind(value: unknown): ActionKind | null {
  return value === "fix_pr" || value === "rerun_failed_jobs" ? value : null;
}

function checks(value: unknown): ValidationCheck[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((c): c is Record<string, unknown> => !!c && typeof c === "object")
    .map((c) => ({ check: str(c.check) ?? "check", passed: c.passed === true, detail: str(c.detail) ?? "" }));
}

function links(value: unknown): Link[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((l) => {
    const v = l && typeof l === "object" ? (l as Record<string, unknown>) : {};
    const label = str(v.label);
    const url = str(v.url);
    return label && url && url.startsWith("https://") ? [{ label, url }] : [];
  });
}

function numOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function deriveAction(events: InvestigationEvent[]): ActionState {
  const state: ActionState = {
    phase: "none", proposal: null, fix: null, fixes: [], approval: null, rejected: null, executed: null, ci: null,
    verifications: [], handover: null, outcome: null,
  };
  for (const event of events) {
    const p = event.payload;
    switch (event.type) {
      case "actions_proposed":
        state.proposal = {
          kind: actionKind(p.kind),
          executable: p.executable === true,
          noPatch: strList(p.no_patch),
          tests: strList(p.tests),
          knownFlaky: strList(p.known_flaky),
          why: str(p.why) ?? "",
          whyNot: str(p.why_not) ?? "",
          humanCheck: strList(p.human_check),
        };
        state.phase = state.proposal.kind ? "preparing" : "none";
        break;
      case "fix_generated": {
        const fix: FixView = {
          seq: event.seq,
          attempt: numOrNull(p.attempt) ?? 1,
          generation: numOrNull(p.generation) ?? 1,
          ok: p.ok === true,
          suggestedOnly: p.suggested_only === true,
          diff: str(p.diff) ?? "",
          files: strList(p.files),
          linesChanged: numOrNull(p.lines_changed) ?? 0,
          checks: checks(p.validation_checks),
          rationale: str(p.rationale) ?? "",
          riskNotes: str(p.risk_notes) ?? "",
        };
        state.fixes.push(fix);
        state.fix = fix;
        if (fix.ok && fix.suggestedOnly) state.phase = "suggested";
        break;
      }
      case "approval_requested": {
        const kind = actionKind(p.kind);
        const actionId = str(p.action_id);
        if (!kind || !actionId) break;
        state.approval = {
          seq: event.seq,
          actionId,
          kind,
          summary: str(p.summary) ?? "",
          tests: strList(p.tests),
          diff: str(p.diff),
          files: strList(p.files),
          linesChanged: numOrNull(p.lines_changed),
          checks: checks(p.validation_checks),
          rationale: str(p.rationale),
          risks: str(p.risks),
          attempt: numOrNull(p.attempt),
          noise: p.noise === true,
          links: links(p.evidence_links),
        };
        state.phase = "awaiting_approval";
        break;
      }
      case "approval_decided":
        if (state.approval && str(p.action_id) === state.approval.actionId) {
          if (p.decision === "reject") state.rejected = { reason: str(p.reason) };
          else state.phase = "executing";
          state.approval = null;
        }
        break;
      case "action_executed": {
        const kind = actionKind(p.kind);
        if (!kind) break;
        state.executed = {
          kind,
          prUrl: str(p.pr_url),
          prNumber: numOrNull(p.pr_number),
          branch: str(p.branch),
          runUrl: str(p.run_url),
          rerunAttempt: numOrNull(p.rerun_attempt),
        };
        state.ci = null;
        state.phase = "waiting_ci";
        break;
      }
      case "ci_status": {
        const kind = actionKind(p.kind);
        if (!kind) break;
        state.ci = {
          kind,
          status: str(p.status) ?? "pending",
          conclusion: str(p.conclusion),
          runUrl: str(p.run_url),
          prUrl: str(p.pr_url),
          detail: str(p.detail),
        };
        break;
      }
      case "verification_result": {
        const kind = actionKind(p.kind);
        if (!kind) break;
        const perTest = Array.isArray(p.per_test_outcomes)
          ? (p.per_test_outcomes as Record<string, unknown>[]).flatMap((t) => {
              const testId = str(t?.test_id);
              return testId ? [{ testId, outcome: str(t.outcome) ?? "unknown" }] : [];
            })
          : [];
        state.verifications.push({
          seq: event.seq,
          kind,
          attempt: numOrNull(p.attempt),
          noise: p.noise === true,
          outcome: str(p.outcome) ?? "unknown",
          detail: str(p.detail) ?? "",
          runUrl: str(p.run_url),
          prUrl: str(p.pr_url),
          prNumber: numOrNull(p.pr_number),
          perTest,
        });
        state.phase = "executing"; // what follows: a retry, a re-run offer, a handover or the report
        break;
      }
      case "handover":
        state.handover = {
          reason: str(p.reason) ?? "A person needs to look at this.",
          tried: strList(p.tried),
          evidence: strList(p.evidence),
          links: links(p.links),
          lookAt: strList(p.look_at),
        };
        break;
      case "report": {
        const v = p.verified_outcome && typeof p.verified_outcome === "object"
          ? (p.verified_outcome as Record<string, unknown>)
          : null;
        if (v) state.outcome = { outcome: str(v.outcome) ?? "no_action", detail: str(v.detail) ?? "" };
        if (state.phase !== "suggested") state.phase = "done";
        state.approval = null;
        break;
      }
    }
  }
  return state;
}

/** How each verified outcome reads, and its colour. Success is only ever stated from CI's verification. */
export const OUTCOME_DISPLAY: Record<string, { title: string; tone: "pass" | "warn" | "fail" | "info" }> = {
  verified_fixed: { title: "Verified by CI: the failing test now passes", tone: "pass" },
  verified_fixed_flaky_noise: { title: "Fix verified; CI is red only because of a known-flaky test", tone: "warn" },
  still_failing: { title: "Still failing", tone: "fail" },
  new_failure: { title: "The fix caused a new failure", tone: "fail" },
  verified_passed_on_rerun: { title: "Verified by CI: passed on re-run", tone: "pass" },
  failed_again: { title: "Failed again on re-run", tone: "fail" },
  timeout: { title: "No CI result in time", tone: "warn" },
  handed_over: { title: "Handed over to a human", tone: "info" },
  rejected_by_user: { title: "Rejected: nothing was executed", tone: "info" },
  suggested_patch: { title: "Suggested patch only (actions disabled for this repository)", tone: "info" },
  no_action: { title: "No automatic action", tone: "info" },
};

export function outcomeDisplay(outcome: string): { title: string; tone: "pass" | "warn" | "fail" | "info" } {
  return OUTCOME_DISPLAY[outcome] ?? { title: outcome.replaceAll("_", " "), tone: "info" };
}

/** A unified diff as display lines: kind and the old/new line numbers from the hunk headers. */
export interface DiffLine {
  kind: "file" | "hunk" | "add" | "del" | "ctx";
  text: string;
  oldNo: number | null;
  newNo: number | null;
}

export function parseUnifiedDiff(diff: string): DiffLine[] {
  const out: DiffLine[] = [];
  let oldNo = 0;
  let newNo = 0;
  for (const raw of diff.split("\n")) {
    if (raw === "" || raw.startsWith("\\")) continue;
    if (raw.startsWith("--- ")) continue;
    if (raw.startsWith("+++ ")) {
      out.push({ kind: "file", text: raw.slice(4).replace(/^b\//, ""), oldNo: null, newNo: null });
      continue;
    }
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(raw);
    if (hunk) {
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[2]);
      out.push({ kind: "hunk", text: raw, oldNo: null, newNo: null });
    } else if (raw.startsWith("+")) {
      out.push({ kind: "add", text: raw.slice(1), oldNo: null, newNo: newNo++ });
    } else if (raw.startsWith("-")) {
      out.push({ kind: "del", text: raw.slice(1), oldNo: oldNo++, newNo: null });
    } else {
      out.push({ kind: "ctx", text: raw.slice(1), oldNo: oldNo++, newNo: newNo++ });
    }
  }
  return out;
}

const CHECK_LABELS: Record<string, string> = {
  "answer.schema": "The AI's answer matched the fix format",
  "edits.present": "At least one edit",
  "edits.old_snippet_found_once": "Each edit's original text found exactly once",
  "edits.differs_from_previous_attempt": "Different from the patch that already failed",
  "scope.no_test_files": "No test files changed",
  "scope.no_workflow_files": "No workflow files changed",
  "scope.max_2_source_files": "At most 2 source files",
  "scope.no_new_or_deleted_files": "No new or deleted files",
  "scope.max_40_lines": "At most 40 lines changed",
  "syntax.parses": "The patched file parses",
  "signatures.unchanged": "Function signatures unchanged",
};

export function checkLabel(check: string): string {
  return CHECK_LABELS[check] ?? check.replaceAll("_", " ").replaceAll(".", ": ");
}
