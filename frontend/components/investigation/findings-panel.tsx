"use client";

import { useState, useSyncExternalStore, type ReactNode } from "react";

import { ActionSection } from "@/components/investigation/action-section";
import { ClassificationBadge, RuleCheckList } from "@/components/investigation/timeline";
import { BreakableId, ChevronIcon, ExternalLink, StatusLamp, StatusPill } from "@/components/primitives";
import type { InvestigationStatus } from "@/lib/api";
import {
  CLASSIFICATION_DISPLAY,
  actionText,
  groupRuleChecks,
  humanTestName,
  isLive,
  outcomeDisplay,
  stepLogUrl,
  usageLine,
  type ActionState,
  type Classification,
  type FindingCard,
  type Findings,
} from "@/lib/events";
import { STATUS_DISPLAY, plural, type Tone } from "@/lib/status";

/**
 * The right-hand Findings panel. It is a stack of sections separated by rules:
 * add a <FindingsSection> for each new kind of finding (diagnosis, evidence,
 * approval card) without touching the others.
 */
export function FindingsPanel({
  investigationId,
  status,
  findings,
  action,
}: {
  investigationId: string;
  status: InvestigationStatus;
  findings: Findings;
  action: ActionState;
}) {
  const headline = headlineFor(status, findings, action);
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

      <PlainTerms cards={findings.cards} outcome={findings.plainOutcome} />

      <div className="px-4 py-4" aria-live="polite">
        <p className="flex items-start gap-2.5 text-lg font-semibold">
          <span className="mt-2.5 flex">
            <StatusLamp tone={headline.tone} live={headline.live} />
          </span>
          {headline.title}
        </p>
        {headline.detail ? <p className="mt-1 pl-[1.125rem] text-sm text-ink-2">{headline.detail}</p> : null}
      </div>

      <ActionSection investigationId={investigationId} action={action} />

      <TechnicalDetails>
        {findings.report || findings.summaryDraft ? (
          <FindingsSection title="Summary">
            <p className="whitespace-pre-wrap">{findings.report?.summary || findings.summaryDraft}</p>
            {findings.report?.budgetLimited ? (
              <p className="mt-2 text-sm text-warn">
                Budget limited: {findings.report.budgetReason ?? "the AI budget ran out."}
              </p>
            ) : null}
            {findings.report ? (
              <p className="mt-2 font-mono text-mono-sm text-ink-2 tabular-nums">
                {usageLine(findings.report.usage)}
                {findings.cacheHit ? " (cached result)" : ""}
              </p>
            ) : null}
          </FindingsSection>
        ) : null}

        {findings.cards.map((card) => (
          <FindingCardSection
            key={card.testId}
            card={card}
            watchedInFixPr={action.proposal?.kind === "fix_pr" && action.proposal.knownFlaky.includes(card.testId)}
          />
        ))}

        {findings.cards.length === 0 && findings.failingTests.length > 0 ? (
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
      </TechnicalDetails>
    </section>
  );
}

/**
 * "In simple terms": one calm paragraph per failing test (what broke, what to do) and, once CI has
 * verified an action, one sentence about the outcome. No badges, no ids, no jargon.
 */
function PlainTerms({ cards, outcome }: { cards: FindingCard[]; outcome: string | null }) {
  const explained = cards.filter((card) => card.plain);
  if (explained.length === 0) return null;
  return (
    <section aria-labelledby="plain-heading" className="border-b border-rule px-4 py-4">
      <h3 id="plain-heading" className="legend">
        In simple terms
      </h3>
      <div className="mt-2.5 flex flex-col gap-3">
        {explained.map((card) => (
          <div key={card.testId}>
            {explained.length > 1 ? <p className="text-sm text-ink-2">{humanTestName(card.testId)}</p> : null}
            <p>
              <span className="font-medium">What broke:</span> {card.plain?.whatBroke}{" "}
              <span className="font-medium">What to do:</span> {card.plain?.whatToDo}
            </p>
          </div>
        ))}
        {outcome ? (
          <p>
            <span className="font-medium">Result:</span> {outcome}
          </p>
        ) : null}
      </div>
    </section>
  );
}

const DESKTOP = "(min-width: 64rem)"; // Tailwind's lg: where the panel sits next to the timeline

function subscribeDesktop(onChange: () => void): () => void {
  const query = window.matchMedia(DESKTOP);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

/** The technical sections: expanded on desktop, collapsed on mobile (until the reader opens them). */
function TechnicalDetails({ children }: { children: ReactNode }) {
  const desktop = useSyncExternalStore(subscribeDesktop, () => window.matchMedia(DESKTOP).matches, () => true);
  const [chosen, setChosen] = useState<boolean | null>(null);
  const open = chosen ?? desktop;
  return (
    <details
      open={open}
      onToggle={(event) => {
        const next = event.currentTarget.open;
        if (next !== open) setChosen(next);
      }}
      className="group border-t border-rule"
    >
      <summary className="flex items-center gap-2 px-4 py-3 text-sm font-medium text-ink-2 select-none hover:text-ink [&::-webkit-details-marker]:hidden">
        <ChevronIcon />
        Technical details
      </summary>
      {children}
    </details>
  );
}

/** One failing test as the evidence rules decided it. */
function FindingCardSection({ card, watchedInFixPr }: { card: FindingCard; watchedInFixPr: boolean }) {
  const lines = card.lines ? `:${card.lines.start}${card.lines.end !== card.lines.start ? `-${card.lines.end}` : ""}` : "";
  return (
    <div className="border-t border-rule px-4 py-4">
      <p className="font-mono text-mono-sm break-words">
        <BreakableId value={card.testId} />
      </p>
      <p className="mt-2 flex flex-wrap items-center gap-2 text-sm">
        <ClassificationBadge value={card.classification} />
        {card.confidence ? <span className="text-ink-2">{card.confidence} confidence</span> : null}
      </p>
      {card.explanation ? <p className="mt-2 text-sm">{card.explanation}</p> : null}
      {card.alternatives.length > 0 ? (
        <p className="mt-1.5 text-sm text-ink-2">
          Also considered:{" "}
          {card.alternatives.map((alt, index) => (
            <span key={alt.classification}>
              {index > 0 ? "; " : null}
              <span className="font-medium text-ink">{label(alt.classification)}</span> —{" "}
              {alt.whyRejected.replace(/[.\s]+$/, "")}
            </span>
          ))}
          .
        </p>
      ) : null}
      {card.adjustedReason ? (
        <p className="mt-2 text-sm">
          {/* the backend writes the whole sentence: "Adjusted by evidence rules because …" */}
          {card.adjustedReason}
          {card.proposed ? <span className="text-ink-2"> The AI proposed {label(card.proposed)}.</span> : null}
        </p>
      ) : null}
      {card.commitSha || card.file ? (
        <dl className="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
          {card.commitSha ? (
            <>
              <dt className="legend self-center">Commit</dt>
              <dd className="font-mono text-mono-sm">
                {card.commitUrl ? (
                  <ExternalLink href={card.commitUrl}>{card.commitSha.slice(0, 7)}</ExternalLink>
                ) : (
                  card.commitSha.slice(0, 7)
                )}
              </dd>
            </>
          ) : null}
          {card.file ? (
            <>
              <dt className="legend self-center">File</dt>
              <dd className="min-w-0 font-mono text-mono-sm break-words">
                {card.fileUrl ? (
                  <ExternalLink href={card.fileUrl}>
                    <span>
                      <BreakableId value={card.file} />
                      {lines}
                    </span>
                  </ExternalLink>
                ) : (
                  <>
                    <BreakableId value={card.file} />
                    {lines}
                  </>
                )}
              </dd>
            </>
          ) : null}
        </dl>
      ) : null}
      {card.ruleChecks.length > 0 ? <CardRuleChecks card={card} /> : null}
      {card.action ? (
        <p className="mt-3 text-sm">
          <span className="legend mr-2">Action</span>
          {watchedInFixPr
            ? "Known flaky: watched in the fix PR's CI, so no separate re-run (a regression in the same run needs the fix)."
            : actionText(card.action)}
        </p>
      ) : null}
    </div>
  );
}

/** The checks behind the final class, shown; every other class's checks behind "Why not the others?". */
function CardRuleChecks({ card }: { card: FindingCard }) {
  const { family, primary, others } = groupRuleChecks(card);
  const decidedBy = family === null ? null : card.classification === "insufficient_evidence" ? "the AI's proposal" : null;
  return (
    <div className="mt-3">
      <h4 className="legend">
        {family === null ? "Rule checks" : `${familyLabel(family)} rules`}
        {decidedBy ? <span className="font-normal normal-case"> ({decidedBy})</span> : null}
      </h4>
      <div className="mt-1.5">
        <RuleCheckList checks={primary} />
      </div>
      {others.length > 0 ? (
        <details className="group mt-2 rounded-sm border border-rule">
          <summary className="flex items-center gap-2 px-3 py-1.5 text-sm text-ink-2 select-none hover:text-ink [&::-webkit-details-marker]:hidden">
            <ChevronIcon />
            Why not the others?
          </summary>
          <div className="flex flex-col gap-3 border-t border-rule px-3 py-2.5">
            {others.map((group) => (
              <div key={group.family}>
                <h5 className="legend">{familyLabel(group.family)} rules</h5>
                <div className="mt-1">
                  <RuleCheckList checks={group.checks} />
                </div>
              </div>
            ))}
          </div>
        </details>
      ) : null}
    </div>
  );
}

function familyLabel(family: string): string {
  return family.charAt(0).toUpperCase() + family.slice(1).replaceAll("_", " ");
}

function label(value: Classification): string {
  return CLASSIFICATION_DISPLAY[value].label.toLowerCase();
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
function headlineFor(status: InvestigationStatus, findings: Findings, action: ActionState): Headline {
  const firstStep = findings.failedSteps[0];
  // e.g. "Run tests · job test (3.13)"
  const where = firstStep ? [firstStep.stepName, `job ${firstStep.jobName}`].filter(Boolean).join(" · ") : null;

  if (findings.errorMessage) {
    return { title: "The investigation failed", detail: findings.errorMessage, tone: "fail", live: false };
  }
  if (findings.cards.length > 0) {
    const counts = new Map<Classification, number>();
    for (const card of findings.cards) counts.set(card.classification, (counts.get(card.classification) ?? 0) + 1);
    const order: Classification[] = ["regression", "flaky", "suspected_flaky", "environment", "insufficient_evidence"];
    const present = order.filter((c) => counts.has(c));
    const title = present.map((c) => `${counts.get(c)} ${label(c)}`).join(" · ");
    const top = present[0];
    let detail: string | null = findings.report ? null : "Checking the evidence…";
    let live = !findings.report;
    if (status === "awaiting_approval") detail = "Your approval is needed: see Action below.";
    else if (status === "waiting_ci") [detail, live] = ["Waiting for CI to verify the action…", true];
    else if (action.outcome && action.outcome.outcome !== "no_action") detail = outcomeDisplay(action.outcome.outcome).title;
    else if (findings.report && action.phase === "preparing") [detail, live] = ["Preparing the action…", true];
    return { title, detail, tone: CLASSIFICATION_DISPLAY[top].tone, live };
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
