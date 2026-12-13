# Deploying

Backend on **Render**, frontend on **Vercel**, database on **Neon**. This file only prepares the deploy; nothing here has been deployed yet.

The backend reads its settings from environment variables. A `.env` file is optional and is only used locally; Render injects the variables directly (covered by `backend/tests/test_config.py`).

## 1. Backend on Render

1. Render dashboard → **New** → **Web Service** → connect the GitHub repository.
2. Settings:

   | Setting | Value |
   |---|---|
   | Name | `ci-investigator-api` (any name; it becomes `https://<name>.onrender.com`) |
   | Region | **Singapore** |
   | Branch | `main` |
   | Root Directory | `backend` |
   | Runtime | Python 3 |
   | Build Command | `pip install -r requirements.txt` |
   | Start Command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT` |
   | Instance type | Free |
   | Health Check Path | `/health` |

   Linux needs no custom event loop. `run_dev.py` is only for local Windows runs; don't use it on Render.
3. **Environment variables** (Environment tab):

   | Key | Value |
   |---|---|
   | `PYTHON_VERSION` | `3.13.3` |
   | `GITHUB_READ_TOKEN` | read-only token (public repos) |
   | `GITHUB_WRITE_TOKEN` | fine-grained token scoped to the demo repo only |
   | `DEMO_REPO` | `PranjalRathi1/ci-investigator-demo` |
   | `DATABASE_URL` | the Neon **direct** (non-pooled) connection string, ending in `?sslmode=require` |
   | `FRONTEND_ORIGIN` | `http://localhost:3000` for now; set to the Vercel URL in step 3 |
   | `MCP_INTERNAL_TOKEN` | **required**: a long random string (`python -c "import secrets; print(secrets.token_urlsafe(32))"`). Guards `/mcp`; the app refuses to start on Render without it |
   | `OPENAI_API_KEY` | **required** for the agent: your OpenAI key |
   | `OPENAI_MODEL` | **required**: `gpt-6-luna` (the only place the model is named) |
   | `ALLOW_LIVE_LLM` | `true` to let the agent call OpenAI. Any other value (or unset) refuses every AI call: the kill switch |
   | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | optional: tracing. Without the keys, tracing is off and a warning is logged at startup |
   | `MCP_URL` | optional: leave unset. Defaults to `http://127.0.0.1:$PORT/mcp` (Render sets `PORT`) |
   | `MAX_TOKENS_PER_INVESTIGATION`, `MAX_LLM_CALLS_PER_INVESTIGATION`, `MAX_TOOL_CALLS_PER_INVESTIGATION` | optional: `60000`, `10`, `10` (the token cap covers diagnosis + fix stage) |
   | `FIX_STAGE_RESERVE_TOKENS` | optional: `20000`, the part of the per-investigation cap the diagnosis may not use, kept for generating a fix |
   | `DAILY_TOKEN_LIMIT` | optional: `500000` tokens per UTC day; over it, new investigations get 429 |
   | `MAX_OUTPUT_TOKENS_AGENT_STEP`, `MAX_OUTPUT_TOKENS_DIAGNOSE`, `MAX_OUTPUT_TOKENS_SUMMARY`, `MAX_OUTPUT_TOKENS_FIX` | optional: `1000`, `2500`, `1500` (summary + plain-language lines), `2000`. Each cap includes the model's hidden reasoning tokens, so don't size it for the visible answer alone |
   | `REASONING_EFFORT_AGENT`, `REASONING_EFFORT_DIAGNOSE`, `REASONING_EFFORT_SUMMARY`, `REASONING_EFFORT_FIX` | optional: `low`, `low`, `lowest`, `low`. Values: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, or `lowest` (the lowest level `OPENAI_MODEL` supports: `none` for gpt-6-luna, which does not accept `minimal`). An unsupported level stops the investigation at its first AI call with a message listing the supported ones |
   | `MAX_ACTIONS_PER_DAY`, `MAX_ACTIONS_PER_IP_PER_DAY` | optional: `10` approved actions per UTC day in total, `3` per client IP in 24 h. Over a cap, Approve answers 429 and nothing is executed |
   | `RATE_LIMIT_PER_HOUR`, `RATE_LIMIT_PER_DAY`, `MAX_CONCURRENT_INVESTIGATIONS` | optional: `5`, `15`, `2` |
   | `OPENAI_PRICE_INPUT_PER_1M`, `OPENAI_PRICE_CACHED_INPUT_PER_1M`, `OPENAI_PRICE_OUTPUT_PER_1M` | optional: USD per 1M tokens, for the cost estimate. Unset = no cost shown |

4. **Create Web Service.** When the deploy is live, check it:
   ```
   curl https://<name>.onrender.com/health
   ```
   It should return `{"ok":true}`. The first request after an idle period can take up to a minute, because the free instance sleeps after about 15 minutes without traffic.

## 2. Frontend on Vercel

1. Vercel dashboard → **Add New** → **Project** → import the same GitHub repository.
2. Settings:

   | Setting | Value |
   |---|---|
   | Root Directory | `frontend` |
   | Framework Preset | Next.js (detected) |
   | Build / Output / Install | defaults (`next build`, `npm install`) |

3. **Environment variable:**

   | Key | Value |
   |---|---|
   | `NEXT_PUBLIC_API_URL` | `https://<name>.onrender.com` (no trailing slash) |

   `NEXT_PUBLIC_*` values are built into the JavaScript bundle, so a change only takes effect after a redeploy.
4. **Deploy.** Note the production URL, e.g. `https://ci-investigator.vercel.app`.

## 3. Allow the frontend on the backend (CORS)

On Render → Environment, set:

```
FRONTEND_ORIGIN=http://localhost:3000,https://ci-investigator.vercel.app
```

The value is a comma-separated list: no spaces needed, no trailing slashes, exact origins. Preview deployments have their own URLs; add one only if you need it.

## 4. Redeploy the backend

Saving an environment variable on Render offers **Save, rebuild, and deploy**; use it, or run **Manual Deploy → Deploy latest commit**. CORS origins are read at startup, so the backend must restart to pick up the change.

## Order of operations

1. Deploy the backend (section 1) and confirm `/health`.
2. Deploy the frontend (section 2) with `NEXT_PUBLIC_API_URL` pointing at the backend.
3. Set `FRONTEND_ORIGIN` on Render to include the Vercel URL (section 3).
4. Redeploy the backend (section 4).

## Check the live deploy

- Open the Vercel URL. Under the URL field it should say "Server online", or show the "Waking up the server…" notice for up to a minute and then switch to "Server online".
- Click a demo run, then **Investigate**. The timeline should stream started → run_summary → failed_step → log_excerpt → ingest_done.
- If the browser console shows a CORS error, `FRONTEND_ORIGIN` does not exactly match the Vercel origin (scheme, host, no trailing slash), or the backend was not redeployed after it changed.

## Notes

- A running investigation is cancelled when Render restarts or sleeps the instance; it is recorded as `interrupted`, never left on `running`.
- A local server and Render may share the database: each investigation is leased to the process running it (heartbeat every 10 s), and another process takes it over only after 60 s without a heartbeat. See NOTES.md, "two server processes ran the same investigation".
- Never commit tokens or the database URL. They live only in the Render and Vercel dashboards and in the local, gitignored `backend/.env`.
