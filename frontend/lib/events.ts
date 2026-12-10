/**
 * Investigation events as they arrive over SSE, and everything derived from them.
 * The backend sends every event as a default "message" with data = {seq, type, payload, created_at}.
 * New event types will be added by the agent; anything unknown is kept and shown generically.
 */

import type { InvestigationStatus } from "@/lib/api";

/** Event types after which the stream is closed. Extend this one set when new end states appear. */
export const TERMINAL_EVENT_TYPES: ReadonlySet<string> = new Set(["ingest_done", "error", "stopped", "interrupted"]);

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
  ingest_done: "completed",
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
  return status === "queued" || status === "running";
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

/** Everything the Findings panel shows. Later: diagnosis, evidence, approval. */
export interface Findings {
  failingTests: string[];
  failedSteps: FailedStepFinding[];
  failedJobsCount: number | null; // known once ingest_done arrives
  errorMessage: string | null;
  stoppedMessage: string | null;
}

export function deriveFindings(events: InvestigationEvent[]): Findings {
  const failingTests: string[] = [];
  const failedSteps: FailedStepFinding[] = [];
  let failedJobsCount: number | null = null;
  let errorMessage: string | null = null;
  let stoppedMessage: string | null = null;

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
    }
  }
  return { failingTests, failedSteps, failedJobsCount, errorMessage, stoppedMessage };
}

/** Link to a job log, opened at the failed step when its number is known. */
export function stepLogUrl(step: FailedStepFinding): string | null {
  if (!step.jobUrl) return null;
  return step.stepNumber ? `${step.jobUrl}#step:${step.stepNumber}:1` : step.jobUrl;
}
