# CI Failure Investigator

An AI agent that works out why a GitHub Actions run failed, proposes one justified fix or re-run, and proves the result with the real CI.

[Live app](https://ci-investigator.vercel.app) · [Backend health](https://ci-investigator.onrender.com/health) · [Demo repository](https://github.com/PranjalRathi1/ci-investigator-demo)

> The backend runs on Render's free tier. The first request after it has been idle can take about 50 s while it wakes up.

---

## What it does

You paste the URL of a failed GitHub Actions run. The agent reads the failed step's log, the test history and the code changes since the last green run. For **each failing test** it decides whether it is a **regression** (a code change broke it), **flaky** (it fails at random), an **environment** problem (setup or a dependency) or **unclear**. For a regression it names the culprit commit and file. It then proposes **one** justified action: a draft fix PR or a re-run. It waits for your approval, runs the action, and checks the result against the **real CI run**. If the first fix still fails, it tries once more. Otherwise it hands over to a person.

**This is not a chatbot.** It plans and calls tools to collect evidence. Deterministic Python rules then check its claims, and they can only lower its confidence, never raise it. It acts only after explicit human approval, and only GitHub's checks decide whether the action worked.

## Try it in 60 seconds

Open the [live app](https://ci-investigator.vercel.app) and click one of the three demo runs (all from the [demo repository](https://github.com/PranjalRathi1/ci-investigator-demo)):

| Button | What you should see |
|---|---|
| **Regression + flaky** | One run, two verdicts. `test_cart` is a **regression** (high): `shop/pricing.py` changed since the last green run and is linked through `test_cart.py → shop/cart.py → shop/pricing.py`. `test_notifications` is **flaky** (high): it passed and failed on the same commit. The plan is one draft fix PR, with the flaky test "watched in the fix PR's CI". Approve it and the agent opens the PR, then waits for its checks. |
| **Flaky test** | **Flaky** (high). The plan is to re-run the failed jobs. After approval it re-runs them and reports whether the test passed this time. |
| **Environment failure** | **Environment** (high), verified live: pip could not find `pytest==99.0.0` (latest available: 9.2.0). The report names `requirements.txt` and the commit "build: bump pytest", and no action is taken: the run is handed over with the instruction "Change the pytest pin in requirements.txt to a version that exists (latest: 9.2.0)." |

**Any other public repo** works too, read-only. You get the full diagnosis and, for a Python regression, a **suggested patch** labelled "Suggested, not verified by CI", with Copy, "Download .patch" and `git apply` instructions. Write actions (draft PRs, re-runs) only run on the demo repository.

## Tested on a real project: psf/requests

[psf/requests run 47872146660](https://github.com/psf/requests/actions/runs/47872146660), investigated read-only.

- **What happened:** one test, `test_https_warnings`, errored during fixture setup. The test helper `trustme` creates a certificate that a newer `cryptography` release rejects (`ValueError: general_names must be a non-empty list`). The only change since the last green run was a ruff pre-commit bump, with no Python files.
- **Verdict:** **environment, medium confidence**, from the rule "error raised inside an installed package; project code unchanged". The rule detail reads "raised inside cryptography (called from trustme)".
- **Action:** the bump commit was not blamed, and no fix or re-run was offered. The run was handed over with: *"Pin cryptography to a version that worked, or upgrade the helper (trustme)."*
- **Cost:** ~11.7k tokens, ~$0.0010.
- **Robustness:** GitHub API errors during the run (a network error and 404s) were handled without failing the investigation.

## How it works

```mermaid
flowchart LR
  UI["Next.js UI<br/>(Vercel)"] <-->|"REST + SSE"| API["FastAPI<br/>(Render)"]
  API --> G["LangGraph agent"]
  G -->|"5 read-only tools"| MCP["MCP server at /mcp<br/>(GitHub read token)"]
  G --> R["Evidence rules<br/>(pure Python)"]
  R --> A["Action stage:<br/>propose one action"]
  A --> I{{"Approval interrupt"}}
  I -->|approve| X["Draft PR / re-run<br/>(write token, demo repository only)"]
  X --> V["CI verification<br/>(real GitHub checks)"]
  V -->|"still failing, attempt 1"| A
  V -->|"verified / hand over"| API
  G -. checkpoints, caches,<br/>events, run lease .-> DB[("Postgres (Neon)")]
  G -. traces .-> LF["Langfuse"]
```

1. **Ingest:** fetch the run, find the failed step of each failed job, and take a redacted log excerpt scoped to that step.
2. **Agent loop:** the LLM calls our own MCP tools (`get_failed_run_summary`, `get_log_excerpt`, `compare_commits`, `get_file_snippet`, `get_test_history`) to collect evidence.
3. **Diagnose:** one structured-output call proposes a classification per failing test.
4. **Evidence gate:** Python rules check each proposal against the tool data. They fetch any missing facts themselves and record every check as ✓/✗ with the observed fact.
5. **Summarize:** a streamed summary plus an "In simple terms" line per test.
6. **Act:** propose one action → pause for approval → execute → poll the real CI → verified, retry once, or hand over.

**Core principle: the LLM proposes, Python rules decide, and the rules can only lower confidence, never raise it.**

### Evidence rules (`backend/app/rules/evidence.py`)

| Verdict | When |
|---|---|
| **environment** (high) | The failed step ran before any test, or the excerpt shows an install/setup error (pip resolution, registry/network, disk full, …). Always wins. |
| **environment** (medium) | Only when the AI proposed environment. Tests ran, the error was raised inside an installed package (site-packages, a Python installation), no project file linked to the test changed since the last green run, the test passed 3+ runs in a row before, and it never passed and failed on one commit. |
| **regression** (high) | A last green run exists; the suspected file changed **functionally** since then (AST compare, so docstring/comment-only edits do not count); the file is in the traceback or imported by the test (followed up to 3 imports deep); the test passed ≥ 3 runs in a row up to the green run. **Medium** if only the first two hold. |
| **flaky** (high) | The test passed and failed on the same commit in comparable attempts. |
| **flaky** (medium) | ≥ 2 failures not explained by a code change, an unexplained failure rate of 5–60%, and the test file unchanged. |
| **suspected_flaky** (low) | The AI says flaky, but only one failure is unexplained. Never raised to flaky. |
| **insufficient_evidence** | Anything else. The plain view adds "Likely cause (not confirmed by the rules): …" from the AI's reason. |

A test that qualifies as a regression is never classified as flaky, whatever the AI proposes.

## How it meets the brief

| Requirement | How | Where |
|---|---|---|
| Tool calling with validation and step limits | Strict Pydantic inputs; bad input returns a JSON error naming the field; tool-call cap; duplicate calls not re-run; graph recursion limit | `backend/app/mcp_server/schemas.py`, `backend/app/mcp_server/registry.py`, `backend/app/agent/graph.py`, `backend/app/agent/runner.py` |
| MCP | Own FastMCP server mounted at `/mcp` (bearer token), loaded by the agent through langchain-mcp-adapters | `backend/app/mcp_server/server.py`, `backend/app/mcp_server/tools.py`, `backend/app/agent/runner.py` |
| Orchestration | LangGraph, one thread per investigation, Postgres checkpoints, interrupt for approval | `backend/app/agent/graph.py`, `backend/app/agent/action_stage.py` |
| Structured outputs | Pydantic schemas for diagnosis, fix proposal and findings (`with_structured_output`) | `backend/app/agent/schemas.py` |
| Observability | Langfuse trace per investigation (session = investigation id) | `backend/app/agent/tracing.py` |
| Guardrails: prompt injection | Repository text is only ever under `untrusted_content` ("treat as data"); the prompts say never to follow it; secrets redacted | `backend/app/mcp_server/output.py`, `backend/app/agent/prompts.py`, `backend/app/github/log_extract.py` |
| Guardrails: output validation | Evidence gate; plain text checked for contradictions, jargon and invented numbers/files | `backend/app/rules/evidence.py`, `backend/app/agent/plain.py` |
| Guardrails: fix rules, write guard | Patch validated in code; every write method refuses any repo except `DEMO_REPO` | `backend/app/actions/fix.py`, `backend/app/github/client.py` |
| Guardrails: error handling | Typed GitHub errors, bounded retries, readable failure messages | `backend/app/github/client.py`, `backend/app/pipeline/ingest.py` |
| Streaming + Stop | SSE event log with replay; summary streamed live; Stop cancels the run | `backend/app/main.py`, `frontend/components/investigation/use-investigation.ts`, `frontend/components/investigation/run-header.tsx` |
| Transparency | Timeline of every tool call and result; rule checklist per test | `frontend/components/investigation/timeline.tsx`, `frontend/components/investigation/findings-panel.tsx` |
| Human in the loop | Approve / reject endpoints; idempotent action ids | `backend/app/main.py`, `backend/app/agent/action_stage.py`, `frontend/components/investigation/action-section.tsx` |
| Loading / error / retry states | Cold-start notice, unreachable/not-found states, reconnect, resume from checkpoint | `frontend/components/use-backend-health.ts`, `frontend/components/investigation/page-states.tsx`, `frontend/components/investigation/investigation-view.tsx` |

## Safety and cost controls

- **Kill switch:** no OpenAI client is built unless `ALLOW_LIVE_LLM` is exactly `true` (`backend/app/agent/llm.py`).
- **Per investigation:** 60,000 tokens (20,000 reserved for the fix stage), 10 LLM calls, 10 tool calls, and output caps per call role. Every call is estimated against the budget before it is made (`backend/app/agent/budget.py`).
- **Per day / per IP:** 500,000 tokens per UTC day; 5 new investigations per IP per hour and 15 per day; at most 2 running at once.
- **Action caps:** 10 approved actions per day, 3 per IP.
- **Three cache layers:**
  1. Whole reports, replayed for 24 h.
  2. Tool results (immutable GitHub data never expires).
  3. OpenAI prompt caching on a stable prefix.
- **Fix rules (enforced in code on the computed diff):** ≤ 2 source files and ≤ 40 changed lines; no test or workflow files; no new or deleted files. The patched file must parse with `ast`, and signatures of touched functions must not change. Draft PR only, never merged, at most 2 attempts.
- **Write token** scoped to the demo repository only, plus a code-level write guard.
- **Run lease:** a heartbeat lease in Postgres means two server processes can never run the same investigation (`backend/app/agent/lease.py`).
- **Typical cost:** ~18–30k tokens, ~$0.002 per full demo investigation; ~$0.0004 for the environment demo; ~$0.001 for the psf/requests case.

## Key decisions and trade-offs

| Decision | Instead of | Why |
|---|---|---|
| `gpt-6-luna` (from `OPENAI_MODEL` only), reasoning effort set **per role** (agent/diagnose/fix `low`, summary `lowest`) | One default effort for every call | It is a reasoning model, and hidden reasoning counts against the output cap. At the default effort it once used the summary's whole budget and returned nothing. |
| LangGraph + Postgres checkpointer | A hand-written loop with in-memory state | Approval can take minutes and servers restart. A checkpointed thread resumes exactly where it stopped, so nothing is pushed twice. |
| Own MCP server mounted in-process at `/mcp` | GitHub's MCP server | GitHub's has dozens of tools, including writes. Ours exposes exactly 5 read-only tools with strict inputs and untrusted-content wrapping, on the read token only. |
| Rules decide the verdict | Trusting the LLM's classification | Verdicts drive actions (PRs, re-runs). Rules are deterministic, testable on recorded runs, and show their evidence. |
| Draft PRs only, never merge | Auto-merge after green CI | A person stays responsible for what lands. |
| Neon + Render + Vercel | Self-hosting | Free tiers and managed Postgres. The cost is a cold start on Render. |
| A separate database branch for local development | Sharing the production database | A local server and Render once resumed the same investigation in one shared database (see below). |
| Plain-language view first, technical details one click away | A technical dashboard | Most people want "what broke, what to do, is it fixed". The evidence stays available for whoever checks it. |

## Local setup (Windows PowerShell)

**Prerequisites:**
- Python 3.13.
- Node.js 20.9 or newer.
- Postgres, e.g. a Neon branch (recommended: a separate branch for development).
- An OpenAI API key.
- Two GitHub fine-grained tokens:
  - **Read token:** public repositories, read-only.
  - **Write token:** repository access limited to the demo repository only. Permissions: Actions read & write, Contents read & write, Pull requests read & write, Metadata read. No Workflows permission. The code also refuses any write outside `DEMO_REPO`.
- Optional: Langfuse keys.

**Backend:**
```powershell
cd backend
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env   # then fill it in
.venv\Scripts\python run_dev.py   # http://127.0.0.1:8000/health
```
`run_dev.py` uses a selector event loop because async psycopg cannot use Windows' default loop. On Linux, use `uvicorn app.main:app`.

**Frontend:**
```powershell
cd frontend
Copy-Item .env.example .env.local   # NEXT_PUBLIC_API_URL=http://127.0.0.1:8000
npm install
npm run dev   # http://localhost:3000
```

**Environment variables** (`backend/.env.example`):

| Variable | Purpose |
|---|---|
| `GITHUB_READ_TOKEN`, `GITHUB_WRITE_TOKEN`, `DEMO_REPO` | Read token for any public repo; write token and the one repo it may touch |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | The model is named only here |
| `ALLOW_LIVE_LLM` | Kill switch: must be exactly `true` to call OpenAI |
| `DATABASE_URL` | Postgres (Neon: the direct connection string with `?sslmode=require`) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | Optional tracing |
| `FRONTEND_ORIGIN` | Comma-separated CORS origins |
| `MCP_INTERNAL_TOKEN`, `MCP_URL`, `PORT` | Bearer token for `/mcp` (required in production), its URL, port |
| `MAX_TOKENS_PER_INVESTIGATION`, `FIX_STAGE_RESERVE_TOKENS`, `MAX_LLM_CALLS_…`, `MAX_TOOL_CALLS_…`, `DAILY_TOKEN_LIMIT` | Budgets |
| `MAX_OUTPUT_TOKENS_<ROLE>`, `REASONING_EFFORT_<ROLE>` | Output cap and reasoning effort per call role |
| `MAX_ACTIONS_PER_DAY`, `MAX_ACTIONS_PER_IP_PER_DAY`, `RATE_LIMIT_PER_HOUR`, `RATE_LIMIT_PER_DAY`, `MAX_CONCURRENT_INVESTIGATIONS` | Abuse limits |
| `OPENAI_PRICE_*_PER_1M` | For the "~$" cost estimate (unset = not shown) |

**Tests** (no network: fakes and recorded fixtures):
```powershell
cd backend; .venv\Scripts\python -m pytest -q
# optional: the lease SQL against a throwaway Postgres
$env:TEST_DATABASE_URL = "postgresql://postgres:test@127.0.0.1:55432/postgres"
.venv\Scripts\python -m pytest tests/test_lease_postgres.py
cd ..\frontend; npx tsc --noEmit; npm run lint; npm test; npm run build
```
Deployment steps are in [DEPLOY.md](DEPLOY.md).

## Known limitations

- **Python + pytest + GitHub Actions only.** Non-test failures (lint, type checks, coverage gates) are out of scope. Patches are Python-only, and a regression in another language gets an explanation without a patch.
- **Patches are limited by the fix rules** (2 files, 40 lines, no tests or workflows). Bigger fixes are handed over.
- **Write actions only on the demo repository.** The production path (not built) is a GitHub App installed per repo, giving a per-repo installation token.
- **The per-IP limits trust `X-Forwarded-For`**, which a client can spoof.
- **Render free tier:** cold starts, and a running investigation is interrupted when the instance restarts (it can be resumed from its checkpoint).
- **LLM wording varies between runs.** The rules guard the verdict, not the prose.
- **History window:** `get_test_history` looks at 25 completed runs by default (max 30). `compare_commits` searches one page of 100 runs for the last green run.
- **MCP SDK pinned to 1.30** because langchain-mcp-adapters requires `mcp<2`.
- **Repeated failed tool calls:** when the agent repeats a call that failed, it is answered "same call as before" rather than retried. The evidence gate fetches independently.
- **Import-resolver 404s:** the resolver may try to fetch imported names that are not local files. These 404s are harmless.
- **Not yet built:** linking each failing test to its assertion line, and hiding Retry for errors that cannot succeed (e.g. expired logs).
- **Gate latency:** a 22 s pause in one live run was not traced request by request. The waits found by timing the gate with injected latency were removed.

## How I used AI tools

- **Claude Code** wrote code and tests step by step from my instructions and `CLAUDE.md`, and added a build log entry to `NOTES.md` after each step.
- **Claude chat** helped with planning, design review and reviewing live runs.
- **My own work:** choosing the problem, designing the demo repository and its runs, designing the evidence rules, reviewing every step, and live testing.

### AI-generated code I had to fix

1. **The event stream never closed.**
   - *Problem:* only completed/failed/stopped counted as terminal, so the SSE stream kept polling.
   - *Found:* during the first end-to-end local run, when the run paused for approval and the stream never closed.
   - *Fix:* the stream ends cleanly on `interrupted` (the UI then offers Resume), and a reconnecting client resumes from `Last-Event-ID`.
2. **The summary was empty.**
   - *Problem:* `gpt-6-luna`'s hidden reasoning used the summary's whole output budget. The answer was `""` with finish_reason `length`.
   - *Found:* via Langfuse, after a first fix had addressed two other real bugs (marker parsing, a numbers check) that turned out not to be the live cause.
   - *Fix:* reasoning effort per role, caps with room for reasoning, reasoning tokens recorded, a "reasoning used the whole output budget" note, and one retry at the lowest effort.
3. **Two servers ran the same investigation.**
   - *Problem:* startup recovery resumed every `running` row, assuming its process was dead. A local server and a redeploying Render instance shared one database, so the timeline showed every step twice, including a second patch and a second approval request.
   - *Found:* live.
   - *Fix:* a heartbeat lease with an atomic claim (`claim_lease` in `backend/app/db/repo.py`). `tests/test_lease_postgres.py` ran against a throwaway Neon Postgres branch: 3 passed, including 4 concurrent claims on one stale row with exactly one winner.
4. **A real regression satisfied the flaky rule.**
   - *Problem:* `test_cart` failed on 2 of 18 commits with the test file unchanged, so "flaky" passed as soon as the AI said flaky.
   - *Found:* by running the agent on the demo repository's real CI history.
   - *Fix:* flaky rules count only failures that no code change explains, and a test that qualifies as a regression is never flaky.
5. **Docstring edits counted as code changes.**
   - *Problem:* a docstring-only edit to `shop/notifications.py` "explained" a flaky failure.
   - *Found:* on real run #7.
   - *Fix:* changes are compared as ASTs with docstrings removed.

The full list is in [NOTES.md](NOTES.md#ai-generated-code-i-had-to-fix).

## Project structure

```
backend/
  app/main.py            FastAPI app: investigations, SSE events, approve/reject, cancel, resume; mounts /mcp
  app/github/            GitHub client (retries, typed errors, write guard), log scoping + redaction
  app/mcp_server/        5 read-only MCP tools, test history, tool cache, untrusted-content envelope
  app/agent/             LangGraph graph, action stage, prompts, schemas, budget, caches, lease, tracing, plain text
  app/rules/evidence.py  The evidence gate: deterministic verdicts and confidence
  app/actions/           Action policy, fix validation, CI verification
  app/pipeline/ingest.py Run ingest and guarded execution
  app/db/                Postgres pool, schema.sql, queries
  scripts/               check_github, check_mcp, record_fixtures
  tests/                 pytest suite, fakes, recorded fixtures
frontend/
  app/                   Home page and investigation page (Next.js App Router)
  components/            Form, timeline, findings, story, approval, diff
  lib/                   API client, event parsing, plain-language story
  tests/                 node --test UI tests on fixtures exported from the real graph
DEPLOY.md · NOTES.md · CLAUDE.md
```
