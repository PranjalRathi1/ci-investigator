"use client";

import { useState, useTransition, type ReactNode } from "react";

import { DiffView, ValidationChecks } from "@/components/investigation/diff-view";
import { BreakableId, ExternalLink, Notice, StatusLamp, buttonPrimary, buttonSecondary } from "@/components/primitives";
import { ApiError, approveAction, rejectAction } from "@/lib/api";
import {
  outcomeDisplay,
  type ActionKind,
  type ActionState,
  type ApprovalView,
  type CiStatusView,
  type FixView,
  type HandoverView,
  type Link,
  type VerificationView,
} from "@/lib/events";
import { plural } from "@/lib/status";

/**
 * The Findings panel's Action section. It follows the action stage: what is proposed and why (and why not
 * the other action), the patch, the approval card, CI while it runs, and the verified outcome. Success is
 * only ever shown from a verification_result, i.e. from the real CI run.
 */
export function ActionSection({ investigationId, action }: { investigationId: string; action: ActionState }) {
  const { proposal } = action;
  if (!proposal) return null;
  const latestFix = action.fix;
  const showFailedFix = latestFix && !latestFix.ok && !action.approval && !action.handover;

  return (
    <div className="border-t border-rule px-4 py-4">
      <h3 className="legend">Action</h3>
      <div className="mt-2.5 flex flex-col gap-3">
        <div>
          <p className="font-medium">{proposalTitle(proposal.kind, proposal.executable)}</p>
          {proposal.why ? <p className="mt-1 text-sm [overflow-wrap:anywhere]">{proposal.why}</p> : null}
          {proposal.whyNot ? (
            <p className="mt-1 text-sm text-ink-2 [overflow-wrap:anywhere]">
              <span className="font-medium text-ink">Why not the other: </span>
              {proposal.whyNot}
            </p>
          ) : null}
          {proposal.kind === null && proposal.humanCheck.length > 0 && !action.handover ? (
            <BulletList title="What a person should check" items={proposal.humanCheck} />
          ) : null}
        </div>

        {action.phase === "preparing" && !latestFix ? <Working>Preparing a patch…</Working> : null}
        {showFailedFix ? <RejectedPatch fix={latestFix} retrying={action.phase === "preparing"} /> : null}
        {action.phase === "suggested" && latestFix ? <SuggestedPatch fix={latestFix} /> : null}

        {action.verifications.map((v) => (
          <VerificationBlock key={v.seq} verification={v} action={action} />
        ))}

        {action.approval ? (
          <ApprovalCard key={action.approval.actionId} investigationId={investigationId} approval={action.approval} />
        ) : null}

        {action.phase === "executing" && action.verifications.length === 0 ? <Working>Approved — executing…</Working> : null}
        {action.phase === "waiting_ci" && action.executed ? <WaitingForCi executed={action.executed} ci={action.ci} /> : null}

        {action.rejected ? (
          <Notice tone="info">
            Rejected — nothing was executed.
            {action.rejected.reason ? <span className="text-ink-2"> Reason: {action.rejected.reason}</span> : null}
          </Notice>
        ) : null}
        {action.handover ? <HandoverBlock handover={action.handover} /> : null}
      </div>
    </div>
  );
}

function proposalTitle(kind: ActionKind | null, executable: boolean): string {
  if (kind === "fix_pr") return executable ? "Proposed: a draft fix PR" : "Suggested: a code fix";
  if (kind === "rerun_failed_jobs") return executable ? "Proposed: re-run the failed jobs" : "Suggested: re-run the failed jobs";
  return "No automatic action";
}

function Working({ children }: { children: ReactNode }) {
  return (
    <p role="status" className="flex items-center gap-2 text-sm text-ink-2">
      <StatusLamp tone="info" live />
      {children}
    </p>
  );
}

function BulletList({ title, items }: { title: string; items: string[] }) {
  return (
    <div className="mt-2">
      <h4 className="legend">{title}</h4>
      <ul className="mt-1 flex list-disc flex-col gap-1 pl-5 text-sm marker:text-ink-3">
        {items.map((item) => (
          <li key={item} className="[overflow-wrap:anywhere]">
            {item}
          </li>
        ))}
      </ul>
    </div>
  );
}

function LinkList({ links }: { links: Link[] }) {
  if (links.length === 0) return null;
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
      {links.map((link) => (
        <li key={`${link.label}-${link.url}`}>
          <ExternalLink href={link.url}>{link.label}</ExternalLink>
        </li>
      ))}
    </ul>
  );
}

function PatchFacts({ files, linesChanged }: { files: string[]; linesChanged: number | null }) {
  return (
    <p className="text-sm text-ink-2">
      {files.map((file, index) => (
        <span key={file}>
          {index > 0 ? ", " : null}
          <span className="font-mono text-mono-sm text-ink">
            <BreakableId value={file} />
          </span>
        </span>
      ))}
      {linesChanged !== null ? ` · ${plural(linesChanged, "line")} changed` : null}
    </p>
  );
}

function RationaleAndRisks({ rationale, risks }: { rationale: string | null; risks: string | null }) {
  return (
    <dl className="flex flex-col gap-1.5 text-sm">
      {rationale ? (
        <div>
          <dt className="legend">Rationale</dt>
          <dd className="mt-0.5">{rationale}</dd>
        </div>
      ) : null}
      {risks ? (
        <div>
          <dt className="legend">Risks</dt>
          <dd className="mt-0.5">{risks}</dd>
        </div>
      ) : null}
    </dl>
  );
}

/** A generated patch that broke a fix rule: never offered for approval. */
function RejectedPatch({ fix, retrying }: { fix: FixView; retrying: boolean }) {
  return (
    <div className="flex flex-col gap-2">
      <p className="text-sm">
        <span className="font-medium text-fail">Patch rejected by the fix rules</span>
        <span className="text-ink-2">
          {" "}
          (attempt {fix.attempt}, try {fix.generation}). {retrying ? "Generating one more patch with the errors as feedback…" : ""}
        </span>
      </p>
      <ValidationChecks checks={fix.checks.filter((c) => !c.passed)} />
    </div>
  );
}

/** Read-only repositories: the patch is shown, never executed. */
function SuggestedPatch({ fix }: { fix: FixView }) {
  const [copied, setCopied] = useState<"copied" | "failed" | null>(null);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(fix.diff);
      setCopied("copied");
    } catch {
      setCopied("failed");
    }
  };
  const download = () => {
    const url = URL.createObjectURL(new Blob([fix.diff], { type: "text/x-diff" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "ci-investigator-fix.patch";
    link.click();
    URL.revokeObjectURL(url);
  };
  return (
    <div className="flex flex-col gap-2.5">
      <p className="font-medium">Suggested patch (actions disabled for this repository)</p>
      <PatchFacts files={fix.files} linesChanged={fix.linesChanged} />
      <DiffView diff={fix.diff} label="Suggested patch" />
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" onClick={copy} className={buttonSecondary}>
          Copy patch
        </button>
        <button type="button" onClick={download} className={buttonSecondary}>
          Download .patch
        </button>
        <span role="status" className="text-sm text-ink-2 empty:hidden">
          {copied === "copied" ? "Copied." : copied === "failed" ? "Couldn't copy: select the patch and copy it." : ""}
        </span>
      </div>
      <ValidationChecks checks={fix.checks} />
      <RationaleAndRisks rationale={fix.rationale} risks={fix.riskNotes} />
    </div>
  );
}

/** The approval card: exactly what will be executed, and the buttons. */
function ApprovalCard({ investigationId, approval }: { investigationId: string; approval: ApprovalView }) {
  const [isPending, startTransition] = useTransition();
  const [sent, setSent] = useState<"approve" | "reject" | null>(null);
  const [problem, setProblem] = useState<{ message: string; status: number | null } | null>(null);
  const [reason, setReason] = useState("");
  const busy = isPending || sent !== null;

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

  const isFix = approval.kind === "fix_pr";
  const approveLabel = isFix ? "Approve — open draft PR" : "Approve — re-run failed jobs";
  return (
    <section aria-label="Approval needed" className="flex flex-col gap-2.5 rounded-sm border border-warn-rule px-3 py-3">
      <p className="flex items-center gap-2 font-medium">
        <StatusLamp tone="warn" />
        {isFix ? (approval.attempt && approval.attempt > 1 ? `Approve fix attempt ${approval.attempt}?` : "Approve this fix?") : approval.noise ? "Re-run the fix PR's CI?" : "Re-run the failed jobs?"}
      </p>
      <p className="text-sm [overflow-wrap:anywhere]">{approval.summary}</p>
      {isFix && approval.diff ? (
        <>
          <PatchFacts files={approval.files} linesChanged={approval.linesChanged} />
          <DiffView diff={approval.diff} />
          <ValidationChecks checks={approval.checks} />
        </>
      ) : null}
      <RationaleAndRisks rationale={approval.rationale} risks={approval.risks} />
      <LinkList links={approval.links} />
      <p className="text-sm text-ink-2">
        {isFix
          ? "Opens a draft PR only. It is never merged automatically; CI on the PR decides whether the fix works."
          : "Runs the same commit again. The result is read from CI."}
      </p>

      <div className="flex flex-col gap-2">
        <label className="flex flex-col gap-1 text-sm">
          <span className="text-ink-2">Reason if you reject (optional)</span>
          <input
            type="text"
            value={reason}
            maxLength={500}
            onChange={(e) => setReason(e.target.value)}
            disabled={busy}
            className="h-8 rounded-sm border border-rule-strong bg-sunken px-2 text-sm text-ink"
          />
        </label>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" onClick={() => decide("approve")} disabled={busy} className={buttonPrimary}>
            {isPending && sent === null ? "Sending…" : sent === "approve" ? "Approved" : approveLabel}
          </button>
          <button type="button" onClick={() => decide("reject")} disabled={busy} className={buttonSecondary}>
            {sent === "reject" ? "Rejected" : "Reject"}
          </button>
        </div>
      </div>
      {problem ? (
        <Notice tone={problem.status === 429 ? "warn" : "fail"} role="alert">
          {problem.status === 409 ? <span className="font-medium">Not applied (409): </span> : null}
          {problem.status === 429 ? <span className="font-medium">Limit reached (429): </span> : null}
          {problem.message}
        </Notice>
      ) : null}
    </section>
  );
}

function WaitingForCi({ executed, ci }: { executed: NonNullable<ActionState["executed"]>; ci: CiStatusView | null }) {
  const status = ci ? (ci.status === "completed" ? `completed (${ci.conclusion ?? "no conclusion"})` : ci.status.replaceAll("_", " ")) : "starting";
  const links: Link[] = [];
  if (executed.prUrl) links.push({ label: "Draft PR", url: executed.prUrl });
  if (ci?.runUrl) links.push({ label: "CI run", url: ci.runUrl });
  else if (executed.runUrl) links.push({ label: "Run", url: executed.runUrl });
  return (
    <div className="flex flex-col gap-1.5">
      <Working>
        Waiting for CI: <span className="font-medium text-ink">{status}</span>
        {ci?.detail ? <span> — {ci.detail}</span> : null}
      </Working>
      <LinkList links={links} />
    </div>
  );
}

function VerificationBlock({ verification: v, action }: { verification: VerificationView; action: ActionState }) {
  const display = outcomeDisplay(v.outcome);
  const targets = v.perTest.filter((t) => action.proposal?.tests.includes(t.testId));
  let title = display.title;
  if (v.outcome === "verified_fixed" && targets.length > 0) {
    title = `Verified by CI: ${targets.map((t) => t.testId.split("::").pop()).join(", ")} now passes`;
  } else if (v.outcome === "still_failing") {
    const retried = action.fixes.some((f) => v.attempt !== null && f.attempt > v.attempt);
    title = retried ? "Still failing → second attempt proposed" : action.handover ? "Still failing → handed over to a human" : "Still failing";
  }
  const offerRerun = v.outcome === "verified_fixed_flaky_noise" && action.approval?.noise;
  const links: Link[] = [];
  if (v.prUrl) links.push({ label: v.attempt ? `Draft PR (attempt ${v.attempt})` : "Draft PR", url: v.prUrl });
  if (v.runUrl) links.push({ label: "CI run", url: v.runUrl });
  return (
    <div className="flex flex-col gap-1.5">
      <Notice tone={display.tone} role="status">
        <span className="font-medium">{title}</span>
        {v.detail ? <span className="block text-ink-2 [overflow-wrap:anywhere]">{v.detail}</span> : null}
        {offerRerun ? <span className="block">Re-running the PR&apos;s failed jobs needs your approval below.</span> : null}
      </Notice>
      <LinkList links={links} />
    </div>
  );
}

function HandoverBlock({ handover }: { handover: HandoverView }) {
  return (
    <div className="flex flex-col gap-2 rounded-sm border border-rule px-3 py-3">
      <p className="font-medium">Handed over to a human</p>
      <p className="text-sm [overflow-wrap:anywhere]">{handover.reason}</p>
      {handover.tried.length > 0 ? <BulletList title="What was tried" items={handover.tried} /> : null}
      {handover.lookAt.length > 0 ? <BulletList title="What to look at" items={handover.lookAt} /> : null}
      {handover.evidence.length > 0 ? <BulletList title="Evidence" items={handover.evidence} /> : null}
      <LinkList links={handover.links} />
    </div>
  );
}
