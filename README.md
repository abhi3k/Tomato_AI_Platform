# Tomato AI Platform

Tomato provides an OpenAI-compatible FastAPI gateway, a Next.js dashboard, a
PostgreSQL/pgvector semantic cache, Redis-backed limits and resilience, and a
customer-support reference agent. The gateway supports Groq and Gemini. Vercel
deploys the gateway and frontend as separate services behind one origin; Neon
and Upstash provide managed storage.

## Configuration

Copy `.env.example` to `.env` and set `DATABASE_URL`, `REDIS_URL`,
`GROQ_API_KEY`, and `GEMINI_API_KEY`. The database URL must use
`postgresql+asyncpg` and TLS (`ssl=require`); the Redis URL should use Upstash's
`rediss://` connection string. `GEMINI_API_KEY` is used for Gemini chat and
`gemini-embedding-2` semantic-cache embeddings (768 dimensions).

`ENABLE_EVAL_HOOKS=true` enables the unauthenticated development endpoint
`POST /api/eval/team`; turn it off in production. `CACHE_SIMILARITY_THRESHOLD`
defaults to `0.92`. The dashboard uses same-origin API URLs unless
`NEXT_PUBLIC_API_URL` is explicitly set.

## Run locally

Use Python 3.11+ and Node.js 20+. Provide a reachable PostgreSQL database with
the `vector` extension and a Redis-compatible service; Neon and Upstash can be
used for local development, or use services managed separately from the app.
No database connection changes in Python files are needed: configure
`DATABASE_URL` and `REDIS_URL` in the process environment. Export the values
from `.env` into the shell (PowerShell example):

```powershell
$env:DATABASE_URL = "postgresql+asyncpg://user:password@host/database?ssl=require"
$env:REDIS_URL = "rediss://default:password@host:6379"
$env:GROQ_API_KEY = "..."
$env:GEMINI_API_KEY = "..."
$env:ENABLE_EVAL_HOOKS = "true"
```

Initialize the schema once, then run the gateway:

```powershell
python -m gateway.db.init_db
uvicorn gateway.main:app --reload --env-file .env --host 127.0.0.1 --port 8000
```

In another terminal, run the dashboard. Its Next.js rewrites proxy `/api/` and
`/v1/` to the local gateway when `NEXT_PUBLIC_API_URL` is unset:

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:3000`. With `ENABLE_EVAL_HOOKS=true`, create a team key
using `POST http://localhost:8000/api/eval/team`; use that key in the
dashboard. Eval datasets accept 1–10 examples so comparisons can finish within
a serverless function's execution window.

## Deploy to Vercel in three steps

Vercel Services currently provides the shared-origin Next.js + FastAPI
deployment in `vercel.json`. It is a Vercel Beta feature and uses Vercel's
native Python and Next.js services rather than `@vercel/python` route handlers.

1. **Connect the repository.** Import this repository as a Vercel project and
   enable Vercel Services if prompted. Keep the project root at the repository
   root. `vercel.json` builds `gateway.main:app` from the Python service and
   `frontend/` as the Next.js service; `/v1/*` and `/api/*` route to the gateway
   before the catch-all route to the frontend.
2. **Set environment variables.** In Vercel Project Settings → Environment
   Variables, add `DATABASE_URL`, `REDIS_URL`, `GROQ_API_KEY`, and
   `GEMINI_API_KEY`. Add `CACHE_SIMILARITY_THRESHOLD=0.92` if you want to
   override its default. Set `ENABLE_EVAL_HOOKS=false` in production and leave
   `NEXT_PUBLIC_API_URL` unset for same-origin routing.
3. **Initialize and deploy.** Before using the deployment, run
   `python -m gateway.db.init_db` once with the same Neon `DATABASE_URL` in your
   local environment. Then deploy from Vercel or run `vercel deploy`. The
   gateway function has a 300-second maximum duration; eval work is scheduled
   with FastAPI `BackgroundTasks` and is limited to 10 dataset items.

The reference agent is a separate local CLI/web client; set its
`GATEWAY_BASE_URL` to `https://<your-deployment>.vercel.app/v1` to exercise the
deployed gateway. Its SQLite orders database remains local to the agent.

## Semantic cache, limits, and pricing

Only non-streaming text requests without tools or a JSON output format use the
semantic cache. Gemini embeddings are generated from the PII-redacted messages
and stored as 768-dimensional pgvector vectors. `CACHE_SIMILARITY_THRESHOLD`
defaults to `0.92`; `SEMANTIC_CACHE_TTL_SECONDS` defaults to `86400`. A schema
upgrade from a different vector size clears incompatible cache entries.

Redis stores per-key RPM counters and per-team token/spend totals. Team budgets
are enforced using `budget_inr`. `MODEL_PRICING_INR_PER_1M` can override
estimated input/output model prices with a JSON object such as:

```json
{"llama-3.3-70b-versatile":{"input":50.15,"output":67.15}}
```

Gemini costs default to zero unless configured. Redis Stream events are
published to `tomato:traces` after the response; the gateway also persists
traces directly to PostgreSQL.

## Reference agent

See [reference-agent/README.md](./reference-agent/README.md) for the CLI,
browser UI, refund scenarios, and verification that tool-call turns appear in
the gateway's trace API.
