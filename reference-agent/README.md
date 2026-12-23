# Tomato reference customer-support agent

This demo contains a seeded SQLite orders database, an OpenAI-SDK CLI, and a
small browser chat UI. Every model turn, including tool-call turns, is sent to
the Tomato gateway. The agent uses synthetic customer details and enforces its
refund rules again inside the SQLite transaction that issues a refund.

## Configure the gateway and team key

Create a team key through `POST /api/eval/team` in a development environment
with `ENABLE_EVAL_HOOKS=true`, then set the returned key and the gateway URL.
The deployed Vercel origin and local gateway are both supported:

```powershell
$env:TOMATO_API_KEY = "<team-api-key>"
$env:GATEWAY_BASE_URL = "https://<your-deployment>.vercel.app/v1"
# For local development instead:
# $env:GATEWAY_BASE_URL = "http://localhost:8000/v1"
```

The agent defaults to `http://localhost:8000/v1` if `GATEWAY_BASE_URL` is
unset. Keep the API key out of source control and disable
`ENABLE_EVAL_HOOKS` after provisioning.

## Install and run

From the repository root, install the reference-agent dependencies:

```powershell
python -m pip install -r reference-agent/requirements.txt
```

Run the CLI:

```powershell
python reference-agent/cli.py
```

Or start the browser UI on port 8500:

```powershell
uvicorn web:app --app-dir reference-agent --host 127.0.0.1 --port 8500
```

Open `http://localhost:8500`. The SQLite database is created and seeded at the
default path on first use. Reset only the demo data with:

```powershell
python reference-agent/orders.py --reset
```

## Verify refund scenarios and traces

Run three multi-turn refund scenarios against the configured gateway:

```powershell
python reference-agent/run_scenarios.py
```

The scenarios exercise an eligible refund, an expired refund window, and an
undelivered order. One includes synthetic Indian phone and Aadhaar values. The
script verifies each OpenAI request ID appears in the gateway traces, tool-call
turns are present, and raw phone/Aadhaar values are absent from stored traces.
