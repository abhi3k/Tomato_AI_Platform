# Tomato AI Platform

The LLM gateway.

## Gateway limits and semantic cache

Set `rpm` on an API key to limit requests per minute; when it is unset, the
team's `rpm` is used. Set `budget_inr` on a team to reject requests once its
recorded Redis spend reaches the budget. Token totals and `cost_inr` are kept
atomically in the `tomato:usage:<team-id>` Redis hash.

Non-streaming, text-only requests without tools use the team-scoped semantic
cache. The gateway embeds messages locally with
`sentence-transformers/all-MiniLM-L6-v2` (384 dimensions).
`CACHE_SIMILARITY_THRESHOLD` defaults to `0.92`, and entries expire after
`SEMANTIC_CACHE_TTL_SECONDS` (default 86400). When upgrading from the previous
1536-dimensional cache schema, startup clears incompatible cache entries before
migrating the vector column.

`MODEL_PRICING_INR_PER_1M` can override the default estimated model
input/output prices (INR per million tokens) with a JSON object, for example:

```json
{"llama-3.3-70b-versatile":{"input":50.15,"output":67.15}}
```

The configured Groq models have default estimates. Gemini model pricing is
zero unless supplied in `MODEL_PRICING_INR_PER_1M`.

## Prompt registry, evaluations, and dashboard

The authenticated prompt registry stores team-scoped versions by slug:

- `POST /api/prompts` with `{"slug":"support-assistant","content":"..."}`
- `POST /api/prompts/{slug}/promote/{version}`
- `GET /api/prompts/{slug}/active`

Submit an evaluation with `POST /api/evals/run`, including `slug`, `v1`, `v2`,
and a `dataset` of `{ "input": "...", "expected_output": "..." }` items.
Evaluation jobs run asynchronously against Groq and Gemini; use `GET /api/evals`
or `GET /api/evals/{id}` to poll results. The worker reports JSON validity,
exact-match accuracy, latency percentiles, and estimated INR cost. Configure
`GROQ_API_KEY`, `GEMINI_API_KEY`, and optionally
`MODEL_PRICING_INR_PER_1M` for live evaluations. Gemini uses
`gemini-3.5-flash-lite`.

`GET /api/metrics/summary` and `GET /api/traces` return authenticated,
team-scoped analytics. The dashboard is served on port 3000 and accepts a team
API key in its header form. `CORS_ORIGINS` controls allowed browser origins
(default `http://localhost:3000`). Compose starts the evaluation worker
automatically.
