"""harvest agent executor — FastAPI service.

POST /v1/prompt       → enqueue a run, returns run_id
GET  /v1/run/{id}     → poll run status + output
GET  /v1/health       → liveness + harvest version
GET  /                → static landing page (if present in ./web/)

Auth:  Bearer token via HARVEST_API_TOKEN env var
State: SQLite at $HARVEST_STATE_DIR/agent.db (default /var/data/harvest/)
Exec:  subprocess.run of `python -m harvest` against a fresh --session-dir
       per run, captured stdout/stderr, persisted in the db.

This is intentionally simple. No streaming. No websockets. POST + poll.
"""
import os
import json
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

# ── config from env ─────────────────────────────────────────────
API_TOKEN = os.environ.get("HARVEST_API_TOKEN", "")
if not API_TOKEN:
    raise RuntimeError("HARVEST_API_TOKEN env var required")

STATE_DIR = Path(os.environ.get("HARVEST_STATE_DIR", "/var/data/harvest"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = STATE_DIR / "agent.db"
RUNS_DIR = STATE_DIR / "runs"
RUNS_DIR.mkdir(exist_ok=True)

# Where the harvest codebase lives inside the container.
HARVEST_DIR = Path(os.environ.get("HARVEST_DIR", "/app/harvest"))
# Where the harvest venv python interpreter is.
HARVEST_PYTHON = Path(os.environ.get("HARVEST_PYTHON", str(HARVEST_DIR / ".venv/bin/python")))

RUN_TIMEOUT_S = int(os.environ.get("HARVEST_RUN_TIMEOUT_S", "60"))
MAX_PROMPT_BYTES = int(os.environ.get("HARVEST_MAX_PROMPT_BYTES", "8192"))

app = FastAPI(title="harvest agent executor", version="0.1.0")


# ── auth ────────────────────────────────────────────────────────
def require_auth(authorization: Optional[str] = Header(None)) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[7:].strip()
    if token != API_TOKEN:
        raise HTTPException(status_code=403, detail="invalid token")


# ── db ──────────────────────────────────────────────────────────
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                run_id      TEXT PRIMARY KEY,
                session_id  TEXT,
                prompt      TEXT,
                status      TEXT,   -- queued | running | done | error | timeout
                stdout      TEXT,
                stderr      TEXT,
                output      TEXT,   -- parsed JSON if harvest emitted it
                duration_ms INTEGER,
                created_at  REAL,
                started_at  REAL,
                finished_at REAL,
                exit_code   INTEGER
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at)")


init_db()


# ── request/response models ─────────────────────────────────────
class PromptRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=MAX_PROMPT_BYTES)
    session_id: Optional[str] = None


class PromptResponse(BaseModel):
    run_id: str
    session_id: str
    status: str


class RunStatus(BaseModel):
    run_id: str
    status: str
    duration_ms: Optional[int] = None
    exit_code: Optional[int] = None
    stdout_tail: Optional[str] = None
    stderr_tail: Optional[str] = None
    output: Optional[str] = None


class HealthResponse(BaseModel):
    ok: bool
    harvest_dir: str
    harvest_python: str
    harvest_python_exists: bool
    db_path: str
    version: str


# ── run worker (sync, in-process — fine for free tier) ──────────
def execute_run(run_id: str, prompt: str, session_id: str) -> None:
    """Run the harvest CLI against `prompt`. Persist result in db.

    Strategy: write prompt + session_id to a tmp dir, invoke
    `python -m harvest run --prompt-file ... --session-dir ...`, capture
    stdout/stderr, store everything. The 'output' field captures any JSON
    the agent emitted (harvest prints structured results to stdout in
    --json mode).
    """
    session_dir = RUNS_DIR / run_id
    session_dir.mkdir()
    prompt_file = session_dir / "prompt.txt"
    prompt_file.write_text(prompt)

    started = time.time()
    with db() as conn:
        conn.execute(
            "UPDATE runs SET status='running', started_at=? WHERE run_id=?",
            (started, run_id),
        )

    cmd = [
        str(HARVEST_PYTHON),
        "-m", "harvest",
        "run",
        "--prompt-file", str(prompt_file),
        "--session-dir", str(session_dir),
        "--session-id", session_id,
    ]
    # pass through API keys + model creds from env
    env = os.environ.copy()
    # add a HARVEST_RUN_ID so the agent can correlate
    env["HARVEST_RUN_ID"] = run_id

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(HARVEST_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT_S,
        )
        finished = time.time()
        status = "done" if proc.returncode == 0 else "error"
        output = None
        # harvest sometimes prints a single JSON line at the end; grab it
        for line in proc.stdout.splitlines()[::-1]:
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    json.loads(line)
                    output = line
                    break
                except json.JSONDecodeError:
                    continue
        with db() as conn:
            conn.execute(
                """UPDATE runs
                   SET status=?, stdout=?, stderr=?, output=?,
                       duration_ms=?, finished_at=?, exit_code=?
                   WHERE run_id=?""",
                (status, proc.stdout, proc.stderr, output,
                 int((finished - started) * 1000),
                 finished, proc.returncode, run_id),
            )
    except subprocess.TimeoutExpired as e:
        finished = time.time()
        with db() as conn:
            conn.execute(
                """UPDATE runs
                   SET status='timeout', stderr=?, duration_ms=?, finished_at=?, exit_code=?
                   WHERE run_id=?""",
                (f"timeout after {RUN_TIMEOUT_S}s\n",
                 int((finished - started) * 1000), finished, -1, run_id),
            )
    except Exception as e:
        finished = time.time()
        with db() as conn:
            conn.execute(
                """UPDATE runs
                   SET status='error', stderr=?, duration_ms=?, finished_at=?, exit_code=?
                   WHERE run_id=?""",
                (f"exec error: {e!r}\n",
                 int((finished - started) * 1000), finished, -1, run_id),
            )


# ── routes ──────────────────────────────────────────────────────
@app.get("/v1/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Public — no auth. Used by uptime monitors + render dashboard."""
    return HealthResponse(
        ok=True,
        harvest_dir=str(HARVEST_DIR),
        harvest_python=str(HARVEST_PYTHON),
        harvest_python_exists=HARVEST_PYTHON.exists(),
        db_path=str(DB_PATH),
        version=app.version,
    )


@app.post("/v1/prompt", response_model=PromptResponse, dependencies=[Depends(require_auth)])
def post_prompt(req: PromptRequest) -> PromptResponse:
    if len(req.prompt.encode()) > MAX_PROMPT_BYTES:
        raise HTTPException(status_code=413, detail=f"prompt > {MAX_PROMPT_BYTES} bytes")
    run_id = uuid.uuid4().hex
    session_id = req.session_id or uuid.uuid4().hex
    created = time.time()
    with db() as conn:
        conn.execute(
            """INSERT INTO runs
               (run_id, session_id, prompt, status, created_at)
               VALUES (?, ?, ?, 'queued', ?)""",
            (run_id, session_id, req.prompt, created),
        )
    # execute synchronously — render free tier has 1 worker anyway,
    # and synchronous keeps the API simple (POST returns the run_id,
    # GET /v1/run/{id} to poll).
    execute_run(run_id, req.prompt, session_id)
    # re-read final status (execute_run just updated it)
    with db() as conn:
        row = conn.execute(
            "SELECT status FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
    return PromptResponse(run_id=run_id, session_id=session_id, status=row["status"])


@app.get("/v1/run/{run_id}", response_model=RunStatus, dependencies=[Depends(require_auth)])
def get_run(run_id: str) -> RunStatus:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="run not found")
    # tail stdout/stderr to last ~4KB so responses stay small
    def tail(s: Optional[str]) -> Optional[str]:
        if not s:
            return None
        if len(s) > 4096:
            return "...(truncated)...\n" + s[-4096:]
        return s
    return RunStatus(
        run_id=row["run_id"],
        status=row["status"],
        duration_ms=row["duration_ms"],
        exit_code=row["exit_code"],
        stdout_tail=tail(row["stdout"]),
        stderr_tail=tail(row["stderr"]),
        output=row["output"],
    )


@app.get("/v1/runs", dependencies=[Depends(require_auth)])
def list_runs(session_id: Optional[str] = None, limit: int = 20) -> dict:
    """List recent runs, optionally filtered by session_id."""
    limit = max(1, min(limit, 100))
    with db() as conn:
        if session_id:
            rows = conn.execute(
                """SELECT run_id, session_id, status, duration_ms, created_at
                   FROM runs WHERE session_id=?
                   ORDER BY created_at DESC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT run_id, session_id, status, duration_ms, created_at
                   FROM runs ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
    return {"runs": [dict(r) for r in rows]}


# ── static landing page ─────────────────────────────────────────
LANDING_HTML = Path(__file__).parent / "web" / "index.html"


@app.get("/", include_in_schema=False)
def landing() -> JSONResponse:
    """If web/index.html exists, serve it. Otherwise return a tiny status page."""
    if LANDING_HTML.exists():
        return FileResponse(LANDING_HTML, media_type="text/html")
    return JSONResponse({
        "service": "harvest agent executor",
        "version": app.version,
        "endpoints": ["/v1/health", "/v1/prompt", "/v1/run/{id}", "/v1/runs"],
        "auth": "Authorization: Bearer <HARVEST_API_TOKEN>",
    })


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))