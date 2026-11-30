# One image for every sentrel process. The default command serves the API; the others run as
# `sentrel <command>` (forwarder, scheduler, simulator, fake vendors, migrate, seed).
# Base images are pinned by digest (the multi-arch index, so amd64 and arm64 both resolve);
# Dependabot bumps them.

# --- ui: build the React app --------------------------------------------------------------
# node 22.23.3-slim
FROM node:26-slim@sha256:abe7e5a82b61a8ef67b315b85497c9e65173387ccf2f4a029248184b8e020be5 AS ui
WORKDIR /ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci
COPY ui/ ./
RUN npm run build

# --- builder: resolve and install the locked Python dependencies -------------------------
# python 3.12.15-slim
FROM python:3.12-slim@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704 AS builder
# uv 0.11.21
COPY --from=ghcr.io/astral-sh/uv:0.11.21@sha256:ff07b86af50d4d9391d9daf4ff89ce427bc544f9aae87057e69a1cc0aa369946 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app
# Dependencies first, from the two lock inputs alone, so this layer is cached across code edits.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md alembic.ini ./
COPY src/ src/
COPY migrations/ migrations/
RUN uv sync --frozen --no-dev --no-editable

# --- runtime: slim, non-root ---------------------------------------------------------------
FROM python:3.12-slim@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704 AS runtime
ENV PYTHONUNBUFFERED=1 PATH=/app/.venv/bin:$PATH
RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin sentrel
WORKDIR /app
COPY --from=builder /app/.venv .venv
COPY --from=builder /app/alembic.ini ./
COPY --from=builder /app/migrations migrations
COPY --from=ui /ui/dist ui/dist
# Default blob, dead-letter and seed-output paths are relative (var/); the app tree stays
# root-owned and read-only, so only this directory is writable (a named volume inherits it).
RUN mkdir var && chown sentrel:sentrel var
USER sentrel
EXPOSE 8000
# Shell form so the variable expands; `exec` keeps uvicorn as PID 1 so `docker stop` reaches it.
# Proxy headers (X-Forwarded-*) are trusted only from the hop named in
# SENTREL_FORWARDED_ALLOW_IPS (default: loopback), never from arbitrary clients.
CMD exec uvicorn sentrel.main:create_asgi_app --factory --host 0.0.0.0 --port 8000 --no-access-log --proxy-headers --forwarded-allow-ips "${SENTREL_FORWARDED_ALLOW_IPS:-127.0.0.1}"
