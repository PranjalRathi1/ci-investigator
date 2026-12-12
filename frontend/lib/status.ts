import type { InvestigationStatus } from "@/lib/api";

/** Status colours carry meaning only: fail = red, pass = green, warn = amber, info = grey,
 * env = grey-blue (an environment/setup failure, not the code). */
export type Tone = "fail" | "pass" | "warn" | "info" | "env";

export const STATUS_DISPLAY: Record<InvestigationStatus, { label: string; tone: Tone }> = {
  queued: { label: "Queued", tone: "info" },
  running: { label: "Investigating", tone: "info" },
  awaiting_approval: { label: "Needs your approval", tone: "warn" },
  waiting_ci: { label: "Waiting for CI", tone: "info" },
  completed: { label: "Completed", tone: "info" },
  failed: { label: "Investigation failed", tone: "fail" },
  stopped: { label: "Stopped", tone: "info" },
  interrupted: { label: "Interrupted", tone: "warn" },
};

export function formatTime(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

export function formatDateTime(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function plural(count: number, one: string, many = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}
