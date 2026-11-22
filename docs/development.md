# Running sentrel on the host

The [one-command demo](../README.md#quick-start) runs everything in containers. This page runs
the API and the other processes on the host instead, for development; the
[walkthroughs](README.md#walkthroughs) build on it.

## Prerequisites

Docker, [uv](https://docs.astral.sh/uv/) and Python 3.12. The [catalogue and direct ingest](walkthrough/catalogue-and-direct-ingest.md) walkthrough also uses
`curl`, [jq](https://jqlang.org/), and a POSIX shell with `date -u` (bash, zsh, or Git Bash on
Windows).

## Start

```bash
docker compose up -d db
uv run sentrel db upgrade
SENTREL_SEED_PASSWORD=<choose one> uv run sentrel seed
uv run uvicorn sentrel.main:create_asgi_app --factory --port 8000 --no-access-log
```

`seed` is safe to re-run and prints the demo sign-in emails (for example
`admin@northwind-cold.example`); every seeded user gets the password you chose (10+
characters), except viewers when `SENTREL_SEED_VIEWER_PASSWORD` is set too: they get that one.
`SENTREL_SEED_PASSWORD` is read from the process environment only (not from `.env`), so
export it or pass it inline as above. The app writes its own access log line to stderr, so
uvicorn's is switched off.

If port 5432 is already taken, start the database with `SENTREL_DB_PORT=55432 docker compose up -d db`
and point `SENTREL_DATABASE_URL` and `SENTREL_MIGRATION_DATABASE_URL` at that port (see
`.env.example`).

## Tests and checks

Tests run against a real Postgres started by testcontainers, so Docker must be running.

The suite runs in two passes, each in its own pytest process. Tests that start the EMQX
broker container (with its in-process API and forwarder) carry the `e2e` marker and run
separately, so one process never holds Postgres, EMQX and the whole suite in memory at once.

```bash
uv run pytest -m "not e2e"   # fast pass: Postgres only
uv run pytest -m e2e         # broker end-to-end pass: Postgres and EMQX
uv run pytest                # both in one process (needs more memory)
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

The full gate runs the passes one after the other:

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -W error -q -p no:cacheprovider -m "not e2e" && uv run pytest -W error -q -p no:cacheprovider -m e2e
```

A collection guard fails the run if a test uses the `broker` fixture without the `e2e` marker.
