# syntax=docker/dockerfile:1
#
# Hardened image: Chainguard (Wolfi) Python, no shell or package manager at runtime,
# runs as uid 65532. Base images are pinned by digest — bump the digests (e.g. via
# Dependabot/Renovate) to pick up fixes. pyproject.toml caps Python at <3.16, so the
# build fails loudly when Chainguard's "latest" moves to the next Python minor.

# ---- build stage: resolve dependencies into /app/.venv ----
FROM cgr.dev/chainguard/python:latest-dev@sha256:c9e227728a89287915761e95a34202b24a1d0f025fba002b28541ce8d0c8ef25 AS builder

USER root

ENV POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=1 \
    POETRY_VIRTUALENVS_CREATE=1 \
    POETRY_CACHE_DIR=/tmp/poetry_cache \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Poetry lives in its own venv so it never ends up in the app venv
RUN python -m venv /opt/poetry && /opt/poetry/bin/pip install --no-cache-dir poetry==2.1.1

WORKDIR /app
COPY pyproject.toml poetry.lock ./
RUN --mount=type=cache,target=$POETRY_CACHE_DIR \
    python -m venv --without-pip /app/.venv \
 && /opt/poetry/bin/poetry install --without dev --no-root \
 && rm -rf /app/.venv/lib/python3.*/site-packages/pip* /app/.venv/bin/pip* \
 && mkdir -p /app/data

# ---- runtime stage ----
FROM cgr.dev/chainguard/python:latest@sha256:5ead6b6baafa42750708f927b9caf2d724b8cefe436c95eec76de4deb678c429 AS runtime

ENV VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:/usr/bin:/bin" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CHECKPOINT_DB_PATH=/app/data/checkpoints.db

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
# The only writable path: the SQLite checkpoint store
COPY --chown=65532:65532 --from=builder /app/data /app/data
COPY src ./src

# The commit the image is built from, for GET /monitoring/telemetry
ARG GIT_COMMIT=""
ENV GIT_COMMIT=$GIT_COMMIT

# mcp_servers.json is gitignored (deployment-specific) so it is not baked into
# the image — mount it at /app/mcp_servers.json (see docker-compose.yml) or set
# MCP_SERVERS_FILE to a mounted path. Without it, Opey loads no MCP tools.

USER 65532:65532
EXPOSE 5000

ENTRYPOINT ["/app/.venv/bin/python", "src/run_service.py"]
