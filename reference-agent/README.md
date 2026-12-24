# Tomato reference refund agent

The refund agent is deployed as part of the FastAPI gateway and the Next.js
dashboard. Demo orders live in the gateway's Postgres `orders` table; there is
no local SQLite database. The gateway seeds sample orders when the table is
empty and exposes authenticated endpoints:

- `GET /api/agent/orders` lists the demo orders without exposing customer PII.
- `POST /api/agent/chat` runs the agent and returns the final response, tool
  results, execution log, and the `/v1/chat/completions` request IDs.
- `POST /api/agent/reset` restores the demo orders to their initial state.

The refund rules are enforced in the gateway's database tool implementation,
including a row lock around refund issuance. Each model turn is sent through
the OpenAI-compatible gateway using the same team API key.

## Dashboard

Open the local dashboard at `http://localhost:3000` or your deployed Vercel
origin, connect a provisioned team API key, and use **Refund Agent
Playground**. In development, keys can be provisioned through
`POST /api/eval/team` with `ENABLE_EVAL_HOOKS=true`; the dashboard only accepts
an existing key. Production should keep that unauthenticated provisioning hook
disabled.

The sample prompts cover an eligible refund, an expired refund window, and
PII redaction. Use **Reset Orders** to repeat the demo. The execution log links
each agent request directly to its entry in Gateway Traces.

## CLI

From the repository root, set a team key and gateway URL:

```powershell
$env:TOMATO_API_KEY = "<team-api-key>"
$env:GATEWAY_BASE_URL = "http://localhost:8000/v1"
# For Vercel, use:
# $env:GATEWAY_BASE_URL = "https://<your-deployment>.vercel.app/v1"
```

Run the interactive CLI or the end-to-end scenarios:

```powershell
python reference-agent/cli.py
python reference-agent/run_scenarios.py
```

The scenario runner resets the shared demo orders, checks eligible and
ineligible outcomes, and verifies that tool-call requests appear in Gateway
Traces and that phone, Aadhaar, and PAN values are redacted. Do not run it
against a shared demo database while other users are testing.

An optional local browser client can be started with:

```powershell
uvicorn web:app --app-dir reference-agent --host 127.0.0.1 --port 8500
```

It forwards messages to the gateway; set `TOMATO_API_KEY` and
`GATEWAY_BASE_URL` in its environment.
