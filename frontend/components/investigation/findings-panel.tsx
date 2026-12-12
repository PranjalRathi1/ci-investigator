"use client";

import { useState, useSyncExternalStore, type ReactNode } from "react";

import { ActionSection } from "@/components/investigation/action-section";
import { ClassificationBadge, RuleCheckList } from "@/components/investigation/timeline";
import { BreakableId, ChevronGlyph, ChevronIcon, ExternalLink } from "@/components/primitives";
import {
  CLASSIFICATION_DISPLAY,
  actionText,
  groupRuleChecks,
  stepLogUrl,
  usageLine,
  type ActionState,
  type Classification,
  type FindingCard,
  type Findings,
} from "@/lib/events";
import { plural } from "@/lib/status";

/**
 * The technical findings (under "Technical details"): the run's ids, the AI summary with its usage and
 * notes, one card per failing test as the evidence rules decided it, the failed steps, and the technical
 * Action section. A stack of sections separated by rules. The plain story above says the same in words.
 */
export function FindingsPanel({
  findings,
  action,
  run,
}: {
  findings: Findings;
  action: ActionState;
  run: RunFacts;
}) {
  return (
    <section aria-labelledby="findings-heading" className="rounded-sm border border-rule bg-panel">
      <div className="px-4 py-3">
        <h3 id="findings-heading" className="text-lg font-semibold">
          Findings
        </h3>
        <p className="mt-0.5 text-sm text-ink-2">{headlineFor(findings)}</p>
      </div>

      <FindingsSection title="Run">
        <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
          <dt className="legend self-center">Run</dt>
          <dd>
            <ExternalLink href={run.runUrl} className="font-mono text-mono-sm tabular-nums">
              {String(run.runId)}
            </ExternalLink>
          </dd>
          {run.sha ? (
            <>
              <dt className="legend self-center">Commit</dt>
              <dd className="min-w-0 [overflow-wrap:anywhere]">
                <ExternalLink href={`https://github.com/${run.owner}/${run.repo}/commit/${run.sha}`} className="font-mono text-mono-sm">
                  {run.sha.slice(0, 7)}
                </ExternalLink>
                {run.commitTitle ? <span className="text-ink-2"> {run.commitTitle}</span> : null}
              </dd>
            </>
          ) : null}
        </dl>
      </FindingsSection>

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
          {findings.report && findings.report.notes.length > 0 ? (
            <details className="group mt-2 rounded-sm border border-rule">
              <summary className="flex items-center gap-2 px-3 py-1.5 text-sm text-ink-2 select-none hover:text-ink [&::-webkit-details-marker]:hidden">
                <ChevronIcon />
                Notes ({findings.report.notes.length})
              </summary>
              <ul className="flex list-disc flex-col gap-1 border-t border-rule py-2 pr-3 pl-8 text-sm marker:text-ink-3">
                {findings.report.notes.map((note, index) => (
                  <li key={index} className="[overflow-wrap:anywhere]">
                    {note}
                  </li>
                ))}
              </ul>
            </details>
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
                  <span className="font-medium [overflow-wrap:anywhere]">{step.stepName ?? "No failed step recorded"}</span>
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

      <ActionSection action={action} />
    </section>
  );
}

export interface RunFacts {
  owner: string;
  repo: string;
  runId: number;
  runUrl: string;
  sha: string | null;
  commitTitle: string | null;
}

const OPEN_KEY = "ci-investigator:technical-details";
const OPEN_EVENT = "ci-investigator:technical-details";

/** The reader's choice, per browser. Storage can be unavailable (private mode, blocked): then it's collapsed. */
export function readOpen(): boolean {
  try {
    return window.localStorage.getItem(OPEN_KEY) === "open";
  } catch {
    return false;
  }
}

export function writeOpen(open: boolean): void {
  try {
    window.localStorage.setItem(OPEN_KEY, open ? "open" : "closed");
  } catch {
    // not remembered; the toggle still works for this page
  }
  window.dispatchEvent(new Event(OPEN_EVENT));
}

function subscribeOpen(onChange: () => void): () => void {
  window.addEventListener("storage", onChange);
  window.addEventListener(OPEN_EVENT, onChange);
  return () => {
    window.removeEventListener("storage", onChange);
    window.removeEventListener(OPEN_EVENT, onChange);
  };
}

/**
 * "Technical details": COLLAPSED BY DEFAULT on every screen size. Opening or closing it is remembered in
 * localStorage, so a reader who wants the details sees them next time. The content is always in the page
 * (a native <details>), so find-in-page and screen readers still reach it.
 */
export function TechnicalDetails({ children }: { children: ReactNode }) {
  const stored = useSyncExternalStore(subscribeOpen, readOpen, () => false);
  const [local, setLocal] = useState<boolean | null>(null); // when storage can't be written
  const open = local ?? stored;
  return (
    <details
      open={open}
      onToggle={(event) => {
        const next = event.currentTarget.open;
        if (next === open) return;
        writeOpen(next);
        setLocal(readOpen() === next ? null : next);
      }}
      className="group/tech"
    >
      <summary className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 rounded-sm py-1 select-none [&::-webkit-details-marker]:hidden">
        <span className="inline-flex items-center gap-2 text-md font-semibold text-ink group-hover/tech:text-accent">
          <span className="flex transition-transform duration-150 group-open/tech:rotate-90">
            <ChevronGlyph />
          </span>
          Technical details
        </span>
        <span className="basis-full pl-5 text-sm text-ink-2 sm:basis-auto sm:pl-0">
          badges, confidence, rule checks, evidence and the full timeline
        </span>
      </summary>
      <div className="mt-4">{children}</div>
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
              <span className="font-medium text-ink">{label(alt.classification)}</span>:{" "}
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

/** One technical line: how many failing tests of each class (the plain status is in the story above). */
function headlineFor(findings: Findings): string {
  if (findings.cards.length > 0) {
    const counts = new Map<Classification, number>();
    for (const card of findings.cards) counts.set(card.classification, (counts.get(card.classification) ?? 0) + 1);
    const order: Classification[] = ["regression", "flaky", "suspected_flaky", "environment", "insufficient_evidence"];
    return order
      .filter((c) => counts.has(c))
      .map((c) => `${counts.get(c)} ${label(c)}`)
      .join(" · ");
  }
  if (findings.failingTests.length > 0) return `${plural(findings.failingTests.length, "failing test")}; checking the evidence…`;
  if (findings.failedJobsCount === 0) return "No failed jobs in this run.";
  return "Findings appear here as the evidence comes in.";
}
