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
   | `OPENAI_API_KEY`, `OPENAI_MODEL`, `LANGFUSE_*` | optional for now; add them when the agent step needs them |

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
- Never commit tokens or the database URL. They live only in the Render and Vercel dashboards and in the local, gitignored `backend/.env`.
