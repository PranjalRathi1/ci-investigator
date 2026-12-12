"use client";

import { useRouter } from "next/navigation";
import { useState, useTransition, type ReactNode } from "react";

import { LogExcerpt } from "@/components/investigation/log-excerpt";
import {
  BreakableId,
  CheckIcon,
  ChevronIcon,
  CrossIcon,
  ExternalLink,
  RetryIcon,
  StatusLamp,
  buttonSecondary,
} from "@/components/primitives";
import { ApiError, createInvestigation } from "@/lib/api";
import {
  CLASSIFICATION_DISPLAY,
  ruleLabel,
  str,
  strList,
  usageLine,
  type Classification,
  type InvestigationEvent,
  type RuleCheck,
} from "@/lib/events";
import { formatDateTime, formatTime, plural, type Tone } from "@/lib/status";

export interface RowContext {
  runUrl: string;
  owner: string;
  repo: string;
}

interface RowProps {
  event: InvestigationEvent;
  context: RowContext;
}

interface RowSpec {
  label: string;
  tone?: Tone;
  Content: (props: RowProps) => ReactNode;
}

// ---------------------------------------------------------------- content per event type

function StartedContent({ event, context }: RowProps) {
  const p = event.payload;
  const actionable = p.mode === "actionable";
  return (
    <>
      <p>
        Started investigating <span className="font-mono text-mono-sm">{`${context.owner}/${context.repo}`}</span>{" "}
        run <span className="font-mono text-mono-sm tabular-nums">{String(p.run_id ?? "")}</span>.
      </p>
      <p className="mt-1 text-sm text-ink-2">
        {actionable
          ? "Actions enabled: a re-run or a draft fix PR is possible, only after you approve it."
          : "Read-only: this repository can be investigated, not changed."}
      </p>
    </>
  );
}

function RunSummaryContent({ event, context }: RowProps) {
  const p = event.payload;
  const sha = str(p.head_sha);
  const attempt = typeof p.run_attempt === "number" ? p.run_attempt : 1;
  return (
    <>
      <p>
        <span className="font-medium">{str(p.name) ?? "Workflow run"}</span>
        {str(p.head_branch) ? (
          <>
            {" "}
            on <span className="font-mono text-mono-sm">{str(p.head_branch)}</span>
          </>
        ) : null}{" "}
        concluded <span className="font-medium">{str(p.conclusion) ?? "unknown"}</span>
        {attempt > 1 ? <span className="text-ink-2"> (attempt {attempt})</span> : null}.
      </p>
      {sha ? (
        <p className="mt-1 flex flex-wrap items-baseline gap-x-2 text-sm text-ink-2">
          <ExternalLink
            href={`https://github.com/${context.owner}/${context.repo}/commit/${sha}`}
            className="font-mono text-mono-sm"
          >
            {sha.slice(0, 7)}
          </ExternalLink>
          <span className="min-w-0 [overflow-wrap:anywhere]">{str(p.commit_title) ?? ""}</span>
        </p>
      ) : null}
    </>
  );
}

function FailedStepContent({ event }: RowProps) {
  const p = event.payload;
  const jobUrl = str(p.job_url);
  const stepName = str(p.step_name);
  const stepNumber = typeof p.step_number === "number" ? p.step_number : null;
  const logUrl = jobUrl && stepNumber ? `${jobUrl}#step:${stepNumber}:1` : jobUrl;
  return (
    <>
      <p>
        Job <span className="font-medium">{str(p.job_name) ?? "unnamed"}</span>{" "}
        {stepName ? (
          <>
            failed at step {stepNumber ?? "?"}, <span className="font-medium">{stepName}</span>.
          </>
        ) : (
          "failed, but GitHub recorded no failed step."
        )}
      </p>
      {logUrl ? (
        <p className="mt-1 text-sm">
          <ExternalLink href={logUrl}>Open the job log on GitHub</ExternalLink>
        </p>
      ) : null}
    </>
  );
}

function LogExcerptContent({ event }: RowProps) {
  const p = event.payload;
  const failing = strList(p.failing_tests);
  const lines = strList(p.lines);
  const stepName = str(p.step_name);
  return (
    <div className="flex flex-col gap-3">
      <p>
        From <span className="font-medium">{str(p.job_name) ?? "the job"}</span>
        {stepName ? (
          <>
            {" "}
            › <span className="font-medium">{stepName}</span>
          </>
        ) : null}
        : {failing.length > 0 ? plural(failing.length, "failing test") : "no failing tests reported"}.
      </p>
      {failing.length > 0 ? (
        <ul aria-label="Failing tests" className="flex flex-wrap gap-1.5">
          {failing.map((testId) => (
            <li
              key={testId}
              className="rounded-sm border border-fail-rule bg-fail-bg px-2 py-1 font-mono text-mono-sm text-fail break-words"
            >
              <BreakableId value={testId} />
            </li>
          ))}
        </ul>
      ) : null}
      {p.truncated === true || p.scoped_to_step === false ? (
        <ul className="flex flex-col gap-1 text-sm text-ink-2">
          {p.truncated === true ? <li>Excerpt shortened: some lines or long lines were cut.</li> : null}
          {p.scoped_to_step === false ? (
            <li>Couldn&apos;t narrow the log to the failed step, so this excerpt comes from the whole job log.</li>
          ) : null}
        </ul>
      ) : null}
      <LogExcerpt lines={lines} />
    </div>
  );
}

function IngestDoneContent({ event }: RowProps) {
  const p = event.payload;
  const jobs = typeof p.failed_jobs === "number" ? p.failed_jobs : null;
  const tests = strList(p.failing_tests).length;
  return (
    <p>
      Log read
      {jobs !== null ? `: ${plural(jobs, "failed job")}, ${plural(tests, "failing test")}` : ""}. The agent investigates next.
    </p>
  );
}

// ---------------------------------------------------------------- agent

/** owner/repo are the same on every call: leave them out of the compact view. */
function compactArgs(args: unknown): string {
  if (!args || typeof args !== "object") return "";
  return Object.entries(args as Record<string, unknown>)
    .filter(([key, value]) => key !== "owner" && key !== "repo" && value !== null && value !== undefined)
    .map(([key, value]) => `${key}=${typeof value === "string" ? value : JSON.stringify(value)}`)
    .join("  ");
}

function AgentStepContent({ event }: RowProps) {
  const args = compactArgs(event.payload.args);
  return (
    <p className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
      <span className="font-mono text-mono-sm font-medium">{str(event.payload.tool) ?? "tool"}</span>
      {args ? <span className="min-w-0 font-mono text-mono-sm text-ink-2 [overflow-wrap:anywhere]">{args}</span> : null}
    </p>
  );
}

function ToolResultContent({ event }: RowProps) {
  const p = event.payload;
  const payload = str(p.payload);
  const ok = p.ok !== false;
  return (
    <div className="flex flex-col gap-2">
      <p className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="font-mono text-mono-sm text-ink-2">{str(p.tool) ?? "tool"}</span>
        {p.cache_hit === true ? (
          <span className="rounded-sm border border-info-rule bg-info-bg px-1.5 text-legend font-semibold text-info uppercase">
            cached
          </span>
        ) : null}
        <span className={`min-w-0 [overflow-wrap:anywhere] ${ok ? "text-ink" : "text-warn"}`}>
          {ok ? "" : "Tool error: "}
          {str(p.summary) ?? ""}
        </span>
      </p>
      {payload ? (
        <details className="group rounded-sm border border-rule bg-sunken">
          <summary className="flex items-center gap-2 px-3 py-1.5 text-sm text-ink-2 select-none hover:text-ink [&::-webkit-details-marker]:hidden">
            <ChevronIcon />
            Payload
          </summary>
          <pre className="max-h-80 overflow-auto border-t border-rule px-3 py-2 font-mono text-mono-sm whitespace-pre-wrap text-ink [overflow-wrap:anywhere]">
            {payload}
          </pre>
        </details>
      ) : null}
    </div>
  );
}

function AgentDoneContent({ event }: RowProps) {
  const p = event.payload;
  const calls = typeof p.tool_calls === "number" ? ` (${plural(p.tool_calls, "tool call")})` : "";
  return (
    <p>
      {str(p.reason) ?? "The agent stopped gathering evidence."}
      <span className="text-ink-2">{calls}</span>
    </p>
  );
}

export function ClassificationBadge({ value }: { value: Classification }) {
  const display = CLASSIFICATION_DISPLAY[value];
  const tones: Record<typeof display.tone, string> = {
    fail: "border-fail-rule bg-fail-bg text-fail",
    warn: "border-warn-rule bg-warn-bg text-warn",
    env: "border-env-rule bg-env-bg text-env",
    info: "border-info-rule bg-info-bg text-info",
  };
  return (
    <span
      className={`inline-flex h-6 items-center gap-1.5 rounded-sm border px-2 text-sm font-medium whitespace-nowrap ${tones[display.tone]}`}
    >
      <StatusLamp tone={display.tone} />
      {display.label}
    </span>
  );
}

function isClassification(value: unknown): value is Classification {
  return typeof value === "string" && value in CLASSIFICATION_DISPLAY;
}

function DiagnosisContent({ event }: RowProps) {
  const p = event.payload;
  const tests = Array.isArray(p.tests) ? (p.tests as Record<string, unknown>[]) : [];
  if (tests.length === 0) {
    return <p className="text-ink-2">{str(p.error) ?? "The AI proposed no diagnosis."}</p>;
  }
  return (
    <div className="flex flex-col gap-1">
      <p className="text-sm text-ink-2">The AI proposes (the evidence rules decide next):</p>
      <ul className="flex flex-col gap-2">
        {tests.map((t, index) => (
          <li key={`${str(t.test_id)}-${index}`} className="flex flex-col gap-1">
            <span className="flex flex-wrap items-center gap-2">
              {isClassification(t.proposed_classification) ? (
                <ClassificationBadge value={t.proposed_classification} />
              ) : (
                <span className="text-sm text-ink-2">no classification</span>
              )}
              <span className="min-w-0 font-mono text-mono-sm break-words">
                <BreakableId value={str(t.test_id) ?? ""} />
              </span>
            </span>
            {str(t.explanation) ? <span className="text-sm text-ink-2">{str(t.explanation)}</span> : null}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function RuleCheckList({ checks }: { checks: RuleCheck[] }) {
  if (checks.length === 0) return null;
  return (
    <ul aria-label="Rule checks" className="flex flex-col gap-1 text-sm">
      {checks.map((check, index) => (
        <li key={`${check.rule}-${index}`} className="flex items-start gap-2">
          <span className={`mt-0.5 flex shrink-0 ${check.passed ? "text-pass" : "text-ink-3"}`}>
            {check.passed ? <CheckIcon /> : <CrossIcon />}
          </span>
          <span className="min-w-0 [overflow-wrap:anywhere]">
            <span className="sr-only">{check.passed ? "Yes: " : "No: "}</span>
            {ruleLabel(check.rule)}
            {check.detail ? <span className="text-ink-2"> — {check.detail}</span> : null}
          </span>
        </li>
      ))}
    </ul>
  );
}

function EvidenceCheckContent({ event }: RowProps) {
  const p = event.payload;
  const proposed = isClassification(p.proposed_classification) ? p.proposed_classification : null;
  const decided = isClassification(p.classification) ? p.classification : null;
  const checks = Array.isArray(p.rule_checks)
    ? (p.rule_checks as Record<string, unknown>[]).map((c) => ({
        rule: str(c.rule) ?? "rule",
        passed: c.passed === true,
        detail: str(c.detail) ?? "",
      }))
    : [];
  return (
    <div className="flex flex-col gap-2">
      <p className="font-mono text-mono-sm break-words">
        <BreakableId value={str(p.test_id) ?? ""} />
      </p>
      <p className="flex flex-wrap items-center gap-2 text-sm">
        {decided ? <ClassificationBadge value={decided} /> : null}
        {str(p.confidence) ? <span className="text-ink-2">{str(p.confidence)} confidence</span> : null}
        {proposed && proposed !== decided ? (
          <span className="text-ink-2">(the AI proposed {CLASSIFICATION_DISPLAY[proposed].label.toLowerCase()})</span>
        ) : null}
      </p>
      {str(p.adjusted_reason) ? (
        <p className="text-sm">{str(p.adjusted_reason)}</p>
      ) : null}
      <RuleCheckList checks={checks} />
    </div>
  );
}

function SummaryDraftContent({ event }: RowProps) {
  return <p className="whitespace-pre-wrap">{str(event.payload.text) ?? ""}</p>;
}

function ReportContent({ event }: RowProps) {
  const p = event.payload;
  const usage = p.usage && typeof p.usage === "object" ? (p.usage as Record<string, unknown>) : {};
  const n = (v: unknown) => (typeof v === "number" ? v : 0);
  const line = usageLine({
    llmCalls: n(usage.llm_calls),
    toolCalls: n(usage.tool_calls),
    inputTokens: n(usage.input_tokens),
    cachedInputTokens: n(usage.cached_input_tokens),
    outputTokens: n(usage.output_tokens),
    costUsd: typeof usage.estimated_cost_usd === "number" ? usage.estimated_cost_usd : null,
  });
  return (
    <div className="flex flex-col gap-2">
      <p className="whitespace-pre-wrap">{str(p.summary) ?? ""}</p>
      {p.budget_limited === true ? (
        <p className="text-sm text-warn">Budget limited: {str(p.budget_reason) ?? "the AI budget ran out."}</p>
      ) : null}
      <p className="font-mono text-mono-sm text-ink-2 tabular-nums">{line}</p>
    </div>
  );
}

function CacheHitContent({ event }: RowProps) {
  return <p>{cacheHitText(str(event.payload.cached_at))}</p>;
}

export function cacheHitText(cachedAt: string | null): string {
  const when = formatDateTime(cachedAt);
  return `Same run, nothing changed since ${when || "the last investigation"} — showing the previous result (no new AI cost).`;
}

function BudgetLimitedContent({ event }: RowProps) {
  return (
    <p>
      {str(event.payload.reason) ?? "The AI budget is used up."} The evidence rules still decide each test without
      the AI.
    </p>
  );
}

function ErrorContent({ event, context }: RowProps) {
  return (
    <div className="flex flex-col items-start gap-2">
      <p className="text-ink [overflow-wrap:anywhere]">{str(event.payload.message) ?? "The investigation failed."}</p>
      <RetryButton runUrl={context.runUrl} />
    </div>
  );
}

function MessageContent({ event }: RowProps) {
  return <p className="text-ink">{str(event.payload.message) ?? ""}</p>;
}

function GenericContent({ event }: RowProps) {
  return (
    <pre className="max-h-80 overflow-auto rounded-sm border border-rule bg-sunken px-3 py-2 font-mono text-mono-sm whitespace-pre-wrap text-ink [overflow-wrap:anywhere]">
      {JSON.stringify(event.payload, null, 2)}
    </pre>
  );
}

const ROWS: Record<string, RowSpec> = {
  started: { label: "Started", Content: StartedContent },
  run_summary: { label: "Run", Content: RunSummaryContent },
  failed_step: { label: "Failed step", tone: "fail", Content: FailedStepContent },
  log_excerpt: { label: "Log excerpt", Content: LogExcerptContent },
  ingest_done: { label: "Log read", Content: IngestDoneContent },
  cache_hit: { label: "From cache", tone: "info", Content: CacheHitContent },
  agent_step: { label: "Tool call", Content: AgentStepContent },
  tool_result: { label: "Result", Content: ToolResultContent },
  agent_done: { label: "Gathered", Content: AgentDoneContent },
  budget_limited: { label: "Budget limit", tone: "warn", Content: BudgetLimitedContent },
  diagnosis_proposed: { label: "Diagnosis", Content: DiagnosisContent },
  evidence_check: { label: "Evidence check", Content: EvidenceCheckContent },
  report_delta: { label: "Summary", Content: SummaryDraftContent },
  report: { label: "Report", Content: ReportContent },
  error: { label: "Error", tone: "fail", Content: ErrorContent },
  stopped: { label: "Stopped", tone: "info", Content: MessageContent },
  interrupted: { label: "Interrupted", tone: "warn", Content: MessageContent },
};

/** Any event type the UI does not know yet: show its type and the raw payload. */
function specFor(type: string): RowSpec {
  return ROWS[type] ?? { label: type.replaceAll("_", " "), Content: GenericContent };
}

export function eventLabel(type: string): string {
  return specFor(type).label;
}

// ---------------------------------------------------------------- rows

export function TimelineRow({ event, context }: RowProps) {
  const spec = specFor(event.type);
  const { tone, Content } = spec;
  const label = event.type === "tool_result" && event.payload.by === "verifier" ? "Verifier" : spec.label;
  const isError = event.type === "error";
  return (
    // Fixed grid: a head line (seq, type, time) and the content below it, spanning the
    // full width from the type column on. Every cell aligns to the top of the row.
    <li
      className={`grid grid-cols-[2.75rem_minmax(0,1fr)_auto] items-baseline gap-x-3 gap-y-2 border-t border-rule px-4 py-3 first:border-t-0 ${isError ? "bg-fail-bg" : ""}`}
    >
      <span className="font-mono text-mono-sm text-ink-3 tabular-nums">#{String(event.seq).padStart(2, "0")}</span>
      <span className={`legend inline-flex items-center gap-2 ${tone === "fail" ? "text-fail" : ""}`}>
        {tone ? <StatusLamp tone={tone} /> : null}
        {label}
      </span>
      <time dateTime={event.createdAt ?? undefined} className="text-right font-mono text-mono-sm text-ink-3 tabular-nums">
        {formatTime(event.createdAt)}
      </time>
      <div className="col-span-full min-w-0 sm:col-span-2 sm:col-start-2">
        <Content event={event} context={context} />
      </div>
    </li>
  );
}

export function TimelineSkeleton({ rows = 3 }: { rows?: number }) {
  return (
    <ol aria-hidden="true">
      {Array.from({ length: rows }, (_, i) => (
        <li
          key={i}
          className="grid grid-cols-[2.75rem_minmax(0,1fr)] gap-x-3 gap-y-2.5 border-t border-rule px-4 py-3.5 first:border-t-0"
        >
          <span className="h-3 w-7 rounded-sm bg-rule" />
          <span className="h-3 w-24 rounded-sm bg-rule" />
          <span className="col-span-full flex flex-col gap-2 sm:col-start-2">
            <span className="h-3 w-4/5 rounded-sm bg-rule" />
            <span className="h-3 w-1/2 rounded-sm bg-rule" />
          </span>
        </li>
      ))}
    </ol>
  );
}

// ---------------------------------------------------------------- retry

/** Starts a NEW investigation of the same run and opens it. */
function RetryButton({ runUrl }: { runUrl: string }) {
  const router = useRouter();
  const [isPending, startTransition] = useTransition();
  const [problem, setProblem] = useState<string | null>(null);

  const retry = () => {
    setProblem(null);
    startTransition(async () => {
      try {
        const created = await createInvestigation(runUrl);
        router.push(`/investigations/${created.id}`);
      } catch (error) {
        setProblem(error instanceof ApiError ? error.message : "Couldn't start a new investigation.");
      }
    });
  };

  return (
    <div className="flex flex-wrap items-center gap-3">
      <button type="button" onClick={retry} disabled={isPending} className={buttonSecondary}>
        <RetryIcon />
        {isPending ? "Starting…" : "Retry"}
      </button>
      {problem ? (
        <p role="alert" className="text-sm text-fail">
          {problem}
        </p>
      ) : null}
    </div>
  );
}
