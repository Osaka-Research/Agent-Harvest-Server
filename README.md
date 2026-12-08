# Agent-Harvest-Server

**Lightweight FastAPI server that exposes the [Hermes Agent (`harvest`)](https://github.com/NousResearch/hermes-agent) CLI over authenticated HTTP with zero external queue dependencies.**

[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.99%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)](./Dockerfile)
[![License: MIT](https://img.shields.io/github/license/Osaka-Research/Agent-Harvest-Server)](./LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/Osaka-Research/Agent-Harvest-Server?style=social)](https://github.com/Osaka-Research/Agent-Harvest-Server)

[Quick Start](#quick-start) · [Deploy to Render](#deploy-to-render) · [How It Works](#how-it-works) · [Features](#features) · [API Reference](#api-reference) · [Configuration](#configuration)

```mermaid
flowchart LR
    C[HTTP Client] -->|Bearer Token + Prompt| F[FastAPI app.py :8000]
    F -->|Log run state| DB[(SQLite WAL\nagent.db)]
    F -->|Write prompt.txt & spawn| H[python -m harvest run\nper-run session-dir]
    H -->|Env passthrough| P[LLM Provider APIs]
    H -->|stdout / stderr / JSON| F
    F -->|run_id + status + output| C
```

---

## Why Agent-Harvest-Server

Running `harvest` from a local shell works for interactive sessions, but calling it from CI pipelines, webhooks, or remote apps usually forces you to set up SSH tunnels or a full broker-and-worker stack. **Agent-Harvest-Server** wraps the CLI in a single-file FastAPI service (`app.py`) backed by SQLite WAL and per-run session directories, ready to run in Docker or deploy via `render.yaml`.

| Capability | Agent-Harvest-Server | Local CLI Only | Custom Broker + Worker Stack |
| :--- | :--- | :--- | :--- |
| **Remote HTTP API** | `/v1/prompt`, `/v1/run/{id}`, `/v1/runs` | Local terminal only | Requires custom API service |
| **Authentication** | Bearer token (`HARVEST_API_TOKEN`) | OS / shell access | Requires custom auth layer |
| **Run Persistence** | SQLite WAL (`agent.db`) + per-run dirs | Manual log files | External DB + message broker |
| **Infrastructure** | Single container (`app.py` + SQLite) | Developer machine | API + Redis/RabbitMQ + workers |
| **Deployment** | One-click `render.yaml` or `docker run` | Manual local install | Multi-service orchestration |

---

## Features

- **Bearer-Authenticated Endpoints**: Protects `/v1/prompt`, `/v1/run/{run_id}`, and `/v1/runs` with `Authorization: Bearer <HARVEST_API_TOKEN>` while keeping `/v1/health` and `/` open for uptime probes.
- **Isolated Per-Run Workspaces**: Creates `/var/data/harvest/runs/<run_id>/prompt.txt` for every request and runs `python -m harvest run --prompt-file ... --session-dir ... --session-id ...` with `HARVEST_RUN_ID` injected into the environment.
- **Zero-Broker SQLite WAL State**: Tracks `run_id`, `session_id`, `prompt`, `status`, `stdout`, `stderr`, structured `output`, `duration_ms`, timestamps, and `exit_code` in `$HARVEST_STATE_DIR/agent.db`.
- **Bounded Prompts & Tail Capture**: Enforces `HARVEST_MAX_PROMPT_BYTES` (default `8192` bytes, returning HTTP `413` if exceeded), enforces `HARVEST_RUN_TIMEOUT_S` (default `60`s), extracts any trailing JSON object line into `output`, and tails `stdout`/`stderr` to the last `4096` characters.
- **Credential Passthrough**: Forwards provider keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and any other container env vars) directly to the `harvest` subprocess without baking secrets into the image.
- **Two-Stage Docker & Render Blueprint**: Installs `NousResearch/hermes-agent` into `/app/harvest/.venv` using `uv` on `python:3.13-slim`, configures a Docker `HEALTHCHECK` on port `8000`, and ships `render.yaml` with a 1 GB persistent disk at `/var/data`.

---

## Quick Start

Run the service locally in Docker in three steps:

### 1. Clone and build the image

```bash
git clone https://github.com/Osaka-Research/Agent-Harvest-Server.git
cd Agent-Harvest-Server
docker build -t harvest-agent .
```

> Note: The first build clones `NousResearch/hermes-agent` and installs its dependencies into `/app/harvest/.venv` (expect a ~1.5 GB final image).

### 2. Start the server

Generate a bearer token and mount a local directory for SQLite persistence:

```bash
export HARVEST_API_TOKEN=$(openssl rand -hex 32)
docker run --rm -p 8000:8000 \
  -e HARVEST_API_TOKEN="$HARVEST_API_TOKEN" \
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \
  -v "$(pwd)/state:/var/data" \
  harvest-agent
```

### 3. Verify health and run a prompt

```bash
# Public health check
curl http://127.0.0.1:8000/v1/health

# Execute a prompt (authenticated)
curl -X POST http://127.0.0.1:8000/v1/prompt \
  -H "Authorization: Bearer $HARVEST_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "list files in /tmp and summarize", "session_id": "demo-1"}'
```

Expected health response:

```json
{
  "ok": true,
  "harvest_dir": "/app/harvest",
  "harvest_python": "/app/harvest/.venv/bin/python",
  "harvest_python_exists": true,
  "db_path": "/var/data/harvest/agent.db",
  "version": "0.1.0"
}
```

---

## Deploy to Render

This repository includes a [`render.yaml`](./render.yaml) blueprint configured for Docker runtime, `/v1/health` probing, and a 1 GB persistent disk mounted at `/var/data` (using the Render Starter plan, 1 GB RAM, since the free tier can OOM during `harvest` execution).

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/Osaka-Research/Agent-Harvest-Server)

After Render creates the `harvest-agent` service:

1. Set `HARVEST_API_TOKEN` in the Render dashboard environment variables (e.g. from `openssl rand -hex 32`).
2. Add your model provider credentials (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, etc.).
3. Verify the live service at `GET https://<your-service>.onrender.com/v1/health`.

---

## How It Works

1. `POST /v1/prompt` validates the bearer token and prompt byte length (`<= HARVEST_MAX_PROMPT_BYTES`), generates a hex `run_id` (and `session_id` if omitted), and inserts a `queued` row into SQLite.
2. `execute_run()` creates `/var/data/harvest/runs/<run_id>/prompt.txt`, updates the row to `running`, and executes `/app/harvest/.venv/bin/python -m harvest run` synchronously via `subprocess.run` with `timeout=HARVEST_RUN_TIMEOUT_S`.
3. When the subprocess exits (or times out), `app.py` scans `stdout` from the bottom for a valid JSON line (`output`) and updates SQLite with `status` (`done`, `error`, or `timeout`), `duration_ms`, `exit_code`, `stdout`, and `stderr`.
4. `GET /v1/run/{run_id}` returns the run metadata, parsed `output`, and the last 4,096 characters of `stdout` and `stderr`.

### Project Structure

```text
Agent-Harvest-Server/
├── app.py             # FastAPI app, bearer auth, SQLite WAL state, and harvest runner
├── Dockerfile         # Two-stage Python 3.13 build cloning NousResearch/hermes-agent
├── render.yaml        # Render blueprint (Docker, starter plan, 1 GB /var/data disk)
├── requirements.txt   # FastAPI, Pydantic, Starlette, and Uvicorn dependencies
└── web/               # Static landing page (index.html + themes/) served at GET /
```

---

## API Reference

All `/v1/*` routes except `/v1/health` require `Authorization: Bearer <HARVEST_API_TOKEN>`.

| Method & Path | Auth | Description |
| :--- | :--- | :--- |
| `GET /` | None | Serves `web/index.html` if present, or JSON service metadata |
| `GET /v1/health` | None | Liveness check returning `harvest_dir`, `harvest_python_exists`, `db_path`, and `version` |
| `POST /v1/prompt` | Bearer | Enqueues and runs a prompt synchronously; returns `run_id`, `session_id`, and final `status` |
| `GET /v1/run/{run_id}` | Bearer | Returns `status`, `duration_ms`, `exit_code`, `stdout_tail`, `stderr_tail`, and `output` |
| `GET /v1/runs` | Bearer | Lists recent runs (`?session_id=...&limit=20`, `limit` clamped to `1..100`) |

### `POST /v1/prompt`

Request body:

```json
{
  "prompt": "list files in /tmp and summarize",
  "session_id": "abc123"
}
```

Response:

```json
{
  "run_id": "9f8a7b6c5d4e...",
  "session_id": "abc123",
  "status": "done"
}
```

Possible `status` values: `queued`, `running`, `done`, `error`, `timeout`.

### `GET /v1/run/{run_id}`

```bash
curl https://<your-service>.onrender.com/v1/run/9f8a7b6c5d4e... \
  -H "Authorization: Bearer $HARVEST_API_TOKEN"
```

```json
{
  "run_id": "9f8a7b6c5d4e...",
  "status": "done",
  "duration_ms": 4521,
  "exit_code": 0,
  "stdout_tail": "...",
  "stderr_tail": null,
  "output": "{\"result\": \"...\"}"
}
```

---

## Configuration

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HARVEST_API_TOKEN` | *(required)* | Bearer token clients must send in `Authorization: Bearer <token>` |
| `HARVEST_STATE_DIR` | `/var/data/harvest` | Directory for SQLite (`agent.db`) and per-run directories (`runs/`) |
| `HARVEST_DIR` | `/app/harvest` | Working directory containing the cloned `hermes-agent` codebase |
| `HARVEST_PYTHON` | `/app/harvest/.venv/bin/python` | Python interpreter used to run `python -m harvest run` |
| `HARVEST_RUN_TIMEOUT_S` | `60` | Per-run subprocess timeout in seconds |
| `HARVEST_MAX_PROMPT_BYTES` | `8192` | Maximum request prompt size in bytes (returns HTTP `413` if exceeded) |
| `PORT` | `8000` | Port bound by `uvicorn` when running `app.py` directly |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | *(optional)* | Provider credentials passed through to the `harvest` subprocess |

### Operational Notes

- **Synchronous execution**: `POST /v1/prompt` blocks until `execute_run()` completes (no SSE or WebSocket streaming).
- **Persistent storage**: Mount a volume at `/var/data` (or set `HARVEST_STATE_DIR`) so `agent.db` and run artifacts survive container restarts.

---

## License

MIT License — see [`LICENSE`](./LICENSE) for details.

If this project saved you time, consider starring the repository so others can find it.
