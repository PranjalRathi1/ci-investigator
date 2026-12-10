# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users
Software engineers whose GitHub Actions run just went red. They are mid-task, slightly annoyed, and want to know fast what broke, why, and what to do, and they want to verify the answer themselves before trusting it. When their needs conflict with other audiences (for example reviewers watching the 15 Dec 2026 demo video, recorded at about 1080p), the live engineer wins; the UI must still read clearly in a 1080p screen recording.

## Product Purpose
CI Failure Investigator investigates a failed GitHub Actions run. The user pastes a run URL; an AI agent works through it step by step (run summary, failed step, scoped log excerpt, then diagnosis), shows the evidence for each conclusion, and asks permission before taking any action. Success: the engineer knows within seconds what failed and can check the evidence behind every claim.

## Positioning
Evidence first, agent second. Every conclusion is tied to concrete evidence (log lines, test ids, commits), confidence is set by deterministic rules that the LLM cannot raise, and nothing is changed without explicit approval. Actions (re-run failed jobs, open a draft fix PR) are only ever possible on one demo repository; every other public repository is investigated read-only.

## Operating Context
- Used next to GitHub: the user arrives with a run URL copied from the Actions tab, and follows links back to the run, the job log and the commit.
- An investigation streams in live over server-sent events; a refresh or reconnect must show the same state.
- The backend runs on free hosting that sleeps when idle, so the first request after a pause can take up to a minute.

## Capabilities and Constraints
- Classifications, per failing test (not per run): regression, flaky, suspected_flaky, environment (out of scope), insufficient_evidence.
- Modes: "actionable" only for the demo repo; "read_only" for any other public repo.
- Investigation statuses: queued, running, awaiting_approval, waiting_ci, completed, failed, stopped, interrupted. The user can Stop a queued or running investigation.
- Event types grow over time (the agent will add new ones); the UI must render unknown event types without breaking.
- Fixes are draft PRs only, never merged, at most 2 attempts.
- Stack: Next.js (App Router) + TypeScript + Tailwind, hosted on Vercel; FastAPI backend on Render.
- Light and dark themes, following the OS setting.

## Brand Commitments
Name: "CI Failure Investigator". No logo and no required colours.
Binding constraints from the user: a precise instrument, not a marketing site and not an "AI app". No hero section, gradients, glassmorphism, glowing borders, purple/indigo "AI" palette, sparkle or magic icons, emoji as icons, nested cards or decorative animation. Neutral base plus one accent. Status colours carry meaning only: red = failure, green = verified/passed, amber = needs attention/approval, grey = neutral/info.

## Evidence on Hand
Three real failed runs on the demo repo (PranjalRathi1/ci-investigator-demo): a regression plus a flaky failure (run 48623161495), a flaky test (run 48621408308) and an environment failure (run 48623197921). No testimonials, customers or benchmarks exist; none may be invented.

## Product Principles
1. The answer first: the most important fact on each screen is readable in two seconds.
2. Show the evidence behind every claim, in the form engineers already trust (log lines, test ids, SHAs).
3. Never act without asking; make the approval point unmistakable.
4. Calm under failure: red means failure and nothing else.

## Accessibility & Inclusion
Visible focus states, WCAG AA contrast in both themes, fully keyboard-usable.
