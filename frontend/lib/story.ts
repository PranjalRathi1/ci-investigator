/**
 * The plain-language story of an investigation: what the default view shows, derived ONLY from the events
 * (values already in them). No AI call is ever made for any of it. Everything technical stays in the events
 * and is shown under "Technical details".
 */

import type { InvestigationStatus } from "@/lib/api";
import {
  humanTestName,
  str,
  strList,
  type ActionState,
  type FindingCard,
  type Findings,
  type InvestigationEvent,
} from "@/lib/events";
import type { Tone } from "@/lib/status";

// ---------------------------------------------------------------- small wording helpers

const NUMBER_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"];

export function countWord(n: number): string {
  return NUMBER_WORDS[n] ?? String(n);
}

/** "shop/pricing.py" → "pricing"; the part of the program a file is about, in words. */
export function areaOf(path: string): string {
  const base = path.split("/").pop() ?? path;
  return base.replace(/\.[^.]+$/, "").replace(/^_+|_+$/g, "").replaceAll("_", " ") || base;
}

/** "the pricing code", "the pricing and cart code". */
export function codeArea(files: string[]): string {
  const areas = [...new Set(files.map(areaOf))];
  if (areas.length === 0) return "the code";
  return `the ${areas.length === 1 ? areas[0] : `${areas.slice(0, -1).join(", ")} and ${areas[areas.length - 1]}`} code`;
}

/** Lines a patch changes, counted the way a person would: a replaced line is one line. */
export function changedLineCount(diff: string): number {
  let added = 0;
  let removed = 0;
  for (const line of diff.split("\n")) {
    if (line.startsWith("+++") || line.startsWith("---")) continue;
    if (line.startsWith("+")) added++;
    else if (line.startsWith("-")) removed++;
  }
  return Math.max(added, removed);
}

/** "a one-line fix", "a 12-line fix". */
export function sizedFix(diff: string): string {
  const n = changedLineCount(diff);
  return n <= 10 ? `a ${countWord(n)}-line fix` : `a ${n}-line fix`;
}

function prLabel(number: number | null): string {
  return number ? `draft PR #${number}` : "a draft pull request";
}

// ---------------------------------------------------------------- 1. the status line

export interface StoryStatus {
  title: string;
  detail: string | null;
  tone: Tone;
  live: boolean;
}

/** One plain status: the only place the page states it (the run header doesn't repeat it). */
export function storyStatus(status: InvestigationStatus, findings: Findings, action: ActionState): StoryStatus {
  if (findings.errorMessage || status === "failed") {
    return { title: "The investigation failed", detail: findings.errorMessage, tone: "fail", live: false };
  }
  if (status === "stopped") return { title: "Stopped", detail: "Stopped before it finished.", tone: "info", live: false };
  if (status === "interrupted") {
    return { title: "Interrupted", detail: "The server stopped before it finished.", tone: "warn", live: false };
  }
  if (status === "awaiting_approval") {
    return { title: "Needs your approval", detail: "Nothing changes until you decide.", tone: "warn", live: false };
  }
  if (status === "waiting_ci") {
    return { title: "Waiting for GitHub's automatic checks…", detail: null, tone: "info", live: true };
  }
  const outcome = action.outcome?.outcome;
  if (outcome) {
    switch (outcome) {
      case "verified_fixed":
        return { title: "Fixed and verified", detail: "GitHub's checks confirm the fix.", tone: "pass", live: false };
      case "verified_fixed_flaky_noise":
        return {
          title: "Fixed and verified",
          detail: "The fix works; a check that fails at random is still red.",
          tone: "pass",
          live: false,
        };
      case "verified_passed_on_rerun":
        return { title: "Passed when run again", detail: "It failed at random, not because of the code.", tone: "pass", live: false };
      case "rejected_by_user":
        return { title: "Rejected: nothing was changed", detail: null, tone: "info", live: false };
      case "suggested_patch":
        return { title: "Fix suggested", detail: "Not applied: no write access to this repository.", tone: "info", live: false };
      case "no_action":
        return findings.cards.length > 0
          ? { title: "Explained: nothing was changed", detail: null, tone: "info", live: false }
          : { title: "Nothing to fix", detail: "This run has no failed jobs.", tone: "info", live: false };
      default: // handed_over, and any result a person has to follow up
        return {
          title: "Handed over to a person",
          detail: "Nothing was changed automatically; a person needs to follow up.",
          tone: "warn",
          live: false,
        };
    }
  }
  if (status === "completed") return { title: "Done", detail: null, tone: "info", live: false };
  return { title: "Investigating…", detail: null, tone: "info", live: true };
}

// ---------------------------------------------------------------- 2. what happened

export interface HappenedItem {
  key: string;
  name: string;
  whatBroke: string;
  whatToDo: string;
  /** an environment failure's exact recommendation (from the log and the diff), when the text lacks it */
  exactly: string | null;
  /** where an environment failure came from: the change's title (no SHA in the plain view) */
  origin: string | null;
}

export function whatHappened(cards: FindingCard[]): HappenedItem[] {
  return cards.flatMap((card) => {
    if (!card.plain) return [];
    const fix = card.setupFix;
    const said = `${card.plain.whatBroke} ${card.plain.whatToDo}`;
    // The exact setup problem (from the log and the diff), unless the text already names it.
    const named = fix?.package && fix.requested ? said.includes(`${fix.package}${fix.requested}`) : false;
    const exactly = fix && !named && !said.includes(fix.recommendation) ? fix.recommendation : null;
    const origin = fix?.commitTitle ? `the change “${fix.commitTitle}”${fix.comparedWith ? `, ${fix.comparedWith}` : ""}.` : null;
    return [{ key: card.testId, name: humanTestName(card.testId), whatBroke: card.plain.whatBroke, whatToDo: card.plain.whatToDo, exactly, origin }];
  });
}

// ---------------------------------------------------------------- 6. live progress of the diagnosis

export interface ProgressStep {
  key: string;
  /** while it is the current step */
  now: string;
  /** once done */
  done: string;
}

export interface Progress {
  done: ProgressStep[];
  current: ProgressStep | null;
  /** the diagnosis is complete (the plain story takes over) */
  finished: boolean;
}

function testName(testId: unknown): string | null {
  const id = str(testId);
  return id ? `“${humanTestName(id)}”` : null;
}

function historyCount(facts: Record<string, unknown>): string {
  const failed = facts.commits_failed;
  const counted = facts.commits_counted;
  if (typeof failed !== "number" || typeof counted !== "number" || counted === 0) return "";
  return ` (it failed ${failed} of the last ${counted} times)`;
}

function toolStep(tool: string, args: Record<string, unknown>, facts: Record<string, unknown> | null): ProgressStep {
  const name = testName(args.test_id ?? facts?.test_id);
  switch (tool) {
    case "compare_commits": {
      const base = facts ? str(facts.base_branch) : null;
      if (base) {
        const what = `what changed compared with ${base} (this branch has never passed)`;
        return { key: "changes", now: `Checking ${what}`, done: `Checked ${what}` };
      }
      let extra = "";
      if (facts?.green_run === true && typeof facts.commits === "number")
        extra = ` (${facts.commits} ${facts.commits === 1 ? "change" : "changes"})`;
      else if (facts?.green_run === false) extra = ": it never passed before";
      return { key: "changes", now: `Checking what changed since it last worked${extra}`, done: `Checked what changed since it last worked${extra}` };
    }
    case "get_test_history": {
      const count = facts ? historyCount(facts) : "";
      const what = name ? `the history of ${name}` : "this test's history";
      return { key: `history:${name}`, now: `Looking at ${what}${count}`, done: `Looked at ${what}${count}` };
    }
    case "get_log_excerpt":
      return { key: `error:${name}`, now: `Reading the error${name ? ` for ${name}` : ""}`, done: `Read the error${name ? ` for ${name}` : ""}` };
    case "get_file_snippet": {
      const path = str(args.path) ?? str(facts?.path);
      const file = path ? (path.split("/").pop() ?? path) : "the code";
      return { key: `code:${path}`, now: `Reading the code in ${file}`, done: `Read the code in ${file}` };
    }
    case "get_failed_run_summary":
      return { key: "summary", now: "Reading what failed in the run", done: "Read what failed in the run" };
    default:
      return { key: tool, now: "Looking up more evidence", done: "Looked up more evidence" };
  }
}

/** The diagnosis as plain steps, from the events alone (no AI call). Ends at the diagnosis report. */
export function diagnosisProgress(events: InvestigationEvent[]): Progress {
  const steps: ProgressStep[] = [];
  const stepOfCall = new Map<string, string>(); // tool + args → its step's key, so a result can add its numbers
  let finished = false;
  const push = (step: ProgressStep) => {
    const at = steps.findIndex((s) => s.key === step.key);
    if (at >= 0) {
      steps.splice(at, 1);
    }
    steps.push(step);
  };
  for (const event of events) {
    if (finished) break;
    const p = event.payload;
    switch (event.type) {
      case "started":
        push({ key: "open", now: "Opening the run on GitHub", done: "Opened the run on GitHub" });
        break;
      case "cache_hit":
        push({ key: "cache", now: "Reusing the result of an identical earlier check", done: "Reused the result of an identical earlier check" });
        break;
      case "run_summary":
      case "failed_step":
        push({ key: "log", now: "Reading the error log", done: "Read the error log" });
        break;
      case "log_excerpt":
      case "ingest_done": {
        const failing = strList(p.failing_tests).length;
        const count = failing ? `: ${countWord(failing)} ${failing === 1 ? "check" : "checks"} failed` : "";
        push({ key: "log", now: `Reading the error log${count}`, done: `Read the error log${count}` });
        break;
      }
      case "agent_step": {
        const tool = str(p.tool) ?? "tool";
        const args = p.args && typeof p.args === "object" ? (p.args as Record<string, unknown>) : {};
        const step = toolStep(tool, args, null);
        push(step);
        stepOfCall.set(`${tool}:${str(args.test_id) ?? ""}:${str(args.path) ?? ""}`, step.key);
        break;
      }
      case "tool_result": {
        const tool = str(p.tool) ?? "tool";
        const facts = p.facts && typeof p.facts === "object" ? (p.facts as Record<string, unknown>) : null;
        if (p.by === "verifier") {
          // the verifier's own look at what changed is worth its own line; the rest is "double-checking"
          if (tool === "compare_commits" && facts) push(toolStep(tool, {}, facts));
          else push({ key: "verify", now: "Double-checking the evidence", done: "Double-checked the evidence" });
          break;
        }
        if (!facts) break;
        const key = stepOfCall.get(`${tool}:${str(facts.test_id) ?? ""}:${str(facts.path) ?? ""}`);
        const at = steps.findIndex((s) => s.key === key);
        if (at >= 0) {
          const updated = toolStep(tool, { test_id: facts.test_id, path: facts.path }, facts);
          steps[at] = { ...updated, key: steps[at].key };
        }
        break;
      }
      case "diagnosis_proposed":
        push({ key: "explain", now: "Working out what went wrong", done: "Worked out what went wrong" });
        break;
      case "evidence_check":
        push({ key: "verify", now: "Double-checking the evidence", done: "Double-checked the evidence" });
        break;
      case "budget_limited":
        push({ key: "budget", now: "The AI budget ran out: the rules decide without it", done: "The AI budget ran out: the rules decided without it" });
        break;
      case "report_delta":
        push({ key: "write", now: "Writing it up", done: "Wrote it up" });
        break;
      case "diagnosis_report":
      case "report":
        finished = true;
        break;
    }
  }
  return { done: finished ? steps : steps.slice(0, -1), current: finished ? null : (steps[steps.length - 1] ?? null), finished };
}

// ---------------------------------------------------------------- 3. what we did

export interface StoryLink {
  label: string;
  url: string;
}

export interface DidStep {
  text: string;
  link: StoryLink | null;
}

export interface WhatWeDid {
  done: DidStep[];
  /** the step in progress, if any ("Preparing a fix…", "Waiting for GitHub's checks (running)…") */
  current: string | null;
}

/** Shown for a regression outside Python: the patch safety checks (parse, signatures) read Python only. */
export const NO_PATCH_FOR_LANGUAGE = "I can explain the failure but can't safely suggest a patch for this language yet.";

const CI_STATUS_WORDS: Record<string, string> = {
  pending: "starting",
  queued: "queued",
  in_progress: "running",
  waiting: "waiting",
  requested: "starting",
  completed: "finished",
};

function verificationText(outcome: string, noise: boolean): string {
  switch (outcome) {
    case "verified_fixed":
      return "GitHub's checks passed: the fix works.";
    case "verified_fixed_flaky_noise":
      return "GitHub's checks showed the fix works, but a check that fails at random failed too.";
    case "still_failing":
      return "GitHub's checks showed the fix didn't work.";
    case "new_failure":
      return "GitHub's checks showed the fix made a different check fail.";
    case "verified_passed_on_rerun":
      return noise ? "The check that fails at random passed this time." : "The checks passed when run again.";
    case "failed_again":
      return noise ? "The check that fails at random failed again." : "It failed again when run again.";
    case "timeout":
      return "GitHub's checks didn't finish in time.";
    default:
      return "GitHub's checks finished.";
  }
}

/** Which attempt an action-stage event belongs to: the fix attempt, else the action it is about. */
function attemptOf(p: Record<string, unknown>): string {
  if (typeof p.attempt === "number") return `attempt ${p.attempt}`;
  return str(p.action_id) ?? (typeof p.run_attempt === "number" ? `run attempt ${p.run_attempt}` : "");
}

/** The action stage as plain completed steps plus the current one, in order, from the events alone.
 * Each step is shown once per (stage, attempt): the same event written twice (a replay, or two server processes
 * that both ran the investigation) never reads as a second fix or a second PR. */
export function whatWeDid(events: InvestigationEvent[], cards: FindingCard[]): WhatWeDid {
  const done: DidStep[] = [];
  let current: string | null = null;
  let pendingKind: string | null = null;
  let pendingNoise = false;
  const seen = new Set<string>();
  const fixAttempts = new Set<string>();
  const add = (text: string, link: StoryLink | null = null, stage: string | null = null) => {
    if (stage !== null) {
      if (seen.has(stage)) return;
      seen.add(stage);
    }
    done.push({ text, link });
  };
  for (const event of events) {
    const p = event.payload;
    switch (event.type) {
      case "actions_proposed": {
        const kind = str(p.kind);
        const classes = new Set(cards.map((c) => c.classification));
        if (strList(p.no_patch).length > 0) add(NO_PATCH_FOR_LANGUAGE, null, "no_patch");
        if (kind === "fix_pr") current = "Preparing a fix…";
        else if (kind === "rerun_failed_jobs" && p.executable !== true)
          add("We didn't re-run the checks: we don't have write access to this repository. Running them again yourself should pass.", null, "proposed");
        else if (kind === null && strList(p.no_patch).length === 0) {
          if (classes.has("environment")) add("We didn't change anything: this is a setup problem, not a code problem.", null, "proposed");
          else if (classes.has("insufficient_evidence") || classes.has("suspected_flaky"))
            add("We didn't change anything: the evidence isn't clear enough for an automatic fix.", null, "proposed");
          else if (cards.length > 0) add("We didn't change anything.", null, "proposed");
        }
        break;
      }
      case "fix_generated": {
        const files = strList(p.files);
        const diff = str(p.diff) ?? "";
        if (p.ok === true) {
          const attempt = attemptOf(p);
          // "a second fix" only for a fix of a later attempt, never for the same attempt's patch seen again
          const second = fixAttempts.size > 0 && !fixAttempts.has(attempt);
          fixAttempts.add(attempt);
          const which = second ? `a second fix (${sizedFix(diff).slice(2)})` : sizedFix(diff);
          add(
            p.suggested_only === true
              ? `We prepared ${which} in ${codeArea(files)}, but didn't apply it.`
              : `We prepared ${which} in ${codeArea(files)}.`,
            null,
            `fix:${attempt}`,
          );
          current = null;
        } else {
          current = Number(p.generation ?? 1) < 2 ? "The first try broke a safety rule; preparing another fix…" : null;
        }
        break;
      }
      case "approval_requested":
        pendingKind = str(p.kind);
        pendingNoise = p.noise === true;
        current =
          pendingKind === "fix_pr"
            ? "Waiting for your approval to open a draft pull request…"
            : pendingNoise
              ? "Waiting for your approval to run the checks again…"
              : "Waiting for your approval to run the failed checks again…";
        break;
      case "approval_decided":
        if (p.decision === "reject") {
          add("You rejected it, so nothing was changed.", null, `rejected:${attemptOf(p)}`);
          current = null;
        } else {
          current = pendingKind === "fix_pr" ? "Opening a draft pull request…" : "Asking GitHub to run the checks again…";
        }
        break;
      case "action_executed": {
        const url = str(p.pr_url);
        const number = typeof p.pr_number === "number" ? p.pr_number : null;
        const stage = `executed:${str(p.kind) ?? ""}:${attemptOf(p)}`;
        if (p.kind === "fix_pr") add(`We opened ${prLabel(number)} with the fix.`, url ? { label: number ? `PR #${number}` : "Draft PR", url } : null, stage);
        else add("We ran the checks again.", str(p.run_url) ? { label: "The run", url: str(p.run_url) as string } : null, stage);
        current = "Waiting for GitHub's checks…";
        break;
      }
      case "ci_status": {
        const status = CI_STATUS_WORDS[str(p.status) ?? "pending"] ?? (str(p.status) ?? "pending").replaceAll("_", " ");
        current = `Waiting for GitHub's checks (${status})…`;
        break;
      }
      case "verification_result":
        add(
          verificationText(str(p.outcome) ?? "", p.noise === true),
          str(p.run_url) ? { label: "Checks", url: str(p.run_url) as string } : null,
          `verified:${str(p.kind) ?? ""}:${attemptOf(p)}`,
        );
        current = null;
        break;
      case "handover":
        add("We handed it over to a person.", null, "handover");
        current = null;
        break;
      case "report":
      case "error":
      case "stopped":
      case "interrupted":
        current = null;
        break;
    }
  }
  return { done, current };
}

// ---------------------------------------------------------------- read-only: the patch to download

/** The file name the read-only patch downloads as, and the hint next to it. */
export const PATCH_FILE = "ci-fix.patch";

/** The suggested patch as a file `git apply` accepts: the backend's unified diff, ending in a newline. */
export function patchText(diff: string): string {
  return diff.endsWith("\n") ? diff : `${diff}\n`;
}

// ---------------------------------------------------------------- 4. the approval card, plainly

export interface ApprovalText {
  question: string;
  sentence: string;
  approveLabel: string;
}

export function approvalText(approval: NonNullable<ActionState["approval"]>): ApprovalText {
  if (approval.kind === "fix_pr") {
    const diff = approval.diff ?? "";
    const n = changedLineCount(diff);
    const size = n <= 10 ? `a ${countWord(n)}-line change` : `a ${n}-line change`;
    return {
      question: approval.attempt && approval.attempt > 1 ? "Approve the second fix?" : "Approve this fix?",
      sentence: `We'll open a draft pull request with ${size} to ${codeArea(approval.files)}. Nothing is merged: GitHub's checks then show whether it works.`,
      approveLabel: "Approve and open draft PR",
    };
  }
  if (approval.noise) {
    return {
      question: "Run the checks again?",
      sentence: "The fix works, but a check that fails at random failed too. We'll ask GitHub to run the failed checks again; the code doesn't change.",
      approveLabel: "Approve and run again",
    };
  }
  return {
    question: "Run the failed checks again?",
    sentence: "These checks fail at random, so running them again should pass. Nothing in the code changes.",
    approveLabel: "Approve and re-run",
  };
}

// ---------------------------------------------------------------- 5. the result

export interface StoryResult {
  sentence: string;
  link: StoryLink | null;
}

/** The plain outcome (built by the backend from the CI result only) and the PR to open. */
export function storyResult(findings: Findings, action: ActionState): StoryResult | null {
  if (!findings.plainOutcome) return null;
  const pr = [...action.verifications].reverse().find((v) => v.prUrl) ?? null;
  const url = pr?.prUrl ?? action.executed?.prUrl ?? null;
  const number = pr?.prNumber ?? action.executed?.prNumber ?? null;
  return { sentence: findings.plainOutcome, link: url ? { label: number ? `Open draft PR #${number}` : "Open the draft PR", url } : null };
}

// ---------------------------------------------------------------- the technical Action section's title

/** The FINAL state once there is one ("Done: draft PR #2 opened and verified by GitHub's checks"), else what is proposed. */
export function actionTitle(action: ActionState): string {
  const outcome = action.outcome?.outcome;
  const fix = [...action.verifications].reverse().find((v) => v.kind === "fix_pr") ?? null;
  const pr = prLabel(fix?.prNumber ?? action.executed?.prNumber ?? null);
  switch (outcome) {
    case undefined:
      break;
    case "verified_fixed":
      return `Done: ${pr} opened and verified by GitHub's checks`;
    case "verified_fixed_flaky_noise":
      return `Done: ${pr} opened; the fix is verified, a known-flaky check is still red`;
    case "verified_passed_on_rerun":
      return "Done: the failed jobs were re-run and passed";
    case "failed_again":
      return "Done: re-run, failed again, handed over";
    case "rejected_by_user":
      return "Done: rejected, nothing was executed";
    case "suggested_patch":
      return "Done: a patch is suggested (actions disabled for this repository)";
    case "no_action":
      break;
    default: // handed_over, still_failing, new_failure, timeout: a person follows up
      return "Done: handed over to a person";
  }
  const proposal = action.proposal;
  if (!proposal) return "No automatic action";
  if (proposal.kind === "fix_pr") return proposal.executable ? "Proposed: a draft fix PR" : "Suggested: a code fix";
  if (proposal.kind === "rerun_failed_jobs") return proposal.executable ? "Proposed: re-run the failed jobs" : "Suggested: re-run the failed jobs";
  return "No automatic action";
}
