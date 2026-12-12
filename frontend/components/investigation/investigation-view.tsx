"use client";

import { useEffect, useState, useTransition } from "react";

import { FindingsPanel } from "@/components/investigation/findings-panel";
import { InvestigationSkeleton, NotFoundState, UnreachableState } from "@/components/investigation/page-states";
import { RunHeader } from "@/components/investigation/run-header";
import {
  TimelineRow,
  TimelineSkeleton,
  cacheHitText,
  eventLabel,
  type RowContext,
} from "@/components/investigation/timeline";
import {
  useEventStream,
  useInvestigation,
  type Connection,
} from "@/components/investigation/use-investigation";
import { Notice, RetryIcon, buttonSecondary } from "@/components/primitives";
import { ApiError, resumeInvestigation, type Investigation } from "@/lib/api";
import {
  collapseSummaryDeltas,
  deriveAction,
  deriveFindings,
  deriveStatus,
  hasEnded,
  lastOfType,
  str,
  type InvestigationEvent,
} from "@/lib/events";

export function InvestigationView({ id }: { id: string }) {
  const { state, retry } = useInvestigation(id);
  // Start the stream together with the GET (no waterfall); stop it if the id turns out not to exist.
  const streamEnabled = state.kind === "loading" || state.kind === "ok";
  const { events, connection, reconnect } = useEventStream(id, streamEnabled);

  if (state.kind === "loading") return <InvestigationSkeleton />;
  if (state.kind === "not_found") return <NotFoundState id={id} />;
  if (state.kind === "unreachable") return <UnreachableState onRetry={retry} />;
  return (
    <InvestigationScreen
      investigation={state.investigation}
      events={events}
      connection={connection}
      onReconnect={reconnect}
    />
  );
}

function InvestigationScreen({
  investigation,
  events,
  connection,
  onReconnect,
}: {
  investigation: Investigation;
  events: InvestigationEvent[];
  connection: Connection;
  onReconnect: () => void;
}) {
  const status = deriveStatus(investigation.status, events);
  const findings = deriveFindings(events);
  const summary = lastOfType(events, "run_summary")?.payload ?? {};
  const action = deriveAction(events);
  const ended = hasEnded(events);
  const noEvents = events.length === 0;
  const slowStart = useAfterDelay(noEvents, SLOW_START_MS) && noEvents;
  const latest = events[events.length - 1];
  const rows = collapseSummaryDeltas(events);
  const context: RowContext = {
    runUrl: investigation.run_url,
    owner: investigation.owner,
    repo: investigation.repo,
  };

  return (
    <div className="flex flex-1 flex-col">
      <RunHeader
        investigationId={investigation.id}
        owner={investigation.owner}
        repo={investigation.repo}
        runId={investigation.run_id}
        runUrl={str(summary.html_url) ?? investigation.run_url}
        branch={str(summary.head_branch)}
        sha={str(summary.head_sha)}
        commitTitle={str(summary.commit_title)}
        mode={investigation.mode}
        status={status}
      />

      {/* Findings come first in the DOM and on small screens; on desktop they sit in a sticky right column. */}
      <div className="mx-auto grid w-full max-w-[80rem] items-start gap-6 px-4 py-6 sm:px-6 lg:grid-cols-[minmax(0,1fr)_24rem] lg:gap-8">
        <aside className="lg:sticky lg:top-6 lg:col-start-2 lg:row-start-1">
          <FindingsPanel investigationId={investigation.id} status={status} findings={findings} action={action} />
        </aside>

        <section aria-labelledby="timeline-heading" className="min-w-0 lg:col-start-1 lg:row-start-1">
          <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
            <h2 id="timeline-heading" className="text-lg font-semibold">
              Investigation timeline
            </h2>
            <p className="text-sm text-ink-2">Times in your local time zone</p>
          </div>

          {!ended && connection === "reconnecting" ? (
            <div className="mb-3">
              <Notice tone="info" live role="status">
                Reconnecting…
              </Notice>
            </div>
          ) : null}
          {!ended && connection === "failed" ? (
            <div className="mb-3">
              <Notice tone="warn" role="alert">
                <span className="flex flex-wrap items-center gap-3">
                  Live updates stopped: the server refused the event stream.
                  <button type="button" onClick={onReconnect} className={buttonSecondary}>
                    Reconnect
                  </button>
                </span>
              </Notice>
            </div>
          ) : null}

          {status === "interrupted" && ended ? (
            <div className="mb-3">
              <ResumeControl investigationId={investigation.id} onResumed={onReconnect} />
            </div>
          ) : null}

          {findings.cacheHit ? (
            <div className="mb-3">
              <Notice tone="info" role="status">
                {cacheHitText(findings.cacheHit.cachedAt)}
              </Notice>
            </div>
          ) : null}

          {slowStart ? (
            <div className="mb-3">
              <Notice tone="info" live role="status">
                Waiting for the first event. If the server was asleep (free hosting sleeps when idle), this can take up
                to a minute…
              </Notice>
            </div>
          ) : null}

          {/* Announces each new event to screen readers without re-reading the whole timeline. */}
          <p aria-live="polite" className="sr-only">
            {latest ? `Event ${latest.seq}: ${eventLabel(latest.type)}` : ""}
          </p>

          <div className="rounded-sm border border-rule">
            {noEvents ? (
              <div aria-busy="true">
                <p className="sr-only">Waiting for the first event…</p>
                <TimelineSkeleton />
              </div>
            ) : (
              <ol aria-label="Events">
                {rows.map((event) => (
                  <TimelineRow key={event.seq} event={event} context={context} />
                ))}
              </ol>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}

/** Resume: POST /resume continues the LangGraph thread from its last checkpoint; the stream is reopened. */
function ResumeControl({ investigationId, onResumed }: { investigationId: string; onResumed: () => void }) {
  const [isPending, startTransition] = useTransition();
  const [problem, setProblem] = useState<string | null>(null);
  const resume = () => {
    setProblem(null);
    startTransition(async () => {
      try {
        await resumeInvestigation(investigationId);
        onResumed();
      } catch (error) {
        setProblem(error instanceof ApiError ? error.message : "Couldn't resume the investigation.");
      }
    });
  };
  return (
    <Notice tone="warn" role="status">
      <span className="flex flex-wrap items-center gap-3">
        The server stopped before this investigation finished.
        <button type="button" onClick={resume} disabled={isPending} className={buttonSecondary}>
          <RetryIcon />
          {isPending ? "Resuming…" : "Resume from last checkpoint"}
        </button>
      </span>
      {problem ? (
        <span role="alert" className="mt-1 block text-fail">
          {problem}
        </span>
      ) : null}
    </Notice>
  );
}

const SLOW_START_MS = 3000;

/** True once `active` has stayed true for `ms`. */
function useAfterDelay(active: boolean, ms: number): boolean {
  const [elapsed, setElapsed] = useState(false);
  useEffect(() => {
    if (!active) return;
    const timer = setTimeout(() => setElapsed(true), ms);
    return () => clearTimeout(timer);
  }, [active, ms]);
  return elapsed;
}
