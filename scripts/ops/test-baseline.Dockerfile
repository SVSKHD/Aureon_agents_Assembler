# syntax=docker/dockerfile:1.7
# Test runner image for scripts/ops/test-baseline.sh (docs/ops/test-baseline.md, TD-08).
# Not a server image and never deployed. It carries the tools the suites need that a host may
# lack: FFmpeg (music tests) and a Postgres client matching the test server (the restore
# drill; Debian 13's postgresql-client is 17, as is the production Postgres container).
# Only the dependencies are installed: the code under test is the checkout, mounted
# read-only at /src when the container runs.
FROM python:3.12-slim
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg postgresql-client git openssl \
      shellcheck util-linux ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY pyproject.toml constraints.txt README.md ./
COPY app ./app
RUN python -m venv /opt/venv \
 && pip install -c constraints.txt ".[dev]" \
 && pip uninstall -y aureon-agentic \
 && rm -rf /build
# The host user's UID is passed at run time (--user), so no file written is root-owned.
WORKDIR /src
ENV PYTHONPATH=/src HOME=/tmp
