# AgentOS

AgentOS runs versioned AI workflows with a durable task queue, concurrent workers, model selection, execution traces, and per-run budgets. It includes a workflow studio, FastAPI API, Python client, and a reproducible routing benchmark.

## Run locally

Use Python 3.12 or later. From the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000**. Select the **Text analysis** workflow, enter text, and click **Run workflow**. The run inspector shows two independent tasks followed by a task that combines their outputs. Enable an **Agent** task to try model routing with the built-in mock models. The [interactive API docs](http://127.0.0.1:8000/docs) show every endpoint.

The local runtime uses `agentos.sqlite3`. The original `/runs` endpoints and their data in `runs.sqlite3` are available in local development mode. The studio uses the newer `/api/v1` endpoints.

## Run with PostgreSQL and standalone workers

```bash
docker compose up --build
```

Compose starts PostgreSQL, the API, and a separate worker. It binds the API to loopback and persists the database in a named volume. The bundled database password is for this loopback development stack. Use a private database URL and a protected API for deployment outside your machine.

You can run processes directly with a shared PostgreSQL URL as well:

```bash
python -m pip install -r requirements-postgres.txt
export AGENTOS_DATABASE_URL='postgresql://USERNAME:PASSWORD@HOST:5432/DATABASE'
export AGENTOS_EMBEDDED_WORKERS=0
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

In another terminal, activate the same environment, set the same database URL, and run `python -m agentos.worker --concurrency 2`.

## Authentication and model configuration

Copy `.env.example` to `.env` to configure Docker Compose. For direct Python commands, export values from your shell. Set `AGENTOS_REQUIRE_AUTH=true` with a strong `AGENTOS_API_KEY` for the local workspace, or enable registration with `AGENTOS_ALLOW_REGISTRATION=true`. The dashboard's **API access** dialog supports account sign-in and Bearer tokens. Accounts own independent projects and can issue time-limited viewer or editor tokens. Serve authenticated deployments behind HTTPS.

Models are local and deterministic by default. To enable a real model, set its provider model ID, server-side API key, and input/output token rates as listed in `.env.example`. Then explicitly select `openai` or `gemini` for an agent or task. One microdollar is one millionth of a US dollar. The API enforces its configured reservation ledger before calls. Upstream invoices depend on the provider and the configured prices.

## Use the Python client

```python
from agentos.client import AgentOSClient

with AgentOSClient() as client:
    project = client.list_projects()[0]
    run = client.start_run(project["id"], "demo", "AgentOS   runs workflows")
    result = client.wait_for_run(run["run_id"])
    print(result["result"])
```

## Verify and benchmark

```bash
python -m unittest discover -s tests -v
python -m agentos.benchmark
python scripts/smoke.py
```

The smoke test expects a running API. To include the PostgreSQL lifecycle test, set `AGENTOS_TEST_POSTGRES_URL` to a dedicated test database and install `requirements-postgres.txt`.

For the browser test, activate the Python environment, install Node.js dependencies, and run:

```bash
npm ci
npx playwright install chromium --only-shell
npm run test:browser
```

The benchmark tests four routing policies on seeded, held-out synthetic data. See [architecture and experiment results](docs/design.md) for the method, outcomes, and failure semantics.
