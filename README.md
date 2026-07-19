# harvest agent executor

A small FastAPI service that wraps the [harvest](https://github.com/NousResearch/hermes-agent)
CLI as a remote-execution endpoint. POST a prompt, the server runs `python -m harvest run`
against it, returns the result.

Hosted on [render](https://render.com) via the included `render.yaml` blueprint.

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

## Deploy to render

1. **create the github repo** (one-time):
   - go to https://github.com/Osaka-Research → New repository → name `Agent-Harvest-Server` → public → create
   - push this code (instructions below)

2. **deploy**:
   - go to https://dashboard.render.com → New → Blueprint
   - connect your github org (`Osaka-Research`)
   - select `Agent-Harvest-Server`
   - render reads `render.yaml` and creates a `harvest-agent` web service
   - **plan**: starter ($7/mo, 1GB RAM) — free tier OOMs because harvest is heavy

3. **set environment variables** in the render dashboard → harvest-agent → Environment:
   ```
   HARVEST_API_TOKEN       = <your bearer token — see below>
   OPENAI_API_KEY          = <optional — pass-through to harvest>
   ANTHROPIC_API_KEY       = <optional>
   HARVEST_RUN_TIMEOUT_S   = 60
   HARVEST_MAX_PROMPT_BYTES = 8192
   ```
   Only `HARVEST_API_TOKEN` is required. The model keys are passed through to the
   harvest subprocess as env vars. Never commit API keys to this repo.

4. **wait for first build** (~15 min). The Dockerfile clones harvest + builds its
   venv inside the image. Watch the build log in the render dashboard.

5. **test**:
   ```bash
   curl https://harvest-agent.onrender.com/v1/health
   curl -X POST https://harvest-agent.onrender.com/v1/prompt \
     -H "Authorization: Bearer $HARVEST_API_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"prompt": "what files are in /tmp?"}'
   ```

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