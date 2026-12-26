# Tomato AI Platform: Architecture and Operations Manual

This manual describes the repository as it is implemented. The supported
deployment uses Vercel Services, Neon Postgres, and Upstash Redis. Local
development runs the gateway, dashboard, and reference agent as processes and
connects them to the configured database and Redis URLs. The root
`.env.example` documents environment settings.

## 1. **System Overview & Four-Plane Architecture**

Tomato's four planes are logical responsibilities, not four separate Vercel
services. The Vercel deployment contains a FastAPI gateway and a Next.js
frontend; **the Control Plane is gateway APIs and PostgreSQL records, not a
separate service**. It manages teams, API keys, prompt versions, and eval-run
records.

```text
  Browser / OpenAI SDK / reference-agent
                 |
        HTTPS, shared Vercel origin
                 |
       +---------+----------+
       |                    |
       v                    v
 +-----------+       +--------------------+
 | Next.js   |       | FastAPI gateway    |
 | frontend  |       | /api/* and /v1/*   |
 +-----------+       +--+-------+------+--+
                        |       |      |
          SQL over TLS  |       |      +-- HTTPS --> Groq and Gemini
                        |       |
                        v       +-- TLS / Redis commands
                 +-------------+       |
                 | Neon        |       v
                 | Postgres    |  +-----------+
                 | pgvector    |  | Upstash   |
                 +-------------+  | Redis     |
                     ^            +-----------+
                     |                 ^
                     +-- trace insert  +-- XADD tomato:traces
                         (background task)

  Reference-agent CLI/web --OpenAI SDK /v1--> Vercel gateway
```

Vercel exposes the frontend and gateway on one HTTPS origin. For local
development, the Next.js dashboard uses port 3000, Uvicorn uses port 8000,
and the reference-agent web UI uses port 8500 when started separately.
PostgreSQL and Redis endpoints are selected through environment variables.

The four logical planes map to code and managed services as follows:

| Plane | Implemented by | Responsibility and connections |
|---|---|---|
| Data Plane | `gateway/main.py` plus managed services | Authenticated OpenAI-compatible chat completions; rate/budget checks; prompt guardrails; optional semantic cache; provider routing; usage accounting. |
| Control Plane | `gateway` routes plus PostgreSQL | Team/API-key provisioning is exposed only through the gated eval-team hook. Prompt registry, eval-run, metrics, and trace APIs are implemented as FastAPI routers. There is no separate control-plane service, role, or authorization scope beyond the team Bearer key on the normal APIs. |
| Async Trace Pipeline | `gateway` + managed services | FastAPI response background tasks publish to Redis Stream `tomato:traces` and insert directly into PostgreSQL `traces`. |
| Reference App | `gateway` + `reference-agent` | Postgres-backed refund tools and async agent loop in the gateway; dashboard playground and CLI client send every model turn through `/v1/chat/completions`. |

`POST /api/evals/run` schedules `gateway.eval_worker.process_eval_run` with
FastAPI `BackgroundTasks`; the evaluation comparison runs in that background
task without a separate process or Redis job queue.

## 2. **Repository Map & Module Responsibilities**

The source-oriented tree below includes the service directories and root
files. Generated Python bytecode, pytest/Ruff caches, and `.git` are omitted.

```text
.
├── .env.example
├── README.md
├── requirements.txt
├── vercel.json
├── docs/
│   └── ARCHITECTURE_AND_OPERATIONS.md
├── scripts/
│   └── load_test.py
├── tests/
│   └── test_load_benchmark.py
├── frontend/
│   ├── next.config.js
│   ├── package.json
│   └── app/
│       ├── globals.css
│       ├── layout.js
│       └── page.js
├── gateway/
│   ├── __init__.py
│   ├── analytics.py
│   ├── api_dependencies.py
│   ├── cache.py
│   ├── eval_worker.py
│   ├── evaluations.py
│   ├── guardrails.py
│   ├── limits.py
│   ├── main.py
│   ├── prompt_registry.py
│   ├── providers.py
│   ├── requirements.txt
│   ├── routing.py
│   ├── schemas.py
│   ├── security.py
│   ├── traces.py
│   ├── db/
│   │   ├── init.sql
│   │   ├── init_db.py
│   │   ├── migrations.py
│   │   ├── models.py
│   │   └── session.py
│   └── tests/
│       ├── test_api.py
│       ├── test_cache.py
│       ├── test_db_session.py
│       ├── test_eval_worker.py
│       ├── test_guardrails.py
│       ├── test_limits.py
│       ├── test_providers.py
│       ├── test_registry_analytics.py
│       └── test_routing.py
├── reference-agent/
│   ├── README.md
│   ├── agent.py
│   ├── cli.py
│   ├── index.html
│   ├── requirements.txt
│   ├── run_scenarios.py
│   ├── web.py
│   └── tests/
│       ├── conftest.py
│       ├── test_agent_config.py
│       └── test_agent_config.py
```

### Gateway

| File | Responsibility, key symbols, dependencies |
|---|---|
| `gateway/main.py` | FastAPI app, lifespan, CORS, route registration, `/health`, `/v1/chat/completions`, eval hooks, trace middleware, OpenAI-style rate-limit exception handler. `chat_completions` coordinates dependencies, cache, `ProviderRouter`, guardrails, Redis usage, and trace state. |
| `gateway/api_dependencies.py` | `get_team` validates the Bearer key by SHA-256 hash and joins `ApiKey` to `Team`; `get_redis` retrieves app-state Redis. |
| `gateway/providers.py` | `OpenAICompatibleProvider`, `GroqProvider`, `GeminiProvider`; uses `AsyncOpenAI`, provider environment settings, and upstream OpenAI-compatible endpoints. |
| `gateway/routing.py` | `ProviderRouter`, policy order, model selection, A/B provider preference, retry/backoff, Redis circuit breaker, pre-stream failover, stream wrappers, and routed-result dataclasses. Depends on provider adapters and Redis. |
| `gateway/limits.py` | `AuthenticatedTeam`, Lua scripts and `enforce_request_limits` / `record_usage`; Redis RPM, budget, token, and spend accounting. |
| `gateway/cache.py` | `GeminiEmbedder` calls Gemini `gemini-embedding-2` at the Google REST API for 768-dimensional vectors; request-option hash, pgvector lookup/store, token extraction, INR cost, and cache hit key. Embedding input is PII-redacted. |
| `gateway/cache_safety.py` | Extracts record identifiers and blocks semantic-cache lookup/write for stateful, personalized, creative, streaming, tool, or explicitly no-cache requests. |
| `gateway/guardrails.py` | Recursive PII masking including Devanagari digits and Hindi identifier labels, blocked-topic matching, JSON-schema extraction/checking, provider output content extraction and validation. |
| `gateway/traces.py` | `publish_trace_event` serializes request trace fields to Redis Stream `tomato:traces`; `persist_trace_event` writes directly to PostgreSQL with `ON CONFLICT(request_id) DO NOTHING`. |
| `gateway/prompt_registry.py` | Authenticated create-version, promote-version, active-version, and render APIs. Uses `Prompt` and SQLAlchemy; `/v1/chat/completions` resolves registered prompts when `prompt_slug` is supplied. |
| `gateway/evaluations.py` | Authenticated eval create/list/fetch APIs. `POST /api/evals/run` stores a pending `EvalRun` and schedules `process_eval_run` with FastAPI `BackgroundTasks`; no Redis job push. |
| `gateway/eval_worker.py` | `evaluate_comparison` and `process_eval_run` run prompt comparisons through `/v1/chat/completions`, score results, and persist status/results. `process_eval_run` is scheduled by FastAPI `BackgroundTasks`. |
| `gateway/analytics.py` | Authenticated, team-filtered `/api/metrics/summary`, `/api/metrics/ab`, and `/api/traces`. Uses PostgreSQL aggregate queries and the `Trace` model. |
| `gateway/agent_api.py` | Authenticated `/api/agent/orders` and `/api/agent/reset`; `/api/agent/chat` authenticates the API key supplied in its JSON body. |
| `gateway/orders.py` | Idempotently creates the Postgres orders table/index, seeds/resets sample data, lists orders, and enforces policy with row-locked refund execution. |
| `gateway/refund_agent.py` | Async `run_refund_agent` tool loop. Calls only the gateway chat-completions endpoint and dispatches tools to Postgres. |
| `gateway/schemas.py` | Pydantic request/response definitions for chat, agent chat, team hook, prompt registry, and eval input. Chat allows extra OpenAI-compatible fields. |
| `gateway/security.py` | `hash_api_key` SHA-256 helper. |
| `gateway/db/models.py` | SQLAlchemy models `Team`, `ApiKey`, `Prompt`, `SemanticCache`, `Trace`, `EvalRun`, and `Order`; PostgreSQL JSONB and pgvector types/indexes. |
| `gateway/db/init.sql` | Idempotent schema SQL, `vector` extension, indexes, and compatibility `ALTER TABLE` statements, including the Postgres `orders` table; can be applied manually. |
| `gateway/db/init_db.py` | `python -m gateway.db.init_db` creates the extension/tables and applies migrations for Neon or another configured PostgreSQL database. |
| `gateway/db/migrations.py` | `apply_gateway_migrations` applies additive schema migrations through the explicit initializer; `ensure_team_constraint_schema` checks team limit columns at startup and runs DDL only when a mismatch is found. |
| `gateway/db/session.py` | `create_database_engine` normalizes PostgreSQL TLS URLs and creates a pre-ping async engine with a 5-connection pool plus 5 overflow; `get_db_session` yields request sessions. |
| `gateway/requirements.txt` | Lightweight gateway dependencies: FastAPI, OpenAI SDK, SQLAlchemy/asyncpg, pgvector, Redis, httpx, jsonschema, and Uvicorn. No Torch or local embedding packages. |
| `gateway/tests/*`, `tests/*` | API contract/dependency stubs, cache, eval scoring, guardrail, registry/analytics, router, and load-benchmark tests. These use fakes; they do not prove external provider availability. |

### Frontend

| File | Responsibility, key symbols, dependencies |
|---|---|
| `frontend/app/page.js` | Client-rendered dashboard and Refund Agent Playground. Reads an API key from input/localStorage, polls metrics/traces/eval runs, loads/resets Postgres orders, runs the agent, and links agent request IDs to Gateway Traces. |
| `frontend/next.config.js` | Proxies local `/api/*` and `/v1/*` requests to `http://localhost:8000` when no API origin is configured. Vercel's top-level service rewrites handle deployed traffic. |
| `frontend/app/globals.css` | Dashboard layout, charts, cards, tables, and responsive styling. |
| `frontend/app/layout.js` | Root Next layout and metadata; imports the global CSS. |
| `frontend/package.json` | Next.js 15/React 19 scripts and dependencies. |

The browser sends the entered Bearer key directly to the configured gateway
origin. The dashboard stores it in `localStorage`; it is not a server-side
secret store. The page currently fetches summary, traces, and eval runs. It
does not call `GET /api/prompts/{slug}/active`, and it does not display a
prompt registry history independently of evaluation comparisons.

### Reference agent

| File | Responsibility, key symbols, dependencies |
|---|---|
| `reference-agent/agent.py` | Synchronous CLI adapter for the gateway-hosted refund agent; returns tool events and request IDs. |
| `reference-agent/cli.py` | Interactive terminal client that calls the authenticated gateway agent endpoint. |
| `reference-agent/web.py` | Optional local browser client that forwards chat requests to the gateway. |
| `reference-agent/index.html` | Standalone local browser chat UI; server-side client forwards messages to the gateway. |
| `reference-agent/run_scenarios.py` | Resets Postgres demo orders, runs eligible/expired/not-delivered flows, verifies `/api/traces`, tool-call responses, and phone/Aadhaar/PAN redaction. |
| `reference-agent/README.md` | Demo setup, key provisioning, execution, and scenario-verification instructions. |
| `reference-agent/requirements.txt` | FastAPI, httpx, and Uvicorn dependencies for the optional local web client. |

The gateway's Postgres `orders` table has the same mock order fields as the
former local demo, including synthetic phone and Aadhaar values. Startup
creates the orders table/index if absent, then seeds four orders only when the table is empty: `ORD-1001` is eligible, `ORD-1002`
has an expired refund window, `ORD-1003` is not delivered, and `ORD-1004` is
already refunded. `POST /api/agent/reset` restores these rows for repeatable
demos. Refund issuance locks and rereads the row before checking eligibility,
so concurrent calls cannot issue a second refund.

## 3. **End-to-End Request Lifecycle (Hot Path vs. Async Path)**

For `POST /v1/chat/completions`, `gateway/main.py` attaches trace state in
`publish_chat_traces` middleware before endpoint dependencies run. The trace
starts with a UUID request ID, blank team/provider fields, zero token/cost
values, and status `completed`.

1. **Request parsing.** FastAPI validates `ChatCompletionRequest` (`model`
   string, `messages` list, optional `stream` boolean). Its Pydantic model
   allows extra fields, so `tools`, `tool_choice`, `response_format`, and
   generation parameters can pass through. Invalid bodies are normally a
   FastAPI 422 response; middleware still attempts a trace for requests that
   reach the route path.
2. **Authentication.** `api_dependencies.get_team` parses
   `Authorization: Bearer <key>`, hashes the raw key with
   `security.hash_api_key`, and selects the matching unexpired `ApiKey` joined
   with its `Team`. Missing or invalid keys return HTTP 401. The raw key is not
   stored in PostgreSQL.
3. **Rate limit and budget precheck.** The endpoint's `enforce_chat_limits`
   dependency uses `limits.enforce_request_limits`. Effective RPM is
   `api_key.rpm` when non-null, otherwise `team.rpm`; its Lua script increments
   `tomato:rpm:<api-key-uuid>` and sets a 60-second TTL on the first increment.
   The budget Lua script initializes missing Redis spend counters from the
   authenticated team's persisted totals, then checks both `budget_inr` and
   optional `token_budget`. Exhaustion is HTTP 429 with an OpenAI-compatible
   `insufficient_quota` / `budget_exceeded` error. RPM errors use
   `rate_limit_error` / `rate_limit_exceeded` and include `Retry-After`.
   Redis errors are reported as HTTP 503.
4. **Input guardrails and PII masking.** `find_blocked_topic` checks original
   user messages against `team.blocked_topics` before PII redaction. A match
   returns HTTP 400 with an OpenAI-style `invalid_request_error` and code
   `blocked_topic`. Allowed messages are then redacted before provider routing;
   trace request data is redacted before publication. The Gemini embedding
   request receives JSON generated from the already-redacted
   `payload["messages"]`. The redactor normalizes Devanagari numerals only for
   matching and preserves original character offsets for redaction; Hindi
   Aadhaar, PAN, phone, mobile, and email labels are also recognized.
5. **JSON-schema request setup.** If `response_format.type` is `json_schema`,
   `requested_json_schema` checks that the nested `schema` is an object and
   validates the schema definition. Invalid schema configuration returns HTTP
   400.
6. **Semantic cache lookup.** `is_cacheable_request` blocks streaming and tool
   requests, structured responses, no-cache headers, temperatures above 0.3,
   messages containing order/reference/long numeric identifiers, and prompts
   about mutable or user-specific order/account state. Eligible requests must
   have nonempty text messages with supported roles. For eligible requests,
   `GeminiEmbedder.embed` calls Google's Gemini `gemini-embedding-2` REST
   endpoint for 768 dimensions, using the PII-redacted messages.
   `lookup_cached_response` filters PostgreSQL `semantic_cache` by team,
   option hash, exact `entity_ids`, unexpired `expires_at`, and
   cosine-distance threshold. New cache entries have an empty `entity_ids`
   array because identifier-bearing requests bypass caching. Adding this field
   to an existing database clears legacy entries once, since their safety
   metadata cannot be verified. Order reset and successful refund operations
   also delete any identifier-tagged entries. A hit increments
   `tomato:cache_hits:<team-uuid>`, puts the redacted response in the trace,
   and returns it without provider call or usage accounting.
7. **Provider routing and execution.** `ProviderRouter.complete` or `.stream`
   picks a provider using policy/model rules, skips unavailable/open-circuit
   providers, retries retryable upstream errors, and considers the next
   provider. Optional `X-Tomato-AB-Split` assigns a percentage of requests to
   Variant B (Gemini) and the rest to Variant A (Groq); the
   `X-Tomato-AB-Variant` override selects A or B for deterministic tests.
   A/B-assigned requests bypass semantic caching so the chosen provider is
   called, and the assignment is stored in the request trace and returned in
   the response header. The optional `X-Tomato-Chaos` header is validated as exactly
   `fail-provider=groq` or `fail-provider=gemini`. The named provider is moved
   first, then deliberately skipped as a simulated failure; the remaining
   candidate can serve as fallback. Tool definitions and tool-call arguments
   are forwarded in the OpenAI-compatible request and response. The gateway
   does not execute application tools.
8. **Streaming path.** For `stream: true`, `router.stream` establishes the
   upstream stream and reads its first chunk before returning the downstream
   `StreamingResponse` with media type `text/event-stream`. The endpoint
   serializes each provider chunk as `data: <JSON>\n\n`, accumulates token
   counts from chunks that include usage, then records usage and emits
   `data: [DONE]\n\n`. Tool-call deltas remain provider chunks and are not
   interpreted by the gateway. The stream generator's `finally` block records
   final token/provider fields; response `BackgroundTasks` publish and persist
   the completed trace after the final SSE body. A failure before the first
   chunk can fall back; a retryable failure after streaming starts
   emits a `provider_stream_error` SSE chunk and does not switch providers.
   Stream token accounting depends on provider chunks reporting usage; absent
   usage means zero tokens/cost are recorded. Stream errors after the response
   status has been returned do not necessarily change the trace status from
   `completed`.
9. **Non-streaming output validation and repair.** `router.complete` returns a
   completion, which is serialized by `_jsonable_completion`. If a JSON schema
   was requested and the first output is invalid JSON, missing, or schema
   invalid, `json_schema_validation_error` creates one repair request. That
   request appends the first assistant output and validation error, with PII
   redaction, and calls the router once more. Token counts are summed across
   both completions; cost is calculated using the final model. If the second
   response remains invalid, usage is recorded and HTTP 502 is returned; the
   invalid response is not cached.
10. **Usage, cache store, and response.** `record_usage` runs the atomic Redis
    Lua accounting script for successful non-streaming results. Cacheable,
    valid results are stored afterward in PostgreSQL. The response is the
    provider OpenAI-compatible JSON with `X-Tomato-Provider`,
    `X-Tomato-Model`, and `X-Tomato-Cache` headers. The HTTP middleware adds
    `X-Request-ID`. A cache response instead has `X-Tomato-Cache: HIT`.
11. **Trace publication and insertion (async side).** The HTTP middleware
    attaches a FastAPI background task. After the response completes,
    `_finalize_request_trace` publishes to Redis Stream `tomato:traces` and
    inserts the trace directly into PostgreSQL. Trace persistence failures are
    logged without changing the already-sent response.

The ordering above is the endpoint's functional path. FastAPI dependency
resolution is framework-managed; both `get_team` uses share the cached
dependency result for the request.

## 4. **Core Subsystems Deep-Dive (Mechanics & Edge Cases)**

### Routing & resilience (M2)

`POLICY_ORDER` in `gateway/routing.py` is:

| Policy | First candidate | Second candidate | Meaning in code |
|---|---|---|---|
| `cheapest` | Gemini | Groq | Fixed provider order; there is no live price comparison. |
| `fastest` | Groq | Gemini | Fixed provider order; no measured latency selection. |
| `best_quality` | Groq | Gemini | Fixed provider order; no quality evaluation at request time. |

An explicit `provider/model` model prefix moves that provider first. Otherwise
a model already supported by an adapter moves its provider first. Unsupported
names, including `auto`, use the selected policy's model for each provider;
the team `default_policy` is applied in the chat endpoint, with invalid stored
values falling back to `cheapest`. Groq defaults are
`openai/gpt-oss-120b` for normal/best-quality selection and
`openai/gpt-oss-20b` for its `fastest_model`; Gemini defaults to
`gemini-3.5-flash-lite`.
If a model is not recognized, the adapter's policy-specific attribute or
`default_model` is used.

`GeminiProvider` uses the official OpenAI SDK client with
`base_url="https://generativelanguage.googleapis.com/v1beta/openai/"` and the
`GEMINI_API_KEY` environment variable. It is marked unavailable when that key
is empty; in that case the router can still use Groq if `GROQ_API_KEY` is
configured.

`ProviderRouter` defaults to 2 attempts per provider from
`PROVIDER_RETRY_ATTEMPTS`. `PROVIDER_BACKOFF_SECONDS` defaults to 0.25
seconds; attempt `n` sleeps `backoff * 2**n` before the next attempt. With
defaults, a first retry waits 0.25 seconds. Retryable errors are HTTP 429,
HTTP 5xx, connection errors, and timeout errors. Other `APIStatusError`s are
translated to `UpstreamProviderError` and become HTTP 502. When all viable
candidates fail or are skipped, the router raises `ProvidersUnavailable`,
mapped to HTTP 503.

Groq model IDs are configurable because model availability changes. Groq's
`llama-3.1-8b-instant` and `llama-3.3-70b-versatile` were shut down for
developer/free tiers on August 16, 2026; use current IDs such as
`openai/gpt-oss-20b` and `openai/gpt-oss-120b`. A Groq HTTP 404 is not in the
retryable set, so the router surfaces it as HTTP 502 instead of trying the
next provider. See [Groq's model list](https://console.groq.com/docs/models)
and [deprecation page](https://console.groq.com/docs/deprecations).

The Redis circuit breaker uses:

* `tomato:circuit:<provider>:failures`: `INCR`, a 30-second expiry set only
  on the first failure.
* `tomato:circuit:<provider>:open`: string `"1"`, expiry
  `CIRCUIT_BREAKER_RESET_SECONDS` (default 30 seconds).
* `CIRCUIT_BREAKER_THRESHOLD` defaults to 3 failures.

**There is no implemented `HALF_OPEN` state or probe.** In practical terms,
failures accumulate while the counter key lives; threshold opens the circuit.
Once the open-key TTL expires, a request can try the provider again. A success
deletes both keys. The breaker is Redis-error fail-open: if Redis errors while
checking or recording it, the router logs a warning and proceeds without
reliable breaker state. `CIRCUIT_BREAKER_WINDOW_SECONDS` is not an environment
setting; the failure window is hard-coded to 30 seconds.

`X-Tomato-Chaos` accepts the full, case-sensitive values
`fail-provider=groq` and `fail-provider=gemini` (the value is stripped at
either end). `get_forced_provider` returns HTTP 400 for other values. The
router moves the specified provider to the front, then treats it as an
intentional failure without making an upstream call, and tries the other
provider. This simulates the failure/fallback path; it does not inject a real
network or HTTP error. With a successful fallback, `fallback_used` is true.

For streaming, the router can only fall back before the first chunk has been
read. After that, `tracked_chunks` logs the upstream stream failure and emits a
single SSE error object; it explicitly does not safely restart the stream.

### Budgets & rate limits (M3)

`gateway/limits.py` implements the following Redis keys and Lua behavior:

| Key | Redis type | Fields/TTL | Behavior |
|---|---|---|---|
| `tomato:rpm:<api-key-uuid>` | String/integer counter | `EXPIRE 60` when count first becomes 1 | Fixed 60-second counter window, not a rolling/sliding window. Per-key `rpm` overrides team RPM. |
| `tomato:usage:<team-uuid>` | Hash | `input_tokens`, `output_tokens`, `total_tokens`, `spent_tokens`, `cost_inr`, `spent_inr`; no expiry is set | Budget precheck seeds missing spend counters from `teams`, then atomically checks INR/token budgets. Recording atomically increments Redis totals; matching totals are incremented in PostgreSQL `teams`. |

`calculate_cost_inr` in `gateway/pricing.py` calculates cost:

```text
cost_inr =
  (input_tokens * input_rate_inr_per_1m
   + output_tokens * output_rate_inr_per_1m) / 1,000,000
```

It rounds the result to six decimal places. The default rate card, in INR per
million input/output tokens, is:

| Model | Input INR / 1M | Output INR / 1M |
|---|---:|---:|
| `openai/gpt-oss-120b` | 50.0 | 67.0 |
| `openai/gpt-oss-20b` | 4.5 | 7.0 |
| `gemini-3.5-flash-lite` | 10.0 | 30.0 |
| `default` | 10.0 | 30.0 |

`MODEL_PRICING_INR_PER_1M` can replace those defaults with a JSON object
keyed by exact model name. Unknown model names use the non-zero `default` rate
card; partial overrides retain the other configured rate. These configured
rates are demo accounting rates and are not provider invoice reconciliation.

The budget check is before the model call; usage is recorded after completion.
The optional team `token_budget` and `budget_inr` are both checked. Redis Lua
scripts perform each budget precheck and Redis usage increment atomically.
Updated `spent_tokens` and `spent_inr` are also incremented in PostgreSQL
`teams` so Redis can be re-seeded after its usage hash expires or is cleared.
There is no cross-store transaction/reservation for a request in flight, so
simultaneous requests may pass their prechecks before either finishes.

Non-streaming usage is read from provider `usage.prompt_tokens` and
`usage.completion_tokens`. Streaming calls include
`stream_options={"include_usage":true}`; the terminal provider usage chunk is
used as the exact total while chunks are forwarded to the client. If a provider
omits usage metadata, the gateway estimates each side as
`max(1, text_length // 4)`. This estimate is explicitly a fallback, not an
exact provider count. Traces persist prompt, completion, and total token
counts, along with the rounded INR cost. Semantic-cache hits bill zero tokens
and ₹0.

The `LimitExceeded` handler returns HTTP 429:

```json
{
  "error": {
    "message": "Rate limit exceeded for this API key",
    "type": "rate_limit_error",
    "param": null,
    "code": "rate_limit_exceeded"
  }
}
```

RPM responses also set `Retry-After` to the positive Redis TTL (at least 1).
Budget failures use `type: insufficient_quota` and `code: budget_exceeded`,
with a clear message naming the exhausted INR or token budget. They do not add
`Retry-After`.

### Semantic cache (M4)

`GeminiEmbedder` sends an asynchronous HTTP request to Google's
`https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent`
endpoint using the `GEMINI_API_KEY` header and requests
`output_dimensionality: 768`. The response must contain 768 finite numeric
values. Input is built from the PII-redacted chat payload; no local ML model,
Torch, or Hugging Face package is used.

Cache lookup in `lookup_cached_response` uses pgvector cosine distance:

```text
distance = SemanticCache.embedding.cosine_distance(embedding)
team_id = authenticated team UUID
cache_key = SHA256(JSON of request options excluding messages)
expires_at > database NOW()
distance < 1 - CACHE_SIMILARITY_THRESHOLD
ORDER BY distance
LIMIT 1
```

The default threshold is 0.92. The option hash requires other request options
to match exactly before the embedding distance is considered, so this is not
unrestricted semantic matching across different model/generation options.
The ORM also stores the redacted messages as the cache `query`; the embedding
text is constructed from those same redacted messages and sent to Gemini.

Caching is limited to non-streaming, text-string messages with allowed
`system`/`user`/`assistant` roles and no tools, tool choice, tool calls, or
response format. The lookup excludes null/expired `expires_at`; new rows get
`SEMANTIC_CACHE_TTL_SECONDS` (default 86400 seconds). There is **no scheduled
delete/eviction job**: expired rows remain in PostgreSQL but are not returned.
The vector index is HNSW using `vector_cosine_ops`; there is also a team index.
The explicit `python -m gateway.db.init_db` migration clears the cache table
before altering an incompatible embedding dimension to `vector(768)`. The
gateway does not run schema migrations during each serverless startup.

On hit, the gateway increments `tomato:cache_hits:<team-uuid>`, a Redis
counter with no expiry. That counter is not used by analytics. The reported
`cache_hit_rate` is calculated from persisted trace rows, not this Redis
counter.

### Guardrails (M5)

`redact_pii` recursively visits strings in lists, tuples, and mapping values
(mapping keys are unchanged). The regexes are applied in this order:

| Kind | Exact pattern | Replacement |
|---|---|---|
| Aadhaar-like 12 digits | `(?<!\d)(?:\d{4}[\s-]?){2}\d{4}(?!\d)` | `[REDACTED_AADHAAR]` |
| PAN-like value | `(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])`, `IGNORECASE` | `[REDACTED_PAN]` |
| Email | `(?<![\w.+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])`, `IGNORECASE` | `[REDACTED_EMAIL]` |
| Indian phone | `(?<!\w)(?:\+?91[\s-]?)?(?:0[\s-]?)?[6-9](?:[\s-]?\d){9}(?!\w)` | `[REDACTED_PHONE]` |

These are pattern matches, not government-identifier validation. The outbound
chat messages and trace request/response are redacted; the normal chat
response body is not rewritten by the gateway's trace-redaction step. The
redactor is applied to messages before the provider, not indiscriminately to
every top-level completion request option. Devanagari digits are normalized
for matching, and Hindi labels such as `आधार`, `पैन`, `फ़ोन`, `फोन`, `मोबाइल`,
and `ईमेल` redact the following identifier while retaining all other text.

`find_blocked_topic` converts prompt values (mapping values/list/tuple
members) to text, casefolds, collapses whitespace, and checks whether each
normalized nonempty blocked topic is a substring. This is simple substring
matching: there is no token-boundary or semantic classifier. It checks the
original prompt before provider execution and returns HTTP 400 when matched.

For `response_format.type == "json_schema"`, `requested_json_schema` checks
the schema with the validator associated with its declared JSON Schema
version. The first output must have a string content that parses as JSON and
validates. At most one repair call is made; it includes the validation error
and the first output. The repair request also goes through the router. If it
still fails, the gateway returns 502 with a detail object and does not cache
that response. Tool calls and streams are not subjected to this output
validation path.

### Prompt registry and evals (M6)

`POST /api/prompts` creates the next integer version per authenticated team
and slug. The first version becomes active; later versions start inactive.
Unique indexes enforce one row per team/slug/version and at most one active
row per team/slug. `POST /api/prompts/{slug}/promote/{version}` turns off the
currently active version and activates the selected one; it changes database
state without deploying the gateway.

Prompt content supports `{{variable_name}}` placeholders; names may contain
letters, digits, and underscores, and surrounding inner whitespace is allowed.
Prompt responses include the unique variable names in appearance order.
`POST /api/prompts/{slug}/render` renders a selected version (or the active
version by default); missing variables return HTTP 400 and missing prompts
return HTTP 404. `POST /v1/chat/completions` can resolve an active prompt with
`prompt_slug`, or a specific version with `prompt_version`, and accepts
`prompt_variables`. The gateway prepends the rendered system message, strips
these registry-only fields before calling the provider, and records the slug
and version in the trace request. Without `prompt_slug`, standard
OpenAI-compatible chat requests retain their existing behavior.

`POST /api/evals/run` resolves both versions for the authenticated team,
stores their content and a PII-redacted dataset (including optional
per-item template variables) in `eval_runs.config`, commits the pending run,
then schedules `process_eval_run` through FastAPI
`BackgroundTasks`. It does not push a job to Redis. Eval datasets accept 1–10
items; the evaluator runs samples concurrently with a per-provider limit of
five and updates the run's status/results in PostgreSQL. Vercel runs this work
within the gateway function's configured 60-second maximum duration; this is
in-process work, not a durable queue.

`evaluate_comparison` runs each dataset item for each prompt version and each
provider (Groq and Gemini) through the gateway's `/v1/chat/completions`
pipeline. Each sample forwards the original team Bearer key and sets
`Cache-Control: no-cache`, so guardrails, team limits/budget accounting, and
M7 traces apply while semantic cache hits do not distort the comparison.
Results render each prompt with the dataset's `input` plus optional custom
variables; the user message remains the dataset input. Per-sample inputs,
expected and actual outputs, latency, cost, match/JSON status, and gateway trace
IDs are persisted in `eval_runs.results`. Results also contain:

* `json_validity`: count of outputs accepted by Python `json.loads`, divided
  by dataset size. Errors count as invalid.
* `exact_match_accuracy`: normalized output equality divided by dataset size.
  Valid JSON strings are parsed and re-serialized with sorted keys and compact
  separators; non-JSON strings have whitespace collapsed.
* `p50_latency_ms`, `p95_latency_ms`, and `avg_latency_ms`; the percentile
  helper uses linear interpolation over sorted sample latencies.
* `cost_inr`: sum of model costs using returned usage and the configured model
  rates. On fallback or when provider usage is absent, evaluation cost can
  diverge from gateway accounting because the worker uses the requested
  provider's default model and response usage.
* `errors`, integer `samples`, `sample_results`, and the provider `model`.

Provider errors are caught per sample and counted. A run can have status
`completed` with sample errors (including every sample failing for an
unconfigured Groq key); inspect `errors` and scores, not just status. Eval
calls are included in the gateway's chat trace stream. The Evaluation Lab
renders expandable sample outputs and links each available trace ID to the
Gateway Traces table.

### Async tracing and metrics (M7)

After the response body completes, FastAPI `BackgroundTasks` calls
`publish_trace_event` and `persist_trace_event`. The first appends the event
to stream `tomato:traces`, capped at approximately 100,000 entries; the second
inserts the same request directly into PostgreSQL with
`ON CONFLICT(request_id) DO NOTHING`. Redis and SQL errors are logged in the
background task and do not replace the response. The repository has no
separate stream consumer; the stream remains available for external consumers.

`GET /api/metrics/summary` uses `gateway/analytics.py` SQLAlchemy aggregates,
filtered by authenticated team ID and `created_at >= now - window_hours`:

```text
p50 = percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
p95 = percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
error_rate = count(status != 'completed') / count(all selected traces)
cache_hit_rate = count(cache_hit = true) / count(all selected traces)
total_spend_inr = sum(cost_inr)
```

PostgreSQL `percentile_cont` interpolates continuous percentiles. Empty
windows produce zero latency/rates/spend. `spend_by_team` groups the same
already team-filtered rows, so in this authenticated endpoint it normally
contains only that caller's team, not a cross-tenant leaderboard. Metrics
include all persisted chat traces in the time window, including traces with
HTTP error status; eval provider calls are included because they use the chat
endpoint.

`GET /api/metrics/ab?window_hours=24` is also team-key authenticated and
groups traces by the recorded `request.ab_variant` value. It returns Variant A
and B request counts, p50/p95 latency, error rate, average INR cost, and total
INR cost. Requests without A/B assignment are excluded. The dashboard polls
this endpoint with its other metrics every 15 seconds.

### Load Test & Gateway Overhead (G2)

From the repository root, run:

```powershell
python scripts/load_test.py --in-process
```

The in-process mode sends 100 SSE requests with a maximum of 50 concurrent
requests through `gateway.main:app` using `httpx.ASGITransport`. Redis and
Postgres dependencies are mocked, and the deterministic mock provider delays
its chunks by 15 ms and 20 ms. The load test measures end-to-end latency at the
client and computes gateway overhead per successful request as client-observed
total latency minus the measured mock-provider stream duration. It exits
non-zero if p95 gateway overhead is 50 ms or higher. Live `--url` mode reports
overhead as unavailable because the public gateway response does not expose
provider duration.

Latest measured local run:

| Concurrency | Requests | Success rate | Total p50 (ms) | Total p95 (ms) | Gateway overhead p50 (ms) | Gateway overhead p95 (ms) |
|---:|---:|---:|---:|---:|---:|---:|
| 50 | 100 | 100.0% | 154.90 | 205.85 | 97.19 | 144.65 |

This run **does not meet** the `<50 ms` overhead target. It is an in-process
runtime measurement, not a deployed-network benchmark.

## 5. **Data Layer & Configuration Reference**

### PostgreSQL schema

`gateway/db/init.sql` enables `vector` and creates the tables below. Database initialization applies the full idempotent migration set. Gateway
startup checks team-constraint columns and applies DDL only if a column or
constraint is missing or mismatched, retaining existing team data. UUIDs use
`gen_random_uuid()` defaults. `TIMESTAMPTZ` defaults to `now()` where shown.
There are no ORM relationship properties; the foreign keys are declared on
the columns.

| Table | Columns (type; constraints/defaults) | Indexes and foreign keys |
|---|---|---|
| `teams` | `id UUID PK`; `name VARCHAR(120) NOT NULL UNIQUE`; `default_policy VARCHAR(20) NOT NULL DEFAULT 'cheapest'`; `rpm INTEGER NULL DEFAULT 60`; `budget_inr NUMERIC(18,6) NULL`; `token_budget INTEGER NULL`; `spent_inr NUMERIC(18,6) NOT NULL DEFAULT 0`; `spent_tokens INTEGER NOT NULL DEFAULT 0`; `blocked_topics JSONB NOT NULL DEFAULT []`; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()` | Unique index backing `name`; referenced by `api_keys`, `prompts`, `semantic_cache`, `eval_runs`; nullable reference from `traces`. |
| `api_keys` | `id UUID PK`; `team_id UUID NOT NULL`; `name VARCHAR(120) NOT NULL`; `key_hash VARCHAR(128) NOT NULL UNIQUE`; `rpm INTEGER NULL`; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`; `expires_at TIMESTAMPTZ NULL` | `team_id -> teams.id ON DELETE CASCADE`; `ix_api_keys_team_id`; unique key hash. |
| `prompts` | `id UUID PK`; `team_id UUID NOT NULL`; `name VARCHAR(200) NOT NULL`; `content TEXT NOT NULL`; `version INTEGER NOT NULL DEFAULT 1`; `active BOOLEAN NOT NULL DEFAULT false`; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`; `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()` | `team_id -> teams.id ON DELETE CASCADE`; `ix_prompts_team_name(team_id,name)`; unique `uq_prompts_team_name_version(team_id,name,version)`; partial unique `uq_prompts_active(team_id,name) WHERE active`. |
| `semantic_cache` | `id UUID PK`; `team_id UUID NOT NULL`; `cache_key VARCHAR(512) NOT NULL`; `query TEXT NOT NULL`; `entity_ids JSONB NOT NULL DEFAULT []`; `response TEXT NOT NULL`; `embedding vector(768) NOT NULL`; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`; `expires_at TIMESTAMPTZ NULL` | `team_id -> teams.id ON DELETE CASCADE`; `ix_semantic_cache_team_id`; HNSW `ix_semantic_cache_embedding` using `vector_cosine_ops`. |
| `traces` | `id UUID PK`; `request_id UUID NOT NULL DEFAULT gen_random_uuid()`; `team_id UUID NULL`; `route_policy VARCHAR(20) NULL`; `provider VARCHAR(50) NULL`; `request JSONB NOT NULL`; `response JSONB NULL`; `model VARCHAR(200) NULL`; `prompt_tokens INTEGER NOT NULL DEFAULT 0`; `completion_tokens INTEGER NOT NULL DEFAULT 0`; `total_tokens INTEGER NOT NULL DEFAULT 0` (also retained as `tokens`); `cost_inr NUMERIC(12,8) NOT NULL DEFAULT 0`; `latency_ms INTEGER NOT NULL DEFAULT 0`; `cache_hit BOOLEAN NOT NULL DEFAULT false`; `fallback_used BOOLEAN NOT NULL DEFAULT false`; `status VARCHAR(32) NOT NULL DEFAULT 'completed'`; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()` | `team_id -> teams.id ON DELETE CASCADE`; unique `ix_traces_request_id(request_id)`; `ix_traces_team_created_at(team_id,created_at)`. |
| `eval_runs` | `id UUID PK`; `team_id UUID NOT NULL`; `name VARCHAR(200) NOT NULL`; `status VARCHAR(32) NOT NULL DEFAULT 'pending'`; `config JSONB NULL`; `results JSONB NULL`; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`; `completed_at TIMESTAMPTZ NULL` | `team_id -> teams.id ON DELETE CASCADE`; `ix_eval_runs_team_created_at(team_id,created_at)`. |

The `updated_at` model column uses SQLAlchemy's Python-side `onupdate=func.now()`;
the initialization SQL does not install a PostgreSQL trigger. Run
`python -m gateway.db.init_db` with `DATABASE_URL` to create the extension and
tables and apply idempotent migrations. Run it against the same database used
by the gateway before deployment; repeated DDL during application startup can
invalidate prepared plans held by other pooled or serverless connections.
Startup performs only a conditional team-constraint schema check (and disposes
its local pool if it had to change the schema). `init.sql` remains available
for manually initializing a PostgreSQL database.

### Redis inventory

| Key/stream/list | Type and fields | Expiry / consumers |
|---|---|---|
| `tomato:rpm:<api-key-uuid>` | String integer counter | 60 seconds from first increment. |
| `tomato:usage:<team-uuid>` | Hash: `input_tokens`, `output_tokens`, `total_tokens`, `spent_tokens`, `cost_inr`, `spent_inr` | No expiry set by application; missing spend totals initialize from PostgreSQL `teams`. |
| `tomato:cache_hits:<team-uuid>` | String integer counter | No expiry set; not used in SQL analytics. |
| `tomato:circuit:<provider>:failures` | String integer counter | 30 seconds, hard-coded. |
| `tomato:circuit:<provider>:open` | String `"1"` | `CIRCUIT_BREAKER_RESET_SECONDS`, default 30. |
| `tomato:traces` | Redis Stream of scalar fields, JSON-encoded request/response | No key TTL; gateway `XADD`s approximate `MAXLEN 100000`; no in-repository consumer. |

Stream event fields: `request_id`, `team_id`, `route_policy`, `provider`,
`model`, `prompt_tokens`, `completion_tokens`, `total_tokens` (and legacy
`tokens`), `cost_inr`, `latency_ms`, `cache_hit`, `fallback_used`, `request`,
`response`, and `status`. The last two are compact JSON strings.

### Environment variables

Vercel reads gateway variables from project settings. Local processes use
values from the environment; Python does not load `.env` files automatically.
`required` below describes actual operation, not merely whether a local
default exists.

| Variable | Default in code | Service(s) receiving it | Required / effect |
|---|---|---|---|
| `DATABASE_URL` | Local default `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_ai`; `.env.example` shows Neon TLS URL | Gateway and explicit `gateway.db.init_db` command | Required for the deployed database. `sslmode` is normalized to asyncpg's `ssl`; `channel_binding` is removed. |
| `REDIS_URL` | Local default `redis://localhost:6379/0`; production uses Upstash `rediss://` | Gateway | Required for limits, routing state, and traces. `redis.asyncio.Redis.from_url` selects TLS from `rediss://`. |
| `GROQ_API_KEY` | Empty | Gateway/provider adapters | Enables Groq; without it the adapter is unavailable. |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Gateway/provider adapter | Optional default/best-quality model override. |
| `GROQ_FAST_MODEL` | `openai/gpt-oss-20b` | Gateway/provider adapter | Optional fastest-policy model override. |
| `GROQ_BASE_URL` | `https://api.groq.com/openai/v1` | Gateway/provider adapter | Optional OpenAI-compatible endpoint override. |
| `GROQ_MODELS` | Built-in supported model list | Gateway/provider adapter | Optional comma-separated supported-model override. |
| `GEMINI_API_KEY` | Empty | Gateway chat and embedding adapters | Required for Gemini; cacheable requests also need it to create the `gemini-embedding-2` vector. |
| `PROVIDER_TIMEOUT_SECONDS` | `30` | Gateway/provider adapters | Per-upstream SDK timeout. |
| `PROVIDER_RETRY_ATTEMPTS` | `2` | Gateway/router | Attempts per candidate for retryable failures. |
| `PROVIDER_BACKOFF_SECONDS` | `0.25` | Gateway/router | Base for exponential retry sleeps. |
| `CIRCUIT_BREAKER_THRESHOLD` | `3` | Gateway/router | Consecutive failures before opening a provider circuit. |
| `CIRCUIT_BREAKER_RESET_SECONDS` | `30` | Gateway/router | Open-circuit TTL. |
| `CACHE_SIMILARITY_THRESHOLD` | `0.92` | Gateway/cache | Valid range 0..1; pgvector cosine-distance threshold. |
| `SEMANTIC_CACHE_TTL_SECONDS` | `86400` | Gateway/cache | Expiry for new cache rows; no scheduled delete job. |
| `MODEL_PRICING_INR_PER_1M` | Empty | Gateway and evaluation background task | Optional JSON model-to-rate overrides; missing models use the non-zero default rate card in `gateway/pricing.py`. |
| `ENABLE_EVAL_HOOKS` | `false` | Gateway | Set false in production; true exposes unauthenticated team-key provisioning and provider-list hooks. |
| `CORS_ORIGINS` | `http://localhost:3000` | Gateway | Comma-separated allowed browser origins; same-origin Vercel routing does not need a cross-origin entry. |
| `NEXT_PUBLIC_API_URL` | Unset | Frontend browser bundle | Unset uses relative same-origin requests; local Next.js rewrites proxy to `http://localhost:8000`. |
| `GATEWAY_BASE_URL` | `http://localhost:8000/v1` | Reference-agent CLI/web/scenario runner | Set to the deployed Vercel origin plus `/v1` to exercise a remote gateway. |
| `OPENAI_MODEL` | `auto` | Reference-agent | Optional requested model. |
| `AGENT_TIMEOUT_SECONDS` | `50` | Gateway refund agent | Per-request timeout for the agent's call to the gateway chat endpoint. |
| `TOMATO_API_KEY` | Empty | Reference-agent process | Required for agent chat; keep private and out of browser code. |
| `AGENT_TIMEOUT_SECONDS` | `50` | Gateway refund agent | Timeout for each agent-to-gateway chat-completion request; outer Vercel function is limited to 60 seconds. |

## 6. **API Contract & Evaluation Hooks Reference**

Normal APIs use `Authorization: Bearer <team-api-key>`. Prompt, eval, metrics,
and trace routes use the same team-scoped `get_team` dependency. The two
`/api/eval/*` hooks are different: they are gated by `ENABLE_EVAL_HOOKS` and
are **not authenticated**.

### Chat completion

`POST /v1/chat/completions`

Headers: `Authorization: Bearer <key>`; optional
`X-Tomato-Chaos: fail-provider=groq|gemini`,
`X-Tomato-AB-Split: 0..100`, and `X-Tomato-AB-Variant: A|B`;
`Content-Type: application/json`.
The body requires `model` and `messages`; `stream` defaults false. Extra
fields are allowed and forwarded.

```json
{
  "model": "auto",
  "messages": [{"role": "user", "content": "Hello"}],
  "stream": false
}
```

Optional OpenAI fields include `tools`, `tool_choice`, `response_format`,
`temperature`, and other extra properties. The gateway forwards tools and
tool calls; it does not execute tool calls.

The schema-validation form accepted in `response_format` is:

```json
{
  "type": "json_schema",
  "json_schema": {
    "name": "answer",
    "schema": {
      "type": "object",
      "properties": {"answer": {"type": "string"}},
      "required": ["answer"]
    }
  }
}
```

* Non-stream: provider OpenAI chat-completion JSON, with headers
  `X-Request-ID`, `X-Tomato-Provider`, `X-Tomato-Model`, and
  `X-Tomato-Cache` (`HIT`, `MISS`, or `BYPASS`).
* Stream: HTTP 200 `text/event-stream`; each data event is provider JSON and
  final event is `data: [DONE]`.
* Common statuses: 200 success; 400 blocked prompt/invalid requested schema
  or chaos header; 401 missing/invalid/expired key; 422 Pydantic validation;
  429 RPM/budget limit; 502 provider rejection, invalid provider output, or
  invalid schema output after repair; 503 provider outage, cache/usage
  dependency error, or trace-publish failure for a successful response.
* The 429 response is the OpenAI-style object documented in M3. Most other
  `HTTPException`s use FastAPI's `{"detail": ...}` envelope.

### Refund agent

The Postgres demo orders table/index is created idempotently during gateway
startup if absent, then seeded if empty. The
following routes require `Authorization: Bearer <team-key>`:

- `GET /api/agent/orders` returns order IDs, products, amounts, statuses, and
  delivery/refund dates. Customer phone and Aadhaar values are not returned.
- `POST /api/agent/chat` accepts `{"message":"...","api_key":"..."}` and
  authenticates that key against `api_keys`. The gateway derives its public
  `/v1` URL from the incoming request, runs the async refund agent, and returns the final
  assistant response, PII-redacted request text, tool calls, execution log,
  and trace IDs. The dashboard displays the redacted request, not the original
  input.
- `POST /api/agent/reset` restores the four synthetic demo orders to their
  initial state. This changes shared demo data; do not reset while others are
  using it.

Every model turn is sent through `/v1/chat/completions`, and refund issuance
locks and rechecks its order row in Postgres. The Next.js dashboard includes
the **Refund Agent Playground** and links returned request IDs to Gateway
Traces. The CLI/scenario runner in `reference-agent/` calls these same routes;
it does not require a local orders database.

### Evaluation hooks (development/provisioning only)

`POST /api/eval/team` is available only when
`ENABLE_EVAL_HOOKS=true`. It has no Bearer authentication. Request body:

```json
{
  "rpm": 60,
  "budget_inr": 250,
  "token_budget": 100000,
  "blocked_topics": ["restricted topic"],
  "default_policy": "cheapest"
}
```

All fields are optional; `default_policy` defaults to `cheapest` and is one of
`cheapest`, `fastest`, `best_quality`. Omitted `rpm` defaults to 60; an
explicit `null` RPM disables the team RPM cap. `budget_inr` may be zero or
positive; `null` means unlimited and zero rejects requests immediately.
`token_budget` must be a positive integer. Response is
`200 {"api_key":"tomato_..."}`. Storage errors return 503; disabled hook
returns 404.

`GET /api/eval/providers` is also gated and unauthenticated. Response:
`200 {"providers":["groq","gemini"]}`; disabled hook returns 404.

### Prompt registry

All are team-key authenticated.

`POST /api/prompts` request: `{"slug":"support-assistant","content":"..."}`.
Slug must match `[a-z0-9]+(?:-[a-z0-9]+)*`, max length 200; content length is
1..20,000. Response `201`:

```json
{"slug":"support-assistant","version":1,"content":"...","active":true}
```

Later versions are inactive. Creation can return 409 on a concurrent
version-number conflict or 503 on storage failure; invalid input is 422.

`POST /api/prompts/{slug}/promote/{version}` takes no body. A positive integer
version is required. Response is the same prompt response schema with the
selected version active. Status: 200, 404 if the team has no matching version,
409 on an integrity conflict, 422 for a version below 1, or 503 for storage
failure.

`GET /api/prompts/{slug}/active` takes no body and returns the same
`PromptResponse`; status 200, 404 when no active version exists, 503 for
storage failure.

### Evaluation runs

`POST /api/evals/run` is team-key authenticated and returns HTTP 202 after
storing/queueing:

```json
{
  "slug": "support-assistant",
  "v1": 1,
  "v2": 2,
  "dataset": [
    {"input": "What is 2 + 2?", "expected_output": "{\"answer\":4}"}
  ]
}
```

Slug uses the same pattern as prompt create. `v1` and `v2` must be positive
and different. Dataset has 1..100 rows; each `input` and `expected_output` is
1..10,000 characters. Response is `{"id":"<uuid>","status":"pending"}`.
Statuses include 404 for a missing prompt version, 422 for invalid input, and
503 for storage/queue errors.

`GET /api/evals?limit=10` returns `{"runs":[...]}`; limit is 1..50.
`GET /api/evals/{run_id}` returns one run or 404, scoped to the caller's team.
Run schema:

```json
{
  "id": "<uuid>",
  "name": "support-assistant:v1-v2",
  "status": "pending",
  "results": null,
  "created_at": "<ISO timestamp>",
  "completed_at": null
}
```

Completed `results` contains `slug`, `dataset_size`, and `comparisons.v1` /
`comparisons.v2` objects with `version` and `providers.groq` /
`providers.gemini` scoring fields described in M6. A failed whole run reports
`results: {"error":"..."}`.

### Metrics and traces

`GET /api/metrics/summary?window_hours=24` is team-key authenticated; query
range 1..720. Returns:

```json
{
  "window_hours": 24,
  "total_requests": 0,
  "p50_latency_ms": 0,
  "p95_latency_ms": 0,
  "error_rate": 0,
  "cache_hit_rate": 0,
  "total_spend_inr": "0",
  "spend_by_team": [{
    "team_id":"<uuid>",
    "team_name":"<team>",
    "spent_inr":"0",
    "budget_inr":null,
    "remaining_inr":null,
    "utilization_pct":null
  }]
}
```

`spend_by_team` reports the authenticated team's lifetime `spent_inr` and
allocated budget; `total_spend_inr` remains spend within `window_hours`.
Remaining budget is clamped to zero. Utilization is `null` for an unlimited or
zero-value budget.

`GET /api/metrics/ab?window_hours=24` returns the same time-window aggregate
fields grouped under `variants.A` and `variants.B`; groups with no traces
contain zero values. A/B traffic uses `X-Tomato-AB-Split` to select the
percentage routed to Gemini and optionally accepts `X-Tomato-AB-Variant` to
force a variant. `X-Tomato-AB-Variant` is returned in the response and
persisted in the trace request metadata.

`GET /api/traces?limit=50` is team-key authenticated; limit is 1..100.
Response: `{"traces":[...]}`. Each trace contains `request_id`, `provider`,
`model`, `tokens`, `cost_inr`, `latency_ms`, `cache_hit`, `fallback_used`,
`status`, `request`, `response`, and `created_at`. Both APIs return 503 on
database errors.

`GET /health` is unauthenticated and returns `{"status":"ok"}`. This is the
only health endpoint defined in the gateway.

### Optional local reference-agent web client

The optional local `reference-agent/web.py` client exposes:

* `GET /`: HTML chat interface (`text/html`).
* `GET /health`: `{"status":"ok"}`.
* `POST /chat`: JSON body `{"message":"..."}`. The server reads
  `TOMATO_API_KEY` and `GATEWAY_BASE_URL` from its environment and forwards
  the request to the authenticated gateway `/api/agent/chat` endpoint. Response:

  ```json
  {
    "assistant_response": "Customer-facing answer",
    "redacted_request": "Please check order ORD-1001; phone [REDACTED_PHONE]",
    "tool_calls": [],
    "execution_log": [],
    "trace_ids": ["<gateway-request-id>"]
  }
  ```

  It returns 503 when `TOMATO_API_KEY` is not configured and forwards gateway
  errors. Invalid input is FastAPI 422. The local web client does not own order
  storage or run the agent loop.

The Next.js dashboard routes all data requests directly from the browser to
the gateway.

## 7. **Local Development & Operations Runbook**

### Bootstrap

1. Use Python 3.11+ and Node.js 20+. Configure reachable PostgreSQL with
   pgvector and Redis-compatible services. Neon and Upstash can also be used
   for local development. Set environment variables in the shell; the Python
   app does not automatically load `.env`.
2. Initialize the database explicitly:

   ```powershell
   python -m gateway.db.init_db
   ```

   This creates the vector extension/tables and applies migrations. It is
   safe to rerun. Gateway startup only applies team-constraint DDL if its
   schema check finds a missing or mismatched column.
3. Start the gateway in one terminal and the frontend in another:

   ```powershell
   uvicorn gateway.main:app --reload --env-file .env --host 127.0.0.1 --port 8000
   ```

   ```powershell
   cd frontend
   npm install
   npm run dev
   ```

   The dashboard opens at `http://localhost:3000`; its local Next.js rewrites
   proxy `/api/*` and `/v1/*` to `http://localhost:8000`.
4. For controlled development provisioning only, set `ENABLE_EVAL_HOOKS=true`
   and request a team key:

   ```powershell
   curl.exe -sS -X POST http://localhost:8000/api/eval/team `
     -H "Content-Type: application/json" -d "{}"
   ```

   Store the returned key as `TOMATO_API_KEY` for the reference agent and set
   `ENABLE_EVAL_HOOKS=false` after provisioning. The hook is unauthenticated.
5. Set `GROQ_API_KEY` and `GEMINI_API_KEY` for provider use. Gemini uses
   `gemini-3.5-flash-lite` for chat and `gemini-embedding-2` for 768-dimensional
   cache vectors. See `reference-agent/README.md` for the CLI/browser commands.

### Inspect health, logs, Postgres, Redis

```powershell
# Local processes:
Invoke-WebRequest http://localhost:8000/health
```

Follow the Uvicorn, Next.js, and reference-agent terminal windows for logs.

Query recent traces using `psql` and the configured Postgres URL:

```powershell
psql $env:DATABASE_URL -c "SELECT request_id, team_id, provider, model, tokens, cost_inr, latency_ms, cache_hit, fallback_used, status, created_at FROM traces ORDER BY created_at DESC LIMIT 20;"
```

Inspect Upstash/Redis trace stream and keys:

```powershell
redis-cli -u $env:REDIS_URL XINFO STREAM tomato:traces
redis-cli -u $env:REDIS_URL XRANGE tomato:traces - + COUNT 10
redis-cli -u $env:REDIS_URL --scan --pattern "tomato:*"
redis-cli -u $env:REDIS_URL HGETALL "tomato:usage:<team-uuid>"
redis-cli -u $env:REDIS_URL GET "tomato:rpm:<api-key-uuid>"
redis-cli -u $env:REDIS_URL GET "tomato:circuit:gemini:open"
```

For Vercel deployments, use `vercel logs <deployment-url>` and the Neon and
Upstash provider consoles. Replace `<...>` placeholders with real identifiers.

### Reset behavior

Reset the Postgres demo orders through the authenticated API or the dashboard's
**Reset Orders** button:

```powershell
Invoke-RestMethod -Method Post `
  -Uri "http://localhost:8000/api/agent/reset" `
  -Headers @{ Authorization = "Bearer $env:TOMATO_API_KEY" }
```

Reset a single Redis key only after confirming the target:

```powershell
redis-cli -u $env:REDIS_URL DEL "tomato:cache_hits:<team-uuid>"
```

Avoid deleting managed Neon or Upstash data to apply schema changes. Rerun
`python -m gateway.db.init_db` instead; it applies idempotent schema updates.

### Tests

Activate the project's selected Windows virtual environment, then run:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
& d:\Learning\ml_learning\Github\wzdm\ai_environment\Scripts\Activate.ps1
python -m pytest gateway\tests reference-agent\tests tests -q
python -m ruff check gateway reference-agent
```

The gateway API tests use fake routers, sessions, Redis, and embedder objects;
order-policy tests use synthetic ORM objects without a database. These tests do
not call paid providers. The live scenario runner is the separate integration
check in section 8.

## 8. **End-to-End Verification & Test Suite (Part 5 Execution Guide)**

These examples assume the gateway is running locally or is deployed to Vercel,
at least one provider key is configured, and
`TOMATO_API_KEY` contains a valid key. Enable `ENABLE_EVAL_HOOKS=true` only
while provisioning keys. For provider tests, ensure the relevant provider is
configured and reachable. Commands use PowerShell `curl.exe`; JSON strings
are intentionally compact to avoid PowerShell's `curl` alias.

### 1. OpenAI contract, `auto`, SSE, and tool calling

Standard non-stream request:

```powershell
$KEY = $env:TOMATO_API_KEY
curl.exe -i http://localhost:8000/v1/chat/completions `
  -H "Authorization: Bearer $KEY" `
  -H "Content-Type: application/json" `
  -d '{"model":"auto","messages":[{"role":"user","content":"Reply with one short greeting."}]}'
```

SSE request:

```powershell
curl.exe -N http://localhost:8000/v1/chat/completions `
  -H "Authorization: Bearer $KEY" `
  -H "Content-Type: application/json" `
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Count from one to three."}]}'
```

Tool definition is forwarded to the model. The gateway returns the model's
tool call; it does not execute this example tool:

```powershell
curl.exe -i http://localhost:8000/v1/chat/completions `
  -H "Authorization: Bearer $KEY" `
  -H "Content-Type: application/json" `
  -d '{"model":"auto","messages":[{"role":"user","content":"Find the weather for Paris using the weather tool."}],"tools":[{"type":"function","function":{"name":"get_weather","description":"Return the weather for a named city.","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}],"tool_choice":"auto"}'
```

Inspect the JSON `choices[0].message.tool_calls` (or streamed deltas) and
`X-Tomato-Provider` / `X-Request-ID` response headers. A real model is
nondeterministic and may answer directly instead of selecting the optional
tool.

### 2. Chaos header failover to Gemini

This simulates a Groq failure and moves it first, then the router skips it and
tries the remaining provider:

```powershell
curl.exe -i http://localhost:8000/v1/chat/completions `
  -H "Authorization: Bearer $KEY" `
  -H "Content-Type: application/json" `
  -H "X-Tomato-Chaos: fail-provider=groq" `
  -d '{"model":"auto","messages":[{"role":"user","content":"Reply with the word fallback."}]}'
```

When Gemini is configured and reachable, expect HTTP 200 and
`X-Tomato-Provider: gemini`.
This code path does not make a failing request to Groq; it deliberately
simulates provider failure.

### 3. PII redaction and persisted PostgreSQL traces

Send synthetic test values only:

```powershell
curl.exe -i http://localhost:8000/v1/chat/completions `
  -H "Authorization: Bearer $KEY" `
  -H "Content-Type: application/json" `
  -d '{"model":"auto","tools":[{"type":"function","function":{"name":"ack","description":"Acknowledge the request","parameters":{"type":"object","properties":{},"additionalProperties":false}}}],"messages":[{"role":"user","content":"My phone is +91 98765 43210, email user@example.in, Aadhaar 1234 5678 9012, PAN ABCDE1234F. Please acknowledge."}]}'
```

The OpenAI response headers contain `X-Request-ID`. After the response
background task has completed, verify stored JSON contains the markers and no
raw identifiers:

```powershell
psql $env:DATABASE_URL -c "SELECT request_id, request::text LIKE '%[REDACTED_PHONE]%' AS phone_masked, request::text LIKE '%[REDACTED_EMAIL]%' AS email_masked, request::text LIKE '%[REDACTED_AADHAAR]%' AS aadhaar_masked, request::text LIKE '%[REDACTED_PAN]%' AS pan_masked, position('9876543210' in request::text || response::text) = 0 AS raw_phone_absent, position('user@example.in' in request::text || response::text) = 0 AS raw_email_absent, position('1234 5678 9012' in request::text || response::text) = 0 AND position('123456789012' in request::text || response::text) = 0 AS raw_aadhaar_absent, position('ABCDE1234F' in request::text || response::text) = 0 AS raw_pan_absent FROM traces WHERE request::text LIKE '%[REDACTED_PHONE]%' ORDER BY created_at DESC LIMIT 5;"
```

The mock gateway regression test also captures the provider request payload:

```powershell
python -m pytest gateway\tests\test_api.py -k pii_is_redacted -q
```

The database query verifies persisted trace content; it does not provide
visibility into external provider-side logs. The unit test verifies that
messages handed to the mocked router have already been masked.

### 4. RPM and INR budget 429 enforcement

Provision an RPM-limited team; this hook is unauthenticated and must remain
disabled outside controlled key provisioning:

```powershell
$team = curl.exe -sS -X POST http://localhost:8000/api/eval/team `
  -H "Content-Type: application/json" -d '{"rpm":1}'
$KEY = ($team | ConvertFrom-Json).api_key
$body = '{"model":"auto","tools":[{"type":"function","function":{"name":"ack","description":"Acknowledge","parameters":{"type":"object","properties":{},"additionalProperties":false}}}],"messages":[{"role":"user","content":"Say acknowledged."}]}'
curl.exe -i http://localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d $body
curl.exe -i http://localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d $body
```

The second request within the 60-second counter TTL should be HTTP 429 with
`Retry-After` and the OpenAI-style `rate_limit_error`. The first call requires
a working provider.

Budget checking can be tested after a team has incurred spend, or by seeding
the Redis accounting hash for a disposable team. The budget value is stored as
`NUMERIC(12,2)` in `teams`; use at least `1.00`:

```powershell
$budgetTeam = curl.exe -sS -X POST http://localhost:8000/api/eval/team `
  -H "Content-Type: application/json" -d '{"budget_inr":1.00}'
$BUDGET_KEY = ($budgetTeam | ConvertFrom-Json).api_key
$env:TOMATO_API_KEY = $BUDGET_KEY
$keyHash = python -c "import hashlib,os; print(hashlib.sha256(os.environ['TOMATO_API_KEY'].encode()).hexdigest())"
$teamId = (psql $env:DATABASE_URL -Atc "SELECT team_id FROM api_keys WHERE key_hash = '$keyHash' LIMIT 1").Trim()
redis-cli -u $env:REDIS_URL HSET "tomato:usage:$teamId" spent_inr 1.00
curl.exe -i http://localhost:8000/v1/chat/completions `
  -H "Authorization: Bearer $BUDGET_KEY" -H "Content-Type: application/json" `
  -d '{"model":"auto","messages":[{"role":"user","content":"This is rejected before routing."}]}'
```

The budget call should return HTTP 429 before provider/cache execution. The
seeded usage key is disposable development state; remove it only after
verifying the exact key. Existing `tomato:usage` hashes have no TTL.

### 5. Reference refund agent and dashboard traces

Set the reference-agent URL to the local gateway or Vercel deployment, then
run the multi-turn scenarios:

```powershell
$env:GATEWAY_BASE_URL = "http://localhost:8000/v1"
# For a deployment instead:
# $env:GATEWAY_BASE_URL = "https://<your-deployment>.vercel.app/v1"
python reference-agent/run_scenarios.py
```

The scenario runner resets the shared Postgres demo orders, then executes three
multi-turn flows: eligible refund with synthetic phone/Aadhaar/PAN input,
expired refund, and not-yet-delivered order. It verifies refund policy
outcomes, collects the request IDs returned by the gateway agent, waits for
`/api/traces` persistence, checks tool-call turns, and fails on raw PII or
missing redaction markers. Trace persistence is performed by the gateway
response background task; no separate trace consumer is needed.

The local dashboard at `http://localhost:3000` or deployed dashboard asks for
the team key. Enter the same key in the browser; it is kept in that browser's
`localStorage`. The dashboard polls `/api/metrics/summary`, `/api/traces`, and
`/api/evals`. Tool-call turns are separate chat-completion requests, so their
request IDs are individually represented in the trace table.

## 9. **Production & Vercel Deployment Guide**

The repository's `vercel.json` configures Vercel Services: one FastAPI
service (`gateway.main:app`, rooted at the repository) and one Next.js service
(root `frontend/`). Vercel Services is a Beta feature; this deployment uses
the native Python and Next.js runtimes.

1. **Connect the repository.** Import the repository into Vercel, enable
   Services if prompted, and keep the project root at the repository root.
   `requirements.txt` delegates to `gateway/requirements.txt`; the frontend
   service installs `frontend/package.json`.
2. **Configure managed services and secrets.** Create Neon Postgres with
   pgvector enabled and Upstash Redis. Add `DATABASE_URL` and `REDIS_URL`
   using the Neon asyncpg/TLS and Upstash `rediss://` connection strings.
   Also set `GROQ_API_KEY` and `GEMINI_API_KEY`. Keep
   `ENABLE_EVAL_HOOKS=false` in production; the team provisioning hook is
   unauthenticated when enabled. Leave `NEXT_PUBLIC_API_URL` unset so the
   browser uses the shared Vercel origin.
3. **Initialize the database once.** Run `python -m gateway.db.init_db` from a
   trusted environment using the same Neon `DATABASE_URL`. This creates the
   `vector` extension and platform tables and applies migrations. Gateway
   startup idempotently creates the `orders` table/index if missing and seeds
   the four sample orders when it is empty.
4. **Deploy and confirm routing.** Deploy with `vercel deploy --prod`.
   Top-level rewrites send `/v1/(.*)` and `/api/(.*)` to FastAPI before the
   catch-all routes other paths to Next.js. The Next.js dashboard API calls
   are relative, so browser requests share the same origin and need no CORS
   exception.
5. **Account for in-process background work.** The gateway function has
   `maxDuration: 60`; trace writes and eval runs execute in FastAPI
   `BackgroundTasks` within that invocation. Eval datasets are limited to
   10 items. These tasks are not a durable queue: a function timeout or
   platform termination can interrupt work, so use smaller eval datasets and
   monitor run status.
6. **Use the reference agent.** It is deployed in the gateway; use the
   dashboard's Refund Agent Playground or call `/api/agent/chat`. The CLI and
   scenario runner can also be run locally with `GATEWAY_BASE_URL` set to
   `https://<deployment>.vercel.app/v1`. Keep `TOMATO_API_KEY` in the client
   process and never expose it as a public frontend build variable.
7. **Inspect operations.** Use `vercel logs <deployment-url>` for gateway
   function logs, Neon for SQL/trace inspection, and Upstash for Redis keys
   and `tomato:traces`. Trace events are written directly to Neon by the
   gateway background task.
