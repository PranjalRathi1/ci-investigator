// The plain-first investigation page, rendered from events the REAL backend graph produced with fakes
// (tests/fixtures/*.json, written by backend/tests/export_ui_fixtures.py). Run: npm test
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { renderToStaticMarkup } from "react-dom/server";

import { readOpen, writeOpen } from "@/components/investigation/findings-panel";
import { InvestigationScreen, ResumeControl } from "@/components/investigation/investigation-view";
import type { Investigation } from "@/lib/api";
import { deriveAction, deriveFindings, type InvestigationEvent } from "@/lib/events";
import { NO_PATCH_FOR_LANGUAGE, PATCH_FILE, actionTitle, diagnosisProgress, patchText, whatWeDid } from "@/lib/story";

const here = path.dirname(fileURLToPath(import.meta.url));

interface Fixture {
  investigation: Investigation;
  events: InvestigationEvent[];
  original_files: Record<string, string>;
}

function fixture(name: string): Fixture {
  const raw = JSON.parse(readFileSync(path.join(here, "fixtures", `${name}.json`), "utf8"));
  const events = (raw.events as { seq: number; type: string; payload: Record<string, unknown>; created_at: string }[]).map(
    (e) => ({ seq: e.seq, type: e.type, payload: e.payload, createdAt: e.created_at }),
  );
  return { investigation: raw.investigation, events, original_files: raw.original_files };
}

/** The events up to and including the first event of `type` (an investigation as it was at that moment). */
function until(events: InvestigationEvent[], type: string, nth = 1): InvestigationEvent[] {
  let seen = 0;
  const at = events.findIndex((e) => e.type === type && ++seen === nth);
  assert.ok(at >= 0, `no ${type} #${nth}`);
  return events.slice(0, at + 1);
}

function page(f: Fixture, events = f.events, status: Investigation["status"] = "running"): string {
  return renderToStaticMarkup(
    <InvestigationScreen
      investigation={{ ...f.investigation, status }}
      events={events}
      connection="open"
      onReconnect={() => {}}
    />,
  );
}

const ENTITIES: Record<string, string> = { "&#x27;": "'", "&quot;": '"', "&amp;": "&", "&lt;": "<", "&gt;": ">", "&nbsp;": " " };

/** Visible text: tags dropped, entities decoded, spaces collapsed. */
function text(html: string): string {
  return html
    .replace(/<[^>]+>/g, " ")
    .replace(/&#x27;|&quot;|&amp;|&lt;|&gt;|&nbsp;/g, (m) => ENTITIES[m])
    .replace(/\s+/g, " ")
    .trim();
}

/** The default view: everything before "Technical details", minus collapsed toggles ("See the exact change"). */
function defaultView(html: string): string {
  const cut = html.indexOf('<details class="group/tech"');
  assert.ok(cut > 0, "the page has a Technical details section");
  return text(html.slice(0, cut).replace(/<details(?![^>]*\sopen)[^>]*>[\s\S]*?<\/details>/g, ""));
}

function technical(html: string): string {
  return html.slice(html.indexOf('<details class="group/tech"'));
}

function assertPlain(view: string, f: Fixture) {
  const sha = String(f.events.find((e) => e.type === "run_summary")?.payload.head_sha ?? "");
  assert.ok(sha.length >= 7);
  assert.ok(!view.includes(sha.slice(0, 7)), "no commit SHA in the default view");
  assert.ok(!view.includes("::"), "no test ids in the default view");
  assert.ok(!/\b(regression|flaky|environment|suspected_flaky|insufficient_evidence)\.[a-z_]+/.test(view), "no rule names");
  assert.ok(!/\btests\/test_\w+\.py\b/.test(view), "no test file paths");
}

const run18 = fixture("run18_noise_then_green");
const readOnly = fixture("run18_read_only");
const env = fixture("env_failure");

// ---------------------------------------------------------------- B: plain-language first

describe("B: the default view is the plain story", () => {
  test("while running: a plain status and progress mapped from the events, no LLM or network call", () => {
    const realFetch = globalThis.fetch;
    globalThis.fetch = (() => {
      throw new Error("the progress labels must not call anything");
    }) as typeof fetch;
    try {
      const events = until(run18.events, "tool_result", 3); // the second test's history has arrived
      const progress = diagnosisProgress(events);
      assert.deepEqual(
        progress.done.map((s) => s.done),
        [
          "Opened the run on GitHub",
          "Read the error log: two checks failed",
          "Checked what changed since it last worked (1 change)",
          "Looked at the history of “Total with tax on half cent boundary” (it failed 2 of the last 13 times)",
        ],
      );
      assert.equal(
        progress.current?.now,
        "Looking at the history of “Order confirmation is delivered” (it failed 5 of the last 13 times)",
      );

      const view = defaultView(page(run18, events));
      assert.ok(view.startsWith("Run #18") || view.includes("Investigating…"), view.slice(0, 200));
      assert.ok(view.includes("Investigating…"));
      assert.ok(view.includes("Progress"));
      assert.ok(view.includes("Now: Looking at the history of “Order confirmation is delivered” (it failed 5 of the last 13 times)…"));
      assert.ok(view.includes("Done: Read the error log: two checks failed"));
      assertPlain(view, run18);
    } finally {
      globalThis.fetch = realFetch;
    }
  });

  test("the verifier's work is one plain step, then the write-up", () => {
    const labels = diagnosisProgress(until(run18.events, "report_delta")).done.map((s) => s.done);
    assert.deepEqual(labels.slice(-3), ["Looked at the history of “Order confirmation is delivered” (it failed 5 of the last 13 times)", "Worked out what went wrong", "Double-checked the evidence"]);
    assert.equal(diagnosisProgress(until(run18.events, "report_delta")).current?.now, "Writing it up");
    assert.equal(diagnosisProgress(until(run18.events, "diagnosis_report")).finished, true);
  });

  test("at approval: what happened per test, what we did, and the plain approval card", () => {
    const html = page(run18, until(run18.events, "approval_requested"), "awaiting_approval");
    const view = defaultView(html);
    assert.ok(view.includes("Needs your approval"));
    assert.ok(view.includes("What happened"));
    assert.ok(view.includes("Total with tax on half cent boundary What broke: The cart total with sales tax now comes out as 35.42 instead of 35.43"));
    assert.ok(view.includes("Order confirmation is delivered What broke: The order e-mail check failed once by chance"));
    assert.ok(view.includes("What we did Done: We prepared a one-line fix in the pricing code."));
    assert.ok(view.includes("Now: Waiting for your approval to open a draft pull request…"));
    assert.ok(view.includes("Approve this fix?"));
    assert.ok(view.includes("We'll open a draft pull request with a one-line change to the pricing code."));
    assert.ok(view.includes("Approve and open draft PR") && view.includes("Reject"));
    assertPlain(view, run18);
    // the diff and its checks: behind "See the exact change", collapsed
    assert.match(html, /<details class="group"><summary[^>]*>.*?See the exact change<\/summary>/);
    assert.ok(html.includes('aria-label="Proposed patch"'));
    // the status is stated once: no status pill in the run header any more
    assert.equal(text(html).split("Needs your approval").length - 1, 1);
  });

  test("Technical details is collapsed by default and holds everything technical, the full timeline included", () => {
    const html = page(run18, run18.events, "completed");
    const tech = technical(html);
    assert.match(tech, /^<details class="group\/tech">/, "collapsed: no open attribute");
    const body = text(tech);
    assert.ok(body.startsWith("Technical details"));
    for (const part of [
      "Investigation timeline",
      "tests/test_cart.py::test_total_with_tax_on_half_cent_boundary",
      "Regression",
      "high confidence",
      "Why not the others?",
      "Draft PR #1",
      " AI calls · ",
    ]) {
      assert.ok(body.includes(part), `Technical details has ${part}`);
    }
    // the whole timeline: one row per event (the streamed summary's deltas are replaced by the report)
    const rows = (tech.match(/<li class="grid grid-cols-\[2\.75rem/g) ?? []).length;
    const deltas = run18.events.filter((e) => e.type === "report_delta").length;
    assert.equal(rows, run18.events.length - deltas);
    // the run's ids moved here from the header
    const sha = String(run18.events.find((e) => e.type === "run_summary")?.payload.head_sha);
    assert.ok(tech.includes(sha.slice(0, 7)));
  });

  test("the reader's choice is remembered in localStorage, and storage errors never break the page", () => {
    const store = new Map<string, string>();
    const listeners: string[] = [];
    const fakeWindow = {
      localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => void store.set(k, v) },
      dispatchEvent: (e: Event) => void listeners.push(e.type),
    };
    Object.assign(globalThis, { window: fakeWindow });
    try {
      assert.equal(readOpen(), false); // nothing stored: collapsed
      writeOpen(true);
      assert.equal(readOpen(), true);
      writeOpen(false);
      assert.equal(readOpen(), false);
      assert.equal(listeners.length, 2);

      fakeWindow.localStorage = {
        getItem: () => {
          throw new Error("SecurityError");
        },
        setItem: () => {
          throw new Error("QuotaExceededError");
        },
      };
      assert.equal(readOpen(), false);
      assert.doesNotThrow(() => writeOpen(true));
    } finally {
      Reflect.deleteProperty(globalThis, "window");
    }
  });
});

// ---------------------------------------------------------------- C: read-only

describe("C: read-only repositories", () => {
  test("a regression shows the exact message, Copy, Download .patch, the hint and the not-verified label", () => {
    const html = page(readOnly, readOnly.events, "completed");
    const view = defaultView(html);
    assert.ok(
      view.includes(
        "I don't have write access to this repository, so I can't open a pull request or re-run its checks. " +
          "Here's the fix I'd suggest. It passes all safety checks but hasn't been tested by your CI yet. " +
          "Apply it and let your CI confirm.",
      ),
    );
    assert.ok(view.includes("Suggested, not verified by CI"));
    assert.ok(view.includes("Copy") && view.includes("Download .patch"));
    assert.ok(view.includes("Apply with: git apply ci-fix.patch"));
    assert.ok(!view.includes("Approve"), "no approval buttons in read-only mode");
    assert.ok(view.includes("We prepared a one-line fix in the pricing code, but didn't apply it."));
    assert.equal(PATCH_FILE, "ci-fix.patch");
  });

  test("the downloaded .patch is a unified diff that git apply accepts", () => {
    const fix = readOnly.events.find((e) => e.type === "fix_generated");
    const diff = String(fix?.payload.diff ?? "");
    assert.ok(diff.startsWith("--- a/shop/pricing.py\n+++ b/shop/pricing.py\n@@ "));
    const dir = mkdtempSync(path.join(tmpdir(), "ci-fix-"));
    try {
      const git = (...args: string[]) =>
        execFileSync("git", ["-c", "core.autocrlf=false", ...args], { cwd: dir, encoding: "utf8" });
      git("init", "-q");
      for (const [file, content] of Object.entries(readOnly.original_files)) {
        mkdirSync(path.join(dir, path.dirname(file)), { recursive: true });
        writeFileSync(path.join(dir, file), content);
      }
      writeFileSync(path.join(dir, PATCH_FILE), patchText(diff));
      git("apply", "--check", PATCH_FILE); // throws if git refuses it
      git("apply", PATCH_FILE);
      const patched = readFileSync(path.join(dir, "shop/pricing.py"), "utf8");
      assert.ok(patched.includes("rounding=ROUND_HALF_UP") || patched.includes("ROUND_HALF_UP)"));
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test("a non-Python regression is explained, with no patch and no buttons", () => {
    const upTo = until(readOnly.events, "diagnosis_report");
    const last = upTo[upTo.length - 1].seq;
    const tests = ["tests/cart.test.js::total with tax"];
    const events: InvestigationEvent[] = [
      ...upTo,
      {
        seq: last + 1,
        type: "actions_proposed",
        createdAt: null,
        payload: { kind: null, executable: false, tests: [], no_patch: tests, why: NO_PATCH_FOR_LANGUAGE, why_not: null, human_check: [] },
      },
      { seq: last + 2, type: "report", createdAt: null, payload: { ...upTo[upTo.length - 1].payload, verified_outcome: { outcome: "no_action", detail: NO_PATCH_FOR_LANGUAGE } } },
    ];
    const view = defaultView(page(readOnly, events, "completed"));
    assert.ok(view.includes(NO_PATCH_FOR_LANGUAGE));
    assert.ok(!view.includes("Download .patch") && !view.includes("Approve") && !view.includes("Suggested fix"));
  });
});

// ---------------------------------------------------------------- D: the final state

describe("D: after the flaky-noise step and a green re-run, everything ends on the final state", () => {
  test("the Action section's title is the final state, with the history as completed steps", () => {
    const action = deriveAction(run18.events);
    assert.equal(actionTitle(action), "Done: draft PR #1 opened and verified by GitHub's checks");
    const tech = text(technical(page(run18, run18.events, "completed")));
    assert.ok(tech.includes("Action Done: draft PR #1 opened and verified by GitHub's checks"));
    assert.ok(tech.includes("How it got there"));
    assert.ok(tech.includes("Partly passed: CI on the draft PR (attempt 1): Fix verified; CI is red only because of a known-flaky test"));
    assert.ok(tech.includes("Passed: Re-run of the PR's failed jobs: Verified by CI: passed on re-run"));
    assert.ok(!tech.includes("needs your approval"), "no stale approval prompt after the final state");
  });

  test("the result sentence ends on the verified state; status line and story agree", () => {
    const findings = deriveFindings(run18.events);
    assert.equal(findings.plainOutcome, "Fix verified: PR #1's checks are green (the randomly failing check passed when re-run).");
    const view = defaultView(page(run18, run18.events, "completed"));
    assert.ok(view.includes("Fixed and verified"));
    assert.ok(view.includes("Result Fix verified: PR #1's checks are green (the randomly failing check passed when re-run)."));
    assert.ok(view.includes("Open draft PR #1"));
    const did = whatWeDid(run18.events, findings.cards).done.map((s) => s.text);
    assert.deepEqual(did, [
      "We prepared a one-line fix in the pricing code.",
      "We opened draft PR #1 with the fix.",
      "GitHub's checks showed the fix works, but a check that fails at random failed too.",
      "We ran the checks again.",
      "The check that fails at random passed this time.",
    ]);
    assertPlain(view, run18);
  });
});

// ---------------------------------------------------------------- E: environment failures

describe("E: an environment failure on a branch with no green run", () => {
  test("the plain view names requirements.txt, the pin and the latest version; no fix is offered", () => {
    const html = page(env, env.events, "completed");
    const view = defaultView(html);
    assert.ok(view.includes("The “Install” step"));
    // "What to do" tells the user directly what to change; where it came from is its own line
    assert.ok(view.includes("What to do: Change the pytest pin in requirements.txt to a version that exists (latest: 9.2.0)."), view);
    assert.ok(view.includes("Where it came from: the change “build: bump pytest”, compared with main (this branch has no passing run)."));
    assert.ok(!view.includes("Specifically:"), "the instruction is not repeated");
    assert.ok(!/explain the setup|the report also/i.test(text(html)), "never 'explain the setup problem' or 'the report also says'");
    assert.ok(view.includes("We didn't change anything: this is a setup problem, not a code problem."));
    assert.ok(!view.includes("Approve") && !view.includes("Download .patch") && !view.includes("Suggested fix"));
    // the commit and the comparison are in the technical details
    const tech = text(technical(html));
    assert.ok(tech.includes("requirements.txt changed (compared with main (this branch has no passing run)): +pytest==99.0.0 in eeeeeee (build: bump pytest)"));
    assert.ok(tech.includes("pip found no pytest==99.0.0; the latest available is 9.2.0"));
    assert.ok(tech.includes("Action Change the pytest pin in requirements.txt to a version that exists (latest: 9.2.0)."), "the card's action");
  });

  test("progress says the branch never passed, so it compared with main", () => {
    const labels = diagnosisProgress(env.events).done.map((s) => s.done);
    assert.ok(labels.includes("Checked what changed compared with main (this branch has never passed)"), labels.join(" | "));
  });
});

let saved: PropertyDescriptor | undefined;
beforeEach(() => {
  saved = Object.getOwnPropertyDescriptor(globalThis, "window");
});
afterEach(() => {
  if (saved) Object.defineProperty(globalThis, "window", saved);
});

describe("bugs from the live run", () => {
  test("What we did: a step written twice (two processes ran it) shows once, never as 'a second fix'", () => {
    const findings = deriveFindings(run18.events);
    const once = whatWeDid(run18.events, findings.cards).done.map((s) => s.text);
    const repeated = new Set(["fix_generated", "approval_requested", "approval_decided", "action_executed", "verification_result"]);
    const twice = run18.events.flatMap((e) => (repeated.has(e.type) ? [e, { ...e, seq: e.seq + 1000 }] : [e]));
    const did = whatWeDid(twice, findings.cards).done.map((s) => s.text);
    assert.deepEqual(did, once);
    assert.ok(!did.some((t) => t.includes("second fix")), did.join(" | "));
  });

  test("What we did: a real second attempt is still 'a second fix'", () => {
    const fix = run18.events.find((e) => e.type === "fix_generated" && e.payload.ok === true);
    assert.ok(fix);
    const second = { ...fix, seq: 9999, payload: { ...fix.payload, attempt: 2 } };
    const did = whatWeDid([...run18.events, second], deriveFindings(run18.events).cards).done.map((s) => s.text);
    assert.equal(did.filter((t) => t.includes("a second fix")).length, 1, did.join(" | "));
  });

  test("tool-result rows show the full summary and never the model's truncation mark", () => {
    const html = page(env, env.events, "completed");
    const row = env.events.find((e) => e.type === "tool_result" && e.payload.by === "verifier" && e.payload.tool === "compare_commits");
    assert.ok(row);
    const summary = String(row.payload.summary);
    assert.ok(summary.length > 300, "the long no-green-run summary is not cut");
    assert.ok(text(technical(html)).includes(text(summary)));
    assert.ok(!html.includes("[truncated:"));
    // an event stored before the fix still carries the mark: it is not shown
    const old = env.events.map((e) =>
      e.seq === row.seq
        ? { ...e, payload: { ...e.payload, summary: `${summary.slice(0, 300)}\n...[truncated: 77 more characters]`, payload: '{"a": 1}\n...[truncated: 9 more characters]' } }
        : e,
    );
    assert.ok(!page(env, old, "completed").includes("truncated:"));
  });

  test("Resume is offered once interrupted, and is disabled while a resume is in progress", () => {
    const events: InvestigationEvent[] = [
      ...until(run18.events, "run_summary"),
      { seq: 500, type: "interrupted", payload: { message: "The server running this investigation stopped." }, createdAt: "2026-12-14T10:00:00Z" },
    ];
    const html = page(run18, events, "interrupted");
    assert.ok(html.includes("Resume from last checkpoint"));
    const button = html.match(/<button[^>]*>(?:(?!<\/button>)[\s\S])*Resume from last checkpoint/)?.[0] ?? "";
    assert.ok(button && !button.includes('disabled=""'), "enabled before a click");
    const resuming = renderToStaticMarkup(<ResumeControl investigationId="x" onResumed={() => {}} initiallyResuming />);
    assert.ok(/<button[^>]*disabled=""[^>]*>[\s\S]*Resuming…/.test(resuming), resuming);
    // still running elsewhere: no interrupted event, so no Resume
    assert.ok(!page(run18, until(run18.events, "run_summary"), "running").includes("Resume from last checkpoint"));
  });
});

describe("timeline numbering", () => {
  test("only the rows actually shown are numbered, #1..#N without gaps (merged summary deltas take no number)", () => {
    for (const name of ["run18_read_only", "run18_noise_then_green", "env_failure"]) {
      const f = fixture(name);
      const html = page(f, f.events, "completed");
      const numbers = [...html.matchAll(/tabular-nums">#(\d+)<\/span>/g)].map((m) => Number(m[1]));
      assert.ok(numbers.length > 0, name);
      assert.deepEqual(numbers, numbers.map((_, i) => i + 1), name);
      if (f.events.some((e) => e.type === "report_delta")) assert.ok(numbers.length < f.events.length, name);
    }
  });
});
