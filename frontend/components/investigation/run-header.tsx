"use client";

import { useState, useTransition, type ReactNode } from "react";

import { ExternalLink, StatusPill, StopIcon, buttonSecondary } from "@/components/primitives";
import { ApiError, cancelInvestigation, type InvestigationStatus, type Mode } from "@/lib/api";
import { isLive, isStoppable } from "@/lib/events";
import { STATUS_DISPLAY } from "@/lib/status";

export interface RunHeaderProps {
  investigationId: string;
  owner: string;
  repo: string;
  runId: number;
  runUrl: string;
  branch: string | null;
  sha: string | null;
  commitTitle: string | null;
  mode: Mode;
  status: InvestigationStatus;
}

export function RunHeader(props: RunHeaderProps) {
  const { owner, repo, runId, runUrl, branch, sha, commitTitle, mode, status } = props;
  const display = STATUS_DISPLAY[status];

  return (
    <div className="border-b border-rule bg-panel">
      <div className="mx-auto flex max-w-[80rem] flex-col gap-3 px-4 py-4 sm:px-6 lg:flex-row lg:items-start lg:justify-between lg:gap-8">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold tracking-[-0.015em] [overflow-wrap:anywhere]">
            {commitTitle ?? `Run ${runId}`}
          </h1>
          <dl className="mt-2 flex flex-wrap items-baseline gap-x-6 gap-y-1.5 text-sm">
            <Field label="Repository">
              <span className="font-mono text-mono-sm">{`${owner}/${repo}`}</span>
            </Field>
            {branch ? (
              <Field label="Branch">
                <span className="font-mono text-mono-sm">{branch}</span>
              </Field>
            ) : null}
            {sha ? (
              <Field label="Commit">
                <ExternalLink href={`https://github.com/${owner}/${repo}/commit/${sha}`} className="font-mono text-mono-sm">
                  {sha.slice(0, 7)}
                </ExternalLink>
              </Field>
            ) : null}
            <Field label="Run">
              <ExternalLink href={runUrl} className="font-mono text-mono-sm tabular-nums">
                {String(runId)}
              </ExternalLink>
            </Field>
          </dl>
        </div>

        <div className="flex shrink-0 flex-wrap items-start gap-2">
          {/* A flat label, not an outlined box: only real controls get a border. */}
          <span className="inline-flex h-8 items-center rounded-sm bg-sunken px-2.5 text-sm text-ink-2">
            {mode === "actionable" ? "Actions enabled" : "Read-only"}
          </span>
          <StatusPill tone={display.tone} live={isLive(status)}>
            {display.label}
          </StatusPill>
          {isStoppable(status) ? <StopControl investigationId={props.investigationId} /> : null}
        </div>
      </div>
    </div>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-baseline gap-2">
      <dt className="legend">{label}</dt>
      <dd className="min-w-0">{children}</dd>
    </div>
  );
}

/** Stop: POST /cancel. The "stopped" event then arrives over SSE and updates the status. */
function StopControl({ investigationId }: { investigationId: string }) {
  const [isPending, startTransition] = useTransition();
  const [result, setResult] = useState<string | null>(null);

  const stop = () => {
    setResult(null);
    startTransition(async () => {
      try {
        const response = await cancelInvestigation(investigationId);
        setResult(response.message);
      } catch (error) {
        setResult(error instanceof ApiError ? error.message : "Couldn't stop the investigation.");
      }
    });
  };

  return (
    <div className="flex flex-col items-start gap-1 lg:items-end">
      <button type="button" onClick={stop} disabled={isPending} className={buttonSecondary}>
        <StopIcon />
        {isPending ? "Stopping…" : "Stop"}
      </button>
      <p role="status" className="text-sm text-ink-2 empty:hidden">
        {result}
      </p>
    </div>
  );
}
