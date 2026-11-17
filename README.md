# sentrel

A multi-tenant API for monitoring cold-chain facilities: each tenant owns sites, and each site
holds zones such as freezers and chiller rooms. Tenant isolation is enforced by Postgres
row-level security, not just by application filters.

## Prerequisites

Docker, [uv](https://docs.astral.sh/uv/) and Python 3.12.

## Start

```bash
docker compose up -d db
uv run sentrel db upgrade
SENTREL_SEED_PASSWORD=<choose one> uv run sentrel seed
uv run uvicorn sentrel.main:create_asgi_app --factory --port 8000 --no-access-log
```

`seed` is safe to re-run and prints the demo sign-in emails (for example
`admin@northwind-cold.example`); every seeded user gets the password you chose (10+ characters).
`SENTREL_SEED_PASSWORD` is read from the process environment only (not from `.env`), so
export it or pass it inline as above. The app writes its own access log line to stderr, so
uvicorn's is switched off.

If port 5432 is already taken, start the database with `SENTREL_DB_PORT=55432 docker compose up -d db`
and point `SENTREL_DATABASE_URL` and `SENTREL_MIGRATION_DATABASE_URL` at that port (see
`.env.example`).

Try it:

```bash
curl localhost:8000/healthz
curl -s localhost:8000/api/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"admin@northwind-cold.example","password":"<your password>"}'
curl -s localhost:8000/api/v1/sites -H 'authorization: Bearer <accessToken>'
```

Interactive docs are at `/api/v1/docs`.

Create another user (for example a platform administrator):

```bash
uv run sentrel admin create-user --email ops@example.com --display-name "Ops" [--platform-admin]
```

Without `--password` the command prompts for it (hidden, entered twice). Pass
`--password <10+ characters>` instead to set it non-interactively.

A platform admin belongs to no tenant. To act inside one (the tenant-scoped routes), send
`X-Sentrel-Tenant: <tenant slug>` with the request; the header is ignored for everyone else.

## Tests and checks

Tests run against a real Postgres started by testcontainers, so Docker must be running.

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

## Phase 1 endpoints

All under `/api/v1`. Send `Authorization: Bearer <token or service key>`; JSON is camelCase.
`/tenants` routes need platform administration; the rest act inside the caller's tenant.

| Method | Path | Scope |
| --- | --- | --- |
| POST | `/auth/login` | none (unauthenticated) |
| GET | `/auth/me` | any credential |
| POST, GET | `/tenants` | `tenants:manage` |
| GET, PATCH, DELETE | `/tenants/{id}` | `tenants:manage` |
| POST, GET | `/members` | `members:manage` |
| PATCH, DELETE | `/members/{id}` | `members:manage` |
| POST, GET | `/service-principals` | `principals:manage` |
| DELETE | `/service-principals/{id}` | `principals:manage` |
| GET | `/sites`, `/sites/{id}`, `/sites/{site_id}/zones`, `/zones/{id}` | `hierarchy:read` |
| POST, PATCH, DELETE | `/sites`, `/sites/{id}`, `/sites/{site_id}/zones`, `/zones/{id}` | `hierarchy:write` |
