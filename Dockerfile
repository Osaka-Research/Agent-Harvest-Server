# harvest agent executor — Dockerfile
#
# Two-stage build:
#   1. Clone NousResearch/hermes-agent + create venv + install harvest deps
#   2. Copy venv + server code into a slim runtime image
#
# Image size ~1.5GB on disk. Render free tier RAM (1GB) is tight — bump
# to a paid plan if you see OOMs.

# ── stage 1: builder ─────────────────────────────────────────────
FROM python:3.13-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        git build-essential libffi-dev libssl-dev libsqlite3-dev \
        && rm -rf /var/lib/apt/lists/*

# Clone harvest (the agent codebase) and install it editable
WORKDIR /build
RUN git clone --depth 1 https://github.com/NousResearch/hermes-agent.git harvest
WORKDIR /build/harvest
# harvest uses setuptools>=77; uv is the recommended installer
RUN pip install --no-cache-dir --upgrade 'pip>=26' 'setuptools>=77,<83' uv
# create venv and install harvest with all extras
RUN uv venv .venv
ENV PATH="/build/harvest/.venv/bin:$PATH"
ENV VIRTUAL_ENV="/build/harvest/.venv"
RUN uv pip install --no-cache -e ".[all]"

# ── stage 2: runtime ─────────────────────────────────────────────
FROM python:3.13-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
        libsqlite3-0 ca-certificates \
        && rm -rf /var/lib/apt/lists/*

# copy venv + harvest source from builder
COPY --from=builder /build/harvest /app/harvest

# server code
WORKDIR /srv
COPY app.py /srv/app.py
COPY requirements.txt /srv/requirements.txt
COPY web/ /srv/web/

# install only the API server's own deps (fastapi/uvicorn) — harvest's
# deps are already in the venv from stage 1
RUN pip install --no-cache-dir -r /srv/requirements.txt

ENV HARVEST_DIR=/app/harvest \
    HARVEST_PYTHON=/app/harvest/.venv/bin/python \
    HARVEST_STATE_DIR=/var/data/harvest \
    PYTHONUNBUFFERED=1 \
    PORT=8000

EXPOSE 8000

# Render persistent disk mountpoint (you mount a disk at /var/data in
# the render dashboard). If you don't, runs live in the container's
# ephemeral FS — fine for testing, lost on every redeploy.
RUN mkdir -p /var/data/harvest

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/health', timeout=3).read()" || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]