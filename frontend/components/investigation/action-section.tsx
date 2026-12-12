import type { ReactNode } from "react";

import { ValidationChecks } from "@/components/investigation/diff-view";
import { BreakableId, CheckIcon, CrossIcon, ExternalLink, Notice, StatusLamp } from "@/components/primitives";
import {
  outcomeDisplay,
  type ActionState,
  type ApprovalView,
  type CiStatusView,
  type FixView,
  type HandoverView,
  type Link,
  type VerificationView,
} from "@/lib/events";
import { plural } from "@/lib/status";
import { actionTitle } from "@/lib/story";

/**
 * The technical Action section (under "Technical details"). It follows the action stage: what is proposed
 * and why (and why not the other action), the fix rules each patch passed, CI while it runs, and the
 * verified outcome. Once there is a final outcome, the title states it and the earlier CI results are
 * listed as completed steps. Success is only ever shown from a verification_result, i.e. from real CI.
 * The approval buttons, the diff and the read-only Copy/Download are in the plain view above.
 */
export function ActionSection({ action }: { action: ActionState }) {
  const { proposal } = action;
  if (!proposal) return null;
  const latestFix = action.fix;
  const showFailedFix = latestFix && !latestFix.ok && !action.approval && !action.handover;
  const final = action.outcome !== null && action.outcome.outcome !== "no_action";

  return (
    <div className="border-t border-rule px-4 py-4">
      <h3 className="legend">Action</h3>
      <div className="mt-2.5 flex flex-col gap-3">
        <div>
          <p className="font-medium">{actionTitle(action)}</p>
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
        {action.phase === "suggested" && latestFix?.ok ? <SuggestedPatchFacts fix={latestFix} /> : null}

        {final ? (
          <History action={action} />
        ) : (
          action.verifications.map((v) => <VerificationBlock key={v.seq} verification={v} action={action} />)
        )}

        {action.approval ? <ApprovalFacts approval={action.approval} /> : null}

        {action.phase === "executing" && action.verifications.length === 0 ? <Working>Approved: executing…</Working> : null}
        {action.phase === "waiting_ci" && action.executed ? <WaitingForCi executed={action.executed} ci={action.ci} /> : null}

        {action.rejected ? (
          <Notice tone="info">
            Rejected: nothing was executed.
            {action.rejected.reason ? <span className="text-ink-2"> Reason: {action.rejected.reason}</span> : null}
          </Notice>
        ) : null}
        {action.handover ? <HandoverBlock handover={action.handover} /> : null}
      </div>
    </div>
  );
}

function Working({ children }: { children: ReactNode }) {
  return (
    <p className="flex items-center gap-2 text-sm text-ink-2">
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
  if (!rationale && !risks) return null;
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

/** Read-only repositories: the rules the suggested patch passed (the patch itself is in the plain view). */
function SuggestedPatchFacts({ fix }: { fix: FixView }) {
  return (
    <div className="flex flex-col gap-2">
      <p className="text-sm font-medium">Suggested patch: passes every fix rule, not verified by CI</p>
      <PatchFacts files={fix.files} linesChanged={fix.linesChanged} />
      <ValidationChecks checks={fix.checks} />
      <RationaleAndRisks rationale={fix.rationale} risks={fix.riskNotes} />
    </div>
  );
}

/** What the pending approval would execute, in technical terms (the buttons are in the approval card above). */
function ApprovalFacts({ approval }: { approval: ApprovalView }) {
  return (
    <div className="flex flex-col gap-2 rounded-sm border border-warn-rule px-3 py-3">
      <p className="flex items-center gap-2 text-sm font-medium">
        <StatusLamp tone="warn" />
        Waiting for approval: {approval.kind === "fix_pr" ? `draft PR, fix attempt ${approval.attempt ?? 1}` : "re-run the failed jobs"}
      </p>
      <p className="text-sm [overflow-wrap:anywhere]">{approval.summary}</p>
      {approval.kind === "fix_pr" ? <PatchFacts files={approval.files} linesChanged={approval.linesChanged} /> : null}
      <RationaleAndRisks rationale={approval.rationale} risks={approval.risks} />
      <LinkList links={approval.links} />
    </div>
  );
}

function WaitingForCi({ executed, ci }: { executed: NonNullable<ActionState["executed"]>; ci: CiStatusView | null }) {
  const status = ci ? (ci.status === "completed" ? `completed (${ci.conclusion ?? "no conclusion"})` : ci.status.replaceAll("_", " ")) : "starting";
  const links: Link[] = [];
  if (executed.prUrl) links.push({ label: executed.prNumber ? `Draft PR #${executed.prNumber}` : "Draft PR", url: executed.prUrl });
  if (ci?.runUrl) links.push({ label: "CI run", url: ci.runUrl });
  else if (executed.runUrl) links.push({ label: "Run", url: executed.runUrl });
  return (
    <div className="flex flex-col gap-1.5">
      <Working>
        Waiting for CI: <span className="font-medium text-ink">{status}</span>
        {ci?.detail ? <span> ({ci.detail})</span> : null}
      </Working>
      <LinkList links={links} />
    </div>
  );
}

function verificationTitle(v: VerificationView, action: ActionState): string {
  const display = outcomeDisplay(v.outcome);
  const targets = v.perTest.filter((t) => action.proposal?.tests.includes(t.testId));
  if (v.outcome === "verified_fixed" && targets.length > 0) {
    return `Verified by CI: ${targets.map((t) => t.testId.split("::").pop()).join(", ")} now passes`;
  }
  if (v.outcome === "still_failing") {
    const retried = action.fixes.some((f) => v.attempt !== null && f.attempt > v.attempt);
    return retried ? "Still failing → second attempt proposed" : action.handover ? "Still failing → handed over to a human" : "Still failing";
  }
  return display.title;
}

function verificationLinks(v: VerificationView): Link[] {
  const links: Link[] = [];
  if (v.prUrl) {
    const pr = v.prNumber ? `Draft PR #${v.prNumber}` : "Draft PR";
    links.push({ label: v.attempt ? `${pr} (attempt ${v.attempt})` : pr, url: v.prUrl });
  }
  if (v.runUrl) links.push({ label: "CI run", url: v.runUrl });
  return links;
}

/** A CI result while the action stage is still going: the latest state, as a notice. */
function VerificationBlock({ verification: v, action }: { verification: VerificationView; action: ActionState }) {
  const display = outcomeDisplay(v.outcome);
  const offerRerun = v.outcome === "verified_fixed_flaky_noise" && action.approval?.noise;
  return (
    <div className="flex flex-col gap-1.5">
      <Notice tone={display.tone} role="status">
        <span className="font-medium">{verificationTitle(v, action)}</span>
        {v.detail ? <span className="block text-ink-2 [overflow-wrap:anywhere]">{v.detail}</span> : null}
        {offerRerun ? <span className="block">Re-running the PR&apos;s failed jobs needs your approval (see above).</span> : null}
      </Notice>
      <LinkList links={verificationLinks(v)} />
    </div>
  );
}

/** The mark of a CI result in the history; the words (screen readers) and the title say the same. */
const HISTORY_MARK: Record<"pass" | "warn" | "fail" | "info", { label: string; className: string }> = {
  pass: { label: "Passed", className: "text-pass" },
  warn: { label: "Partly passed", className: "text-warn" },
  fail: { label: "Failed", className: "text-fail" },
  info: { label: "Result", className: "text-ink-3" },
};

/** After the final outcome: every CI result as a completed step, in order (the title above is the final state). */
function History({ action }: { action: ActionState }) {
  if (action.verifications.length === 0) return null;
  return (
    <div>
      <h4 className="legend">How it got there</h4>
      <ol className="mt-1.5 flex flex-col gap-2 text-sm">
        {action.verifications.map((v) => {
          const tone = outcomeDisplay(v.outcome).tone;
          const mark = HISTORY_MARK[tone];
          const step =
            v.kind === "fix_pr"
              ? `CI on the draft PR${v.attempt ? ` (attempt ${v.attempt})` : ""}`
              : v.noise
                ? "Re-run of the PR's failed jobs"
                : "Re-run of the failed jobs";
          return (
            <li key={v.seq} className="flex items-start gap-2">
              <span className={`mt-0.5 flex shrink-0 ${mark.className}`}>
                {tone === "pass" || tone === "warn" ? <CheckIcon /> : <CrossIcon />}
              </span>
              <span className="flex min-w-0 flex-col gap-0.5 [overflow-wrap:anywhere]">
                <span>
                  <span className="sr-only">{mark.label}: </span>
                  <span className="font-medium">{step}:</span> {verificationTitle(v, action)}
                </span>
                {v.detail ? <span className="text-ink-2">{v.detail}</span> : null}
                <LinkList links={verificationLinks(v)} />
              </span>
            </li>
          );
        })}
      </ol>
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
