# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY pyproject.toml constraints.txt README.md ./
COPY app ./app
RUN pip install -c constraints.txt .

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
# The commit this image was built from (scripts/deploy.sh passes AUREON_GIT_SHA). The host
# runtime collector reports it per service (docs/32-devops-monitoring.md). Empty = unknown.
ARG GIT_SHA=""
LABEL org.opencontainers.image.revision=$GIT_SHA
# Proxies whose X-Forwarded-For uvicorn trusts (login rate limits key on client IP).
# Override in .env with the Docker bridge gateway Nginx connects from (see deploy/README.md).
ENV FORWARDED_ALLOW_IPS=127.0.0.1
# Fixed UID/GID so file ownership on /mnt/spasta-data is predictable.
ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd --system --gid ${APP_GID} aureon \
 && useradd --system --uid ${APP_UID} --gid aureon --no-create-home --shell /usr/sbin/nologin aureon
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=aureon:aureon app ./app
COPY --chown=aureon:aureon alembic ./alembic
COPY --chown=aureon:aureon alembic.ini ./
# The sandbox launcher's seccomp profile (app/sandbox/launcher.py DEFAULT_SECCOMP); compose
# also bind-mounts it read-only. Root-owned and read-only for the app user.
COPY --chmod=0444 sandbox/seccomp.json ./sandbox/seccomp.json
USER aureon
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=4).status==200 else 1)"
CMD ["uvicorn", "--factory", "app.main:app_factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--no-server-header", "--timeout-graceful-shutdown", "20"]

# --- coding worker (opt-in) --------------------------------------------------------------
# docker compose --profile coding build coding-worker
# git for worktrees, Node for the frontend's test commands. Tests run with the repo's own
# node_modules / .venv linked in from the checkout, so nothing is installed at task time.
FROM runtime AS coding
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm ca-certificates \
 && rm -rf /var/lib/apt/lists/*
USER aureon
CMD ["python", "-m", "app.workers.coding"]

# --- imaging worker (opt-in) -------------------------------------------------------------
# docker compose --profile imaging build imaging-worker
# Installs the existing /opt/image-agent's Python dependencies (CPU wheels) so its
# entrypoint can run inside this container. Code and models stay in /opt/image-agent,
# bind-mounted read-only at runtime; nothing is downloaded at runtime.
# libgomp1: the OpenMP runtime the image-agent's stable-diffusion.cpp `sd-cli` links against
# (docs/image-agent.md). IMAGE_AGENT_PIP=false skips the Python requirements (torch etc.)
# when the command is sd-cli, which needs none of them.
FROM runtime AS imaging
ARG IMAGE_AGENT_REQUIREMENTS=requirements.txt
ARG IMAGE_AGENT_PIP=true
ARG PIP_EXTRA_INDEX_URL=https://download.pytorch.org/whl/cpu
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=imageagent ${IMAGE_AGENT_REQUIREMENTS} /tmp/image-agent-requirements.txt
RUN if [ "$IMAGE_AGENT_PIP" = "true" ]; then \
      pip install --no-cache-dir --extra-index-url ${PIP_EXTRA_INDEX_URL} \
        -r /tmp/image-agent-requirements.txt; \
    fi \
 && rm /tmp/image-agent-requirements.txt
USER aureon
CMD ["python", "-m", "app.workers.imaging"]

# --- music worker (opt-in) ---------------------------------------------------------------
# docker compose --profile music build music-worker
# FFmpeg/FFprobe for the Aureon Music library and CPU renders (docs/46-music.md). Every tool
# run is sandboxed by app/music/media.py (no shell, minimal env, rlimits, process-group kill).
FROM runtime AS music
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
USER aureon
CMD ["python", "-m", "app.workers.music"]

# --- music worker with the Studio engine (opt-in) -----------------------------------------
# The editor's own compositor and a headless Chromium to run it (docs/58-studio-phase2.md):
#   docker build --target studio-engine -t <image> .
# Only this image has them; the plain music worker stays as it is.
FROM node:24-slim AS studio-engine-page
WORKDIR /build
COPY studio-engine/package.json studio-engine/package-lock.json ./
RUN npm ci --no-audit --no-fund --ignore-scripts
COPY studio-engine ./
RUN npm run build

FROM music AS studio-engine
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium-headless-shell fonts-liberation \
 && rm -rf /var/lib/apt/lists/*
COPY --from=studio-engine-page /build/dist /opt/studio-engine
USER aureon

# --- studio creative runner (opt-in) -----------------------------------------------------
# docker compose --profile studio-creative build studio-creative
# Claude Code for creative Studio jobs (docs/54-studio.md). It gets the spool folder and a Claude
# login, nothing else of Aureon: no .env, no database, no other media.
FROM music AS studio-creative
ARG CLAUDE_CODE_VERSION=2.1.355
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g --no-audit --no-fund @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
 && npm cache clean --force
USER aureon
CMD ["python", "-m", "app.workers.studio_creative"]
