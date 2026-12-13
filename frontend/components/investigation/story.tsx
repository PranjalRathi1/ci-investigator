"use client";

import { useId, useState, useTransition, type ReactNode } from "react";

import { DiffView, ValidationChecks } from "@/components/investigation/diff-view";
import {
  CheckIcon,
  ChevronIcon,
  ExternalLink,
  Notice,
  StatusLamp,
  buttonPrimary,
  buttonSecondary,
} from "@/components/primitives";
import { ApiError, approveAction, rejectAction, type InvestigationStatus } from "@/lib/api";
import type { ActionState, ApprovalView, FixView, Findings, InvestigationEvent } from "@/lib/events";
import {
  approvalText,
  codeArea,
  diagnosisProgress,
  patchText,
  PATCH_FILE,
  sizedFix,
  storyResult,
  storyStatus,
  whatHappened,
  whatWeDid,
  type StoryLink,
} from "@/lib/story";

/**
 * The default view of an investigation: a short story in plain words. No test ids, no SHAs, no rule names:
 * all of that is one click away under "Technical details". Every sentence comes from the events; none is
 * written by an extra AI call.
 */
export function Story({
  investigationId,
  status,
  events,
  findings,
  action,
}: {
  investigationId: string;
  status: InvestigationStatus;
  events: InvestigationEvent[];
  findings: Findings;
  action: ActionState;
}) {
  const line = storyStatus(status, findings, action);
  const progress = diagnosisProgress(events);
  const happened = whatHappened(findings.cards);
  const did = whatWeDid(events, findings.cards);
  const result = storyResult(findings, action);
  const suggested = action.phase === "suggested" && action.fix?.ok ? action.fix : null;
  const showProgress = !progress.finished;
  const current = events.length === 0 ? "Starting the investigation" : (progress.current?.now ?? null);
  // One polite announcement for screen readers: the step in progress, else the status.
  const announce = (progress.finished ? did.current : current) ?? line.title;

  return (
    <section aria-labelledby="story-status" className="flex flex-col gap-6 [&_p]:max-w-[65ch] [&_p]:text-pretty">
      <p aria-live="polite" className="sr-only">
        {announce}
      </p>
      <div>
        <h2 id="story-status" className="flex items-start gap-2.5 text-xl font-semibold tracking-[-0.01em]">
          <span className="mt-3 flex">
            <StatusLamp tone={line.tone} live={line.live} />
          </span>
          {line.title}
        </h2>
        {line.detail ? <p className="mt-1 pl-[1.125rem] text-ink-2 [overflow-wrap:anywhere]">{line.detail}</p> : null}
      </div>

      {showProgress ? (
        <StorySection title="Progress">
          <StepList done={progress.done.map((s) => ({ text: s.done, link: null }))} current={current} />
        </StorySection>
      ) : null}

      {happened.length > 0 ? (
        <StorySection title="What happened">
          <ul className="flex flex-col gap-4">
            {happened.map((item) => (
              <li key={item.key}>
                <p className="font-semibold">{item.name}</p>
                <p className="mt-1">
                  <span className="font-medium">What broke:</span> {item.whatBroke}
                </p>
                <p className="mt-0.5">
                  <span className="font-medium">What to do:</span> {item.whatToDo}
                </p>
                {item.exactly ? (
                  <p className="mt-0.5">
                    <span className="font-medium">Specifically:</span> {item.exactly}
                  </p>
                ) : null}
                {item.origin ? (
                  <p className="mt-0.5">
                    <span className="font-medium">Where it came from:</span> {item.origin}
                  </p>
                ) : null}
              </li>
            ))}
          </ul>
        </StorySection>
      ) : null}

      {did.done.length > 0 || did.current ? (
        <StorySection title="What we did">
          <StepList done={did.done} current={did.current} />
        </StorySection>
      ) : null}

      {suggested ? <ReadOnlyPatch fix={suggested} /> : null}

      {action.approval ? (
        <ApprovalCard key={action.approval.actionId} investigationId={investigationId} approval={action.approval} />
      ) : null}

      {result ? (
        <StorySection title="Result">
          <p className="text-md">{result.sentence}</p>
          {result.link ? (
            <p className="mt-1.5">
              <ExternalLink href={result.link.url}>{result.link.label}</ExternalLink>
            </p>
          ) : null}
        </StorySection>
      ) : null}
    </section>
  );
}

function StorySection({ title, children }: { title: string; children: ReactNode }) {
  const id = useId();
  return (
    <section aria-labelledby={id}>
      <h3 id={id} className="text-lg font-semibold">
        {title}
      </h3>
      <div className="mt-2">{children}</div>
    </section>
  );
}

/** Completed steps with a drawn check, then the current one with a live lamp. */
function StepList({ done, current }: { done: { text: string; link: StoryLink | null }[]; current: string | null }) {
  return (
    <ol className="flex flex-col gap-1.5">
      {done.map((step, index) => (
        <li key={`${index}-${step.text}`} className="flex items-start gap-2">
          <span className="mt-1 flex shrink-0 text-pass">
            <CheckIcon />
          </span>
          <span className="min-w-0 [overflow-wrap:anywhere]">
            <span className="sr-only">Done: </span>
            {step.text}
            {step.link ? (
              <>
                {" "}
                <ExternalLink href={step.link.url}>{step.link.label}</ExternalLink>
              </>
            ) : null}
          </span>
        </li>
      ))}
      {current ? (
        <li className="flex items-start gap-2 font-medium" aria-current="step">
          <span className="mt-2 flex w-3.5 shrink-0 justify-center">
            <StatusLamp tone="info" live />
          </span>
          <span className="min-w-0 [overflow-wrap:anywhere]">
            <span className="sr-only">Now: </span>
            {current.endsWith("…") ? current : `${current}…`}
          </span>
        </li>
      ) : null}
    </ol>
  );
}

/** Read-only repositories: the suggested patch, plainly labelled as not verified, with copy and download. */
function ReadOnlyPatch({ fix }: { fix: FixView }) {
  const [copied, setCopied] = useState<"copied" | "failed" | null>(null);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(patchText(fix.diff));
      setCopied("copied");
    } catch {
      setCopied("failed");
    }
  };
  const download = () => {
    const url = URL.createObjectURL(new Blob([patchText(fix.diff)], { type: "text/x-diff" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = PATCH_FILE;
    link.click();
    URL.revokeObjectURL(url);
  };
  return (
    <section aria-labelledby="suggested-fix" className="flex flex-col gap-3 rounded-sm border border-rule bg-panel px-4 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id="suggested-fix" className="text-lg font-semibold">
          Suggested fix
        </h3>
        <span className="inline-flex h-6 items-center gap-1.5 rounded-sm border border-info-rule bg-info-bg px-2 text-sm font-medium text-info">
          <StatusLamp tone="info" />
          Suggested, not verified by CI
        </span>
      </div>
      <p>
        I don&apos;t have write access to this repository, so I can&apos;t open a pull request or re-run its checks.
        Here&apos;s the fix I&apos;d suggest. It passes all safety checks but hasn&apos;t been tested by your CI yet.
        Apply it and let your CI confirm.
      </p>
      <p className="text-sm text-ink-2">
        {sizedFix(fix.diff).replace(/^a /, "A ")} in {codeArea(fix.files)}.
      </p>
      <DiffView diff={fix.diff} label="Suggested patch" />
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" onClick={copy} className={buttonSecondary}>
          Copy
        </button>
        <button type="button" onClick={download} className={buttonSecondary}>
          Download .patch
        </button>
        <span role="status" className="text-sm text-ink-2 empty:hidden">
          {copied === "copied" ? "Copied." : copied === "failed" ? "Couldn't copy: select the patch and copy it." : ""}
        </span>
      </div>
      <p className="text-sm text-ink-2">
        Apply with: <code className="rounded-sm bg-sunken px-1.5 py-0.5 text-mono-sm text-ink">git apply {PATCH_FILE}</code>
      </p>
      <SeeExactly label="See the safety checks">
        <ValidationChecks checks={fix.checks} />
      </SeeExactly>
    </section>
  );
}

/** A small disclosure for the exact, technical part of a plain block. Collapsed by default. */
function SeeExactly({ label, children }: { label: string; children: ReactNode }) {
  return (
    <details className="group">
      <summary className="inline-flex items-center gap-2 rounded-sm text-sm font-medium text-accent select-none hover:underline [&::-webkit-details-marker]:hidden">
        <ChevronIcon />
        {label}
      </summary>
      <div className="mt-2.5 flex flex-col gap-2.5">{children}</div>
    </details>
  );
}

/** The one thing the reader must act on: plain question and sentence first, the exact change behind a toggle. */
function ApprovalCard({ investigationId, approval }: { investigationId: string; approval: ApprovalView }) {
  const [isPending, startTransition] = useTransition();
  const [sent, setSent] = useState<"approve" | "reject" | null>(null);
  const [problem, setProblem] = useState<{ message: string; status: number | null } | null>(null);
  const [reason, setReason] = useState("");
  const reasonId = useId();
  const busy = isPending || sent !== null;
  const text = approvalText(approval);

  const decide = (decision: "approve" | "reject") => {
    setProblem(null);
    startTransition(async () => {
      try {
        if (decision === "approve") await approveAction(investigationId, approval.actionId);
        else await rejectAction(investigationId, approval.actionId, reason);
        setSent(decision);
      } catch (error) {
        setProblem(
          error instanceof ApiError
            ? { message: error.message, status: error.status }
            : { message: "Couldn't send your decision.", status: null },
        );
      }
    });
  };

  return (
    <section
      aria-labelledby="approval-question"
      className="flex flex-col gap-3 rounded-sm border border-warn-rule bg-warn-bg px-4 py-4"
    >
      <h3 id="approval-question" className="flex items-center gap-2.5 text-lg font-semibold">
        <StatusLamp tone="warn" />
        {text.question}
      </h3>
      <p>{text.sentence}</p>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" onClick={() => decide("approve")} disabled={busy} className={buttonPrimary}>
          {isPending && sent === null ? "Sending…" : sent === "approve" ? "Approved" : text.approveLabel}
        </button>
        <button type="button" onClick={() => decide("reject")} disabled={busy} className={buttonSecondary}>
          {sent === "reject" ? "Rejected" : "Reject"}
        </button>
      </div>
      <label htmlFor={reasonId} className="flex max-w-md flex-col gap-1 text-sm">
        <span className="text-ink-2">Reason if you reject (optional)</span>
        <input
          id={reasonId}
          type="text"
          value={reason}
          maxLength={500}
          onChange={(e) => setReason(e.target.value)}
          disabled={busy}
          className="h-8 rounded-sm border border-rule-strong bg-bg px-2 text-sm text-ink"
        />
      </label>
      {problem ? (
        <Notice tone={problem.status === 429 ? "warn" : "fail"} role="alert">
          {problem.status === 409 ? <span className="font-medium">Not applied: </span> : null}
          {problem.status === 429 ? <span className="font-medium">Limit reached: </span> : null}
          {problem.message}
        </Notice>
      ) : null}
      {approval.kind === "fix_pr" && approval.diff ? (
        <SeeExactly label="See the exact change">
          <DiffView diff={approval.diff} />
          <ValidationChecks checks={approval.checks} />
          {approval.rationale ? (
            <p className="text-sm">
              <span className="legend mr-2">Rationale</span>
              {approval.rationale}
            </p>
          ) : null}
          {approval.risks ? (
            <p className="text-sm">
              <span className="legend mr-2">Risks</span>
              {approval.risks}
            </p>
          ) : null}
          {approval.links.length > 0 ? (
            <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
              {approval.links.map((link) => (
                <li key={`${link.label}-${link.url}`}>
                  <ExternalLink href={link.url}>{link.label}</ExternalLink>
                </li>
              ))}
            </ul>
          ) : null}
        </SeeExactly>
      ) : null}
    </section>
  );
}
