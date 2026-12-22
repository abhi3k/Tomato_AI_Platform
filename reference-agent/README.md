# Tomato reference customer-support agent

This demo includes a seeded SQLite orders database, a command-line agent, and
a small browser chat UI. The agent uses the official OpenAI Python SDK with
`base_url=http://gateway:8000/v1`; all model turns, including tool-call turns,
therefore pass through the Tomato gateway.

The sample orders use synthetic customer details. Refunds are allowed only for
delivered orders within 30 days. The `issue_refund` tool checks this rule again
inside a SQLite transaction, so the model cannot bypass eligibility or issue a
duplicate refund.

## Create a team key

The dashboard and agent need a team API key. Enable the development-only team
endpoint in the root `.env` file:

```text
ENABLE_EVAL_HOOKS=true
```

Start the gateway stack, then create a key:

```powershell
docker compose up -d postgres redis ollama gateway trace-worker
curl.exe -X POST http://localhost:8000/api/eval/team `
  -H "Content-Type: application/json" -d "{}"
```

Copy the returned `api_key` into the root `.env` as `TOMATO_API_KEY`. Keep the
key out of source control and disable `ENABLE_EVAL_HOOKS` after provisioning.
The key is passed to the agent container as an environment variable and is
never sent to the browser.

The Compose Ollama service needs a model pulled before live requests, for
example `docker compose exec ollama ollama pull llama3.2`. For slower local
models, set `OLLAMA_MODEL` and increase `PROVIDER_TIMEOUT_SECONDS` in `.env`;
the agent client timeout is configurable with `OPENAI_TIMEOUT_SECONDS`.

## Run the web or CLI agent

```powershell
docker compose up --build -d customer-agent trace-worker
```

Open [http://localhost:8500](http://localhost:8500), or use the CLI:

```powershell
docker compose run --rm customer-agent python cli.py
```

The SQLite database is persisted in the `reference_orders` Compose volume. Its
path inside the agent container is `/app/data/orders.db`; sample rows are
created on first start. Reset only the demo data when needed:

```powershell
docker compose exec customer-agent python orders.py --db /app/data/orders.db --reset
```

## Verify multi-turn tool calls, PII redaction, and traces

Run the deterministic refund scenarios through the same gateway URL:

```powershell
docker compose run --rm customer-agent python run_scenarios.py
```

The script uses a temporary seeded orders database, tests an eligible refund,
an expired refund window, and an undelivered order. The first scenario includes
synthetic Indian phone and Aadhaar values. It waits for trace-worker
persistence, verifies each recorded tool-call turn by request ID, and fails if
raw PII appears in those traces or if the redaction markers are missing.

For local CLI use outside Compose, set `OPENAI_BASE_URL` to
`http://localhost:8000/v1`; inside Compose the configured URL is
`http://gateway:8000/v1`.
