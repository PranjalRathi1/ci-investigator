import type { ReactNode } from "react";

import { BreakableId, ExternalLink, StatusLamp, StatusPill } from "@/components/primitives";
import type { InvestigationStatus } from "@/lib/api";
import { isLive, stepLogUrl, type Findings } from "@/lib/events";
import { STATUS_DISPLAY, plural, type Tone } from "@/lib/status";

/**
 * The right-hand Findings panel. It is a stack of sections separated by rules:
 * add a <FindingsSection> for each new kind of finding (diagnosis, evidence,
 * approval card) without touching the others.
 */
export function FindingsPanel({ status, findings }: { status: InvestigationStatus; findings: Findings }) {
  const headline = headlineFor(status, findings);
  const display = STATUS_DISPLAY[status];

  return (
    <section aria-labelledby="findings-heading" className="rounded-sm border border-rule bg-panel">
      <div className="flex items-center justify-between gap-3 border-b border-rule px-4 py-3">
        <h2 id="findings-heading" className="text-lg font-semibold">
          Findings
        </h2>
        <StatusPill tone={display.tone} live={isLive(status)}>
          {display.label}
        </StatusPill>
      </div>

      <div className="px-4 py-4" aria-live="polite">
        <p className="flex items-start gap-2.5 text-lg font-semibold">
          <span className="mt-2.5 flex">
            <StatusLamp tone={headline.tone} live={headline.live} />
          </span>
          {headline.title}
        </p>
        {headline.detail ? <p className="mt-1 pl-[1.125rem] text-sm text-ink-2">{headline.detail}</p> : null}
      </div>

      {findings.failingTests.length > 0 ? (
        <FindingsSection title="Failing tests" count={findings.failingTests.length}>
          <ul className="flex flex-col gap-1.5">
            {findings.failingTests.map((testId) => (
              <li key={testId} className="font-mono text-mono-sm break-words text-fail">
                <BreakableId value={testId} />
              </li>
            ))}
          </ul>
        </FindingsSection>
      ) : null}

      {findings.failedSteps.length > 0 ? (
        <FindingsSection title={findings.failedSteps.length === 1 ? "Failed step" : "Failed steps"}>
          <ul className="flex flex-col gap-2.5">
            {findings.failedSteps.map((step, index) => {
              const url = stepLogUrl(step);
              return (
                <li key={`${step.jobName}-${index}`} className="flex flex-col gap-0.5">
                  <span className="font-medium [overflow-wrap:anywhere]">
                    {step.stepName ?? "No failed step recorded"}
                  </span>
                  <span className="text-sm text-ink-2 [overflow-wrap:anywhere]">
                    {step.stepNumber ? `Step ${step.stepNumber} of job ` : "Job "}
                    {step.jobName}
                  </span>
                  {url ? (
                    <ExternalLink href={url} className="text-sm">
                      Job log
                    </ExternalLink>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </FindingsSection>
      ) : null}
    </section>
  );
}

export function FindingsSection({ title, count, children }: { title: string; count?: number; children: ReactNode }) {
  return (
    <div className="border-t border-rule px-4 py-4">
      <h3 className="legend flex items-baseline gap-2">
        {title}
        {count !== undefined ? <span className="font-mono tracking-normal tabular-nums">{count}</span> : null}
      </h3>
      <div className="mt-2.5">{children}</div>
    </div>
  );
}

interface Headline {
  title: string;
  detail: string | null;
  tone: Tone;
  live: boolean;
}

/** The one fact that must be readable in two seconds. */
function headlineFor(status: InvestigationStatus, findings: Findings): Headline {
  const firstStep = findings.failedSteps[0];
  // e.g. "Run tests · job test (3.13)"
  const where = firstStep ? [firstStep.stepName, `job ${firstStep.jobName}`].filter(Boolean).join(" · ") : null;

  if (findings.errorMessage) {
    return { title: "The investigation failed", detail: findings.errorMessage, tone: "fail", live: false };
  }
  if (findings.failingTests.length > 0) {
    return {
      title: `${plural(findings.failingTests.length, "failing test")}`,
      detail: where,
      tone: "fail",
      live: false,
    };
  }
  if (status === "stopped") {
    return { title: "Stopped", detail: "The investigation was stopped before it finished.", tone: "info", live: false };
  }
  if (status === "interrupted") {
    return {
      title: "Interrupted",
      detail: findings.stoppedMessage ?? "The server stopped before the investigation finished.",
      tone: "warn",
      live: false,
    };
  }
  if (status === "completed" && firstStep) {
    return {
      title: `Failed at ${firstStep.stepName ?? "an unnamed step"}`,
      detail: `No failing tests were reported in ${firstStep.jobName}; the step failed outside the test run.`,
      tone: "fail",
      live: false,
    };
  }
  if (status === "completed" && findings.failedJobsCount === 0) {
    return { title: "No failed jobs in this run", detail: "The latest attempt has no failed job.", tone: "info", live: false };
  }
  if (firstStep) {
    return { title: `Failed at ${firstStep.stepName ?? "an unnamed step"}`, detail: "Reading the log…", tone: "fail", live: false };
  }
  return { title: "Investigating…", detail: "Findings appear here as the evidence comes in.", tone: "info", live: true };
}
