/** Thin client for the FastAPI backend. Every call returns data or throws an ApiError with a readable message. */

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

export type Mode = "read_only" | "actionable";

export type InvestigationStatus =
  | "queued"
  | "running"
  | "awaiting_approval"
  | "waiting_ci"
  | "completed"
  | "failed"
  | "stopped"
  | "interrupted";

export interface Investigation {
  id: string;
  run_url: string;
  owner: string;
  repo: string;
  run_id: number;
  mode: Mode;
  status: InvestigationStatus;
  error: string | null;
  created_at: string;
  updated_at: string;
}

export class ApiError extends Error {
  /** HTTP status, or null when the server could not be reached at all. */
  readonly status: number | null;

  constructor(message: string, status: number | null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

const UNREACHABLE = "Can't reach the investigation server. It may be waking up; try again in a moment.";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, { cache: "no-store", ...init });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(UNREACHABLE, null);
  }
  if (!response.ok) throw new ApiError(await errorMessage(response), response.status);
  return (await response.json()) as T;
}

/** FastAPI puts the reason in `detail`: a string for our errors, a list for validation errors. */
async function errorMessage(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      const first = body.detail[0] as { msg?: unknown };
      if (typeof first.msg === "string") return first.msg;
    }
  } catch {
    // not JSON: fall through
  }
  return `The server answered ${response.status} ${response.statusText}.`.trim();
}

export function getHealth(signal?: AbortSignal): Promise<{ ok: boolean }> {
  return request("/health", { signal });
}

export function createInvestigation(runUrl: string): Promise<Pick<Investigation, "id" | "mode" | "status">> {
  return request("/investigations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ run_url: runUrl }),
  });
}

export function getInvestigation(id: string, signal?: AbortSignal): Promise<Investigation> {
  return request(`/investigations/${encodeURIComponent(id)}`, { signal });
}

export function cancelInvestigation(id: string): Promise<{ id: string; status: "stopped"; message: string }> {
  return request(`/investigations/${encodeURIComponent(id)}/cancel`, { method: "POST" });
}

export function eventsUrl(id: string): string {
  return `${API_URL}/investigations/${encodeURIComponent(id)}/events`;
}

/** Approve the pending action: the investigation resumes and executes it. 409: stale or changed; 429: action caps. */
export function approveAction(id: string, actionId: string): Promise<{ status: "approved" }> {
  return request(`/investigations/${encodeURIComponent(id)}/actions/${encodeURIComponent(actionId)}/approve`, {
    method: "POST",
  });
}

/** Reject the pending action: nothing is executed and the investigation completes. */
export function rejectAction(id: string, actionId: string, reason?: string): Promise<{ status: "rejected" }> {
  return request(`/investigations/${encodeURIComponent(id)}/actions/${encodeURIComponent(actionId)}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason: reason?.trim() || null }),
  });
}

/** Continue an interrupted investigation from its last checkpoint. */
export function resumeInvestigation(id: string): Promise<{ status: "running" }> {
  return request(`/investigations/${encodeURIComponent(id)}/resume`, { method: "POST" });
}
