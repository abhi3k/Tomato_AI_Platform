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
$env:GROQ_MODEL = "openai/gpt-oss-120b"
$env:GROQ_FAST_MODEL = "openai/gpt-oss-20b"
$env:GROQ_MODELS = "openai/gpt-oss-120b,openai/gpt-oss-20b"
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

Open `http://localhost:3000`. With `ENABLE_EVAL_HOOKS=true`, provision a
development team key with `POST http://localhost:8000/api/eval/team`; enter
that key in the dashboard. The dashboard does not create API keys.
Eval datasets accept 1–10 examples so comparisons can finish within a
serverless function's execution window.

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
   `GEMINI_API_KEY`, `GROQ_MODEL=openai/gpt-oss-120b`,
   `GROQ_FAST_MODEL=openai/gpt-oss-20b`, and
   `GROQ_MODELS=openai/gpt-oss-120b,openai/gpt-oss-20b`. These are active
   Groq model IDs; do not retain the retired Llama model IDs. Add
   `CACHE_SIMILARITY_THRESHOLD=0.92` if you want to override its default.
   Set `ENABLE_EVAL_HOOKS=false` in production and leave `NEXT_PUBLIC_API_URL`
   unset for same-origin routing.
3. **Initialize and deploy.** Before using the deployment, run
   `python -m gateway.db.init_db` once with the same Neon `DATABASE_URL` in your
   local environment. Then deploy from Vercel or run `vercel deploy`. The
   gateway function has a 60-second maximum duration; eval work is scheduled
   with FastAPI `BackgroundTasks` and is limited to 10 dataset items.

The reference agent is part of the gateway deployment. Its seeded `orders`
table lives in the same Neon Postgres database as the platform; gateway startup
creates the table/index if absent and seeds the four demo orders only when it
is empty. The dashboard's
**Refund Agent Playground** uses `GET /api/agent/orders`,
`POST /api/agent/chat`, and `POST /api/agent/reset`. The tools execute in the
gateway and every model turn calls its own `/v1/chat/completions` endpoint with
the team's bearer key. The browser UI and gateway traces therefore work on the
same Vercel origin without a local SQLite file.

To exercise the same deployed agent from the CLI, set `TOMATO_API_KEY` and
`GATEWAY_BASE_URL=https://<your-deployment>.vercel.app/v1`, then run
`python reference-agent/cli.py` or
`python reference-agent/run_scenarios.py`. The scenario runner resets the
shared demo orders before testing; do not run it against a shared demo database
while other users are testing.

## Semantic cache, limits, and pricing

Only non-streaming text requests without tools or a JSON output format use the
semantic cache. Gemini embeddings are generated from the PII-redacted messages
and stored as 768-dimensional pgvector vectors. `CACHE_SIMILARITY_THRESHOLD`
defaults to `0.92`; `SEMANTIC_CACHE_TTL_SECONDS` defaults to `86400`. A schema
upgrade from a different vector size clears incompatible cache entries.

Redis stores per-key RPM counters and per-team token/spend totals. Team limits
use `budget_inr` and the optional `token_budget`; both totals are also persisted
on the `teams` row. Missing team RPM defaults to 60; a null INR budget is
unlimited and a zero budget blocks requests. The dashboard reports lifetime
spend against the allocated budget. Streamed requests ask the provider to
include final usage counts and estimate tokens only if the provider omits them.

The configured rate card is in `gateway/pricing.py`; rates are INR per million
tokens and costs are rounded to six decimal places. `MODEL_PRICING_INR_PER_1M`
can override rates with a JSON object such as:

```json
{"openai/gpt-oss-120b":{"input_inr_per_1m":50.0,"output_inr_per_1m":67.0}}
```

The card includes explicit Groq and Gemini rates plus a non-zero default
fallback. Redis Stream events are published to `tomato:traces` after the
response; the gateway also persists split and total token counts and cost to
PostgreSQL traces.

## Load Test & Gateway Overhead (G2)

Run the in-process benchmark from the repository root:

```powershell
python scripts/load_test.py --in-process
```

It sends 100 streaming requests with a maximum of 50 concurrent requests
through the FastAPI app using `httpx.ASGITransport`, mocked Redis/Postgres, and
a deterministic provider that waits 15 ms and 20 ms between stream chunks.
Total latency is measured client-side. Gateway overhead is calculated per
successful request as client-observed total latency minus the measured
mock-provider stream duration. The CLI exits non-zero when the in-process
gateway-overhead p95 is not below 50 ms. Live `--url` mode reports gateway
overhead as `N/A` because the public response does not expose provider-only
duration.

Measured in this workspace:

| Concurrency | Requests | Success rate | Total p50 (ms) | Total p95 (ms) | Gateway overhead p50 (ms) | Gateway overhead p95 (ms) | Target |
|---:|---:|---:|---:|---:|---:|---:|---|
| 50 | 100 | 100.0% | 154.90 | 205.85 | 97.19 | 144.65 | **FAIL** — p95 target is <50 ms |

This measurement did **not** meet the G2 overhead target. It is a local
in-process measurement, not a deployed-network benchmark; rerun on the target
deployment/runtime before comparing infrastructure performance.

## Reference agent

See [reference-agent/README.md](./reference-agent/README.md) for the CLI,
browser UI, refund scenarios, and verification that tool-call turns appear in
the gateway's trace API.
