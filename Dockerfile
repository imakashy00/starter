# syntax=docker/dockerfile:1
# ↑ Use the modern Dockerfile syntax (enables --mount=type=cache / bind below).

# =============================================================================
# Production image
#
#   Stage 1 "builder": installs Python dependencies into /app/.venv with uv.
#   Stage 2 "runtime": a clean slim Python image that only receives the venv
#                      and the app source. No compilers, no uv, no build caches
#                      → smaller image, smaller attack surface.
#
# Build locally:  docker build -t starter:local .
# CI builds and pushes it to ghcr.io (see .github/workflows/deploy.yml).
# =============================================================================

# Pull the official uv binary from Astral's image (pinned so builds are reproducible).
FROM ghcr.io/astral-sh/uv:0.11.11 AS uv

# ----------------------------------------------------------------------------
# Stage 1: builder
# ----------------------------------------------------------------------------
# Same Python minor version as .python-version / requires-python.
FROM python:3.13-slim AS builder

# Copy only the uv executable out of the uv image.
COPY --from=uv /uv /usr/local/bin/uv

# UV_COMPILE_BYTECODE: pre-compile .pyc files now, so the read-only container
#                      never needs to write them at runtime (and starts faster).
# UV_LINK_MODE=copy:   copy files out of the cache mount instead of hard-linking
#                      (hard links can't cross the cache-mount boundary).
# UV_PYTHON_DOWNLOADS=0: use this image's Python, never download another one.
# UV_PROJECT_ENVIRONMENT: where `uv sync` creates the virtualenv.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Install dependencies ONLY (not the app code yet). Because pyproject.toml and
# uv.lock change rarely, Docker caches this slow layer and re-uses it on most
# builds. The bind mounts expose the two files without copying them into a layer;
# the cache mount keeps uv's download cache between builds.
#   --frozen               fail if uv.lock is out of date instead of silently re-resolving
#   --no-dev               skip pytest/aiosqlite (test-only tools)
#   --no-install-project   only dependencies; the app itself is plain source files
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

# ----------------------------------------------------------------------------
# Stage 2: runtime
# ----------------------------------------------------------------------------
FROM python:3.13-slim AS runtime

# Labels: `source` links the image to the GitHub repo, which lets the
# workflow's short-lived GITHUB_TOKEN pull this private package during deploys.
# Set `source` to your repository URL (docker build --build-arg REPO_URL=...).
ARG REPO_URL=""
LABEL org.opencontainers.image.title="starter" \
      org.opencontainers.image.source="${REPO_URL}"

# Apply the latest Debian security patches on top of the base image, then delete
# the apt package lists so they don't bloat the image.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

# Create an unprivileged system user (uid 10001) to run the app. If the app is
# ever compromised, the attacker is not root inside the container.
#   --no-create-home + nologin shell: this account can't be used interactively.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app

# Copy the ready-made virtualenv from the builder stage. It stays owned by
# root, so the `app` user can read but never modify it.
COPY --from=builder /app/.venv /app/.venv

# Copy the application code (.dockerignore keeps out .env, .git, tests, etc.).
COPY main.py alembic.ini ./
COPY alembic ./alembic
COPY app ./app

# ---- Data that must survive ------------------------------------------------
# Anything written inside a container is deleted with the container, and every
# deploy replaces it. To keep files, mount a volume over their directory:
#
#                 local (Dockerfile.dev + compose.yaml)   VPS (this file + docker-compose.prod.yml)
#   database      `pgdata` volume                         Neon, outside Docker
#   /app/logs     ./logs in the repo (bind mount)         `starter-logs-blue` / `-green` volumes
#   settings      .env                                    /opt/starter/app.env
#
# The directory must exist here and belong to `app`: a new, empty named volume
# copies its owner from the image. Without the chown it would be root's, and the
# app could not write to it.
#
# There is no VOLUME instruction on purpose. It creates unnamed volumes that a
# new container does not re-use, so the data would still look lost.
#
# To save another directory (e.g. uploads in /app/data), add it to both commands
# below and mount a volume in compose: DOCKER_CHEATSHEET.md, "Keeping your data".
RUN mkdir -p /app/logs && chown app:app /app/logs

# PATH: use the venv's python/uvicorn/alembic by default.
# PYTHONDONTWRITEBYTECODE: never try to write .pyc at runtime (fs is read-only).
# PYTHONUNBUFFERED: send logs straight to `docker logs` without buffering.
# HOME=/tmp: libraries that want a home directory get a writable tmpfs.
# WEB_CONCURRENCY: uvicorn worker processes per container (override in compose).
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    WEB_CONCURRENCY=1

# Everything from here on (including the running app) uses the unprivileged user.
USER app

# Documentation only: the app listens on 8000 inside the container.
EXPOSE 8000

# Docker marks the container healthy/unhealthy using the app's /health route.
# The deploy script waits for "healthy" before sending traffic to it.
# Python's urllib is used because the slim image has no curl.
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

# Start uvicorn (workers come from $WEB_CONCURRENCY).
#   --proxy-headers / --forwarded-allow-ips '*': trust X-Forwarded-For/Proto from
#       the reverse proxy, so the app sees the real visitor IP (rate limiting)
#       and https:// (secure cookies, CSRF origin check, OAuth redirects). Safe
#       only because the app port is never published to the internet; only
#       the reverse proxy can reach it.
#   --timeout-graceful-shutdown: let in-flight requests finish during deploys.
#   --no-server-header: don't advertise "uvicorn" in every response.
CMD ["uvicorn", "main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", \
     "--timeout-graceful-shutdown", "20", \
     "--no-server-header"]
