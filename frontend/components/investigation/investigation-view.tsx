"use client";

import { useEffect, useState, useTransition } from "react";

import { FindingsPanel, TechnicalDetails } from "@/components/investigation/findings-panel";
import { InvestigationSkeleton, NotFoundState, UnreachableState } from "@/components/investigation/page-states";
import { RunHeader } from "@/components/investigation/run-header";
import { Story } from "@/components/investigation/story";
import { TimelineRow, TimelineSkeleton, cacheHitText, type RowContext } from "@/components/investigation/timeline";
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

/** The whole page for one investigation, from its events (exported for the render tests). */
export function InvestigationScreen({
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
  const rows = collapseSummaryDeltas(events);
  const runUrl = str(summary.html_url) ?? investigation.run_url;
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
        runUrl={runUrl}
        branch={str(summary.head_branch)}
        commitTitle={str(summary.commit_title)}
        mode={investigation.mode}
        status={status}
      />

      <div className="mx-auto flex w-full max-w-[80rem] flex-col gap-8 px-4 py-6 sm:px-6 lg:py-8">
        {/* The plain story: a reading column. */}
        <div className="flex max-w-[40rem] flex-col gap-3">
          {!ended && connection === "reconnecting" ? (
            <Notice tone="info" live role="status">
              Reconnecting…
            </Notice>
          ) : null}
          {!ended && connection === "failed" ? (
            <Notice tone="warn" role="alert">
              <span className="flex flex-wrap items-center gap-3">
                Live updates stopped: the server refused the event stream.
                <button type="button" onClick={onReconnect} className={buttonSecondary}>
                  Reconnect
                </button>
              </span>
            </Notice>
          ) : null}
          {/* "interrupted" is only ever written once no live process holds the investigation's lease (its heartbeat
              is over 60 s old, or its own process released it while shutting down), so Resume is only offered then.
              The server checks again: 409 "still running elsewhere" while another process's heartbeat is alive. */}
          {status === "interrupted" && ended ? (
            <ResumeControl investigationId={investigation.id} onResumed={onReconnect} />
          ) : null}
          {findings.cacheHit ? (
            <Notice tone="info" role="status">
              {cacheHitText(findings.cacheHit.cachedAt)}
            </Notice>
          ) : null}
          {slowStart ? (
            <Notice tone="info" live role="status">
              Waiting for the first event. If the server was asleep (free hosting sleeps when idle), this can take up
              to a minute…
            </Notice>
          ) : null}

          <Story
            investigationId={investigation.id}
            status={status}
            events={events}
            findings={findings}
            action={action}
          />
        </div>

        <div className="border-t border-rule pt-5">
          <TechnicalDetails>
            {/* Findings first in the DOM and on small screens; on desktop they sit in a sticky right column. */}
            <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,1fr)_24rem] lg:gap-8">
              <aside className="lg:sticky lg:top-6 lg:col-start-2 lg:row-start-1 lg:max-h-[calc(100dvh-3rem)] lg:overflow-y-auto lg:overscroll-contain">
                <FindingsPanel
                  findings={findings}
                  action={action}
                  run={{
                    owner: investigation.owner,
                    repo: investigation.repo,
                    runId: investigation.run_id,
                    runUrl,
                    sha: str(summary.head_sha),
                    commitTitle: str(summary.commit_title),
                  }}
                />
              </aside>

              <section aria-labelledby="timeline-heading" className="min-w-0 lg:col-start-1 lg:row-start-1">
                <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
                  <h3 id="timeline-heading" className="text-lg font-semibold">
                    Investigation timeline
                  </h3>
                  <p className="text-sm text-ink-2">Times in your local time zone</p>
                </div>
                <div className="rounded-sm border border-rule">
                  {noEvents ? (
                    <div aria-busy="true">
                      <p className="sr-only">Waiting for the first event…</p>
                      <TimelineSkeleton />
                    </div>
                  ) : (
                    <ol aria-label="Events">
                      {rows.map((event, index) => (
                        <TimelineRow key={event.seq} event={event} context={context} number={index + 1} />
                      ))}
                    </ol>
                  )}
                </div>
              </section>
            </div>
          </TechnicalDetails>
        </div>
      </div>
    </div>
  );
}

/** Resume: POST /resume continues the LangGraph thread from its last checkpoint; the stream is reopened.
 * The button stays disabled from the click until this control goes away (the stream's "resumed" event ends the
 * interrupted state), not just while the request is in flight, so a resume can't be sent twice. */
export function ResumeControl({
  investigationId,
  onResumed,
  initiallyResuming = false,
}: {
  investigationId: string;
  onResumed: () => void;
  /** for the render tests: the state after a click */
  initiallyResuming?: boolean;
}) {
  const [isPending, startTransition] = useTransition();
  const [resumed, setResumed] = useState(initiallyResuming);
  const [problem, setProblem] = useState<string | null>(null);
  const resuming = isPending || resumed;
  const resume = () => {
    if (resuming) return;
    setProblem(null);
    setResumed(true);
    startTransition(async () => {
      try {
        await resumeInvestigation(investigationId);
        onResumed();
      } catch (error) {
        setResumed(false);
        setProblem(error instanceof ApiError ? error.message : "Couldn't resume the investigation.");
      }
    });
  };
  return (
    <Notice tone="warn" role="status">
      <span className="flex flex-wrap items-center gap-3">
        The server stopped before this investigation finished.
        <button type="button" onClick={resume} disabled={resuming} aria-busy={resuming} className={buttonSecondary}>
          <RetryIcon />
          {resuming ? "Resuming…" : "Resume from last checkpoint"}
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
