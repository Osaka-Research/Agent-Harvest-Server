# harvest agent executor

A small FastAPI service that wraps the [harvest](https://github.com/NousResearch/hermes-agent)
CLI as a remote-execution endpoint. POST a prompt, the server runs `python -m harvest run`
against it, returns the result.

Hosted on [render](https://render.com) via the included `render.yaml` blueprint.

## Deploy to render

Click the button below. Render reads `render.yaml` from this repo and creates
the `harvest-agent` web service pre-configured (docker runtime, persistent disk,
health check at `/v1/health`). You only need to set two env vars after deploy:

- `HARVEST_API_TOKEN` — bearer token clients send in `Authorization: Bearer ***`
- `OPENAI_API_KEY` (or any provider key) — passed through to the harvest subprocess

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/Osaka-Research/Agent-Harvest-Server)

After clicking, render will:

1. fork/clone this repo to your github account (if you don't already have it)
2. create the `harvest-agent` web service
3. kick off the first docker build (~15 min — clones harvest + builds venv)
4. attach a persistent disk at `/var/data` for sqlite state

Once the service is up (green status in render dashboard), set the two env
vars above under Environment, then test:

```bash
curl https://harvest-agent.onrender.com/v1/health
# {"ok":true,"harvest_dir":"/app/harvest",...}
```

## API

All `/v1/*` endpoints require `Authorization: Bearer <HARVEST_API_TOKEN>`.

### `GET /v1/health`

No auth. Liveness check + harvest metadata. Used by render's health probe.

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

### `POST /v1/prompt`

Enqueue + execute a prompt synchronously. Returns when the run is done.

```bash
curl -X POST https://<your-service>.onrender.com/v1/prompt \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "list files in /tmp and summarize", "session_id": "abc123"}'
```

```json
{
  "run_id": "9f8a7b6c5d4e...",
  "session_id": "abc123",
  "status": "done"
}
```

Request fields:
- `prompt` (required, ≤ 8 KB)
- `session_id` (optional — generated if omitted)

Status values: `queued`, `running`, `done`, `error`, `timeout`.

### `GET /v1/run/{run_id}`

Poll a run's status and output.

```bash
curl https://<your-service>.onrender.com/v1/run/9f8a7b6c5d4e... \
  -H "Authorization: Bearer $TOKEN"
```

```json
{
  "run_id": "9f8a7b6c5d4e...",
  "status": "done",
  "duration_ms": 4521,
  "exit_code": 0,
  "stdout_tail": "...",
  "stderr_tail": null,
  "output": "{...json from harvest if it emitted structured output...}"
}
```

### `GET /v1/runs?session_id=...&limit=20`

List recent runs, optionally filtered by session.

### `GET /`

Static landing page (the cartoony farmer page). No auth.

## Bearer token

Generate one with `openssl rand -hex 32` (64 hex chars). Store it as
`HARVEST_API_TOKEN` in render's dashboard env vars. Never commit it.

## Local dev

```bash
docker build -t harvest-agent .
docker run --rm -p 8000:8000 \
  -e HARVEST_API_TOKEN=$(openssl rand -hex 32) \
  -e OPENAI_API_KEY=$OPENAI_API_KEY \
  -v $(pwd)/state:/var/data \
  harvest-agent
```

Then:
```bash
curl localhost:8000/v1/health
```

## Architecture

- **synchronous execution** — POST blocks until the run finishes. Render free
  tier has 1 worker anyway, and sync keeps the API simple. Upgrade to a
  queue (celery / rq) if you need parallelism.
- **sqlite WAL** — `agent.db` in `/var/data/harvest/`. Backed by render's
  persistent disk (1 GB included). Survives redeploys.
- **per-run session dir** — each run gets `/var/data/harvest/runs/<run_id>/`
  with the prompt + harvest's session files. Useful for debugging.
- **no streaming** — stdout/stderr captured at end, tailed to last 4 KB in
  API responses.

## Costs

- render starter plan: **$7/month** (1 GB RAM, persistent disk)
- model API calls: depends on your usage
- bandwith: render free tier covers ~100 GB/month; starter is unmetered

## Caveats

- harvest is heavy: ~700 MB source, 23 MB venv, imports lazy but cold start
  takes 5-10s after the container is up
- free tier sleeps after 15min idle: first request after sleep = ~30s
- run timeout default 60s — bump `HARVEST_RUN_TIMEOUT_S` for long prompts
- prompt body capped at 8 KB — bump `HARVEST_MAX_PROMPT_BYTES` if needed

## License

MIT. See LICENSE.