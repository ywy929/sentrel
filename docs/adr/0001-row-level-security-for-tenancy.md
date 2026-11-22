# 1. Row-level security for tenancy

## Status

Accepted, 2026-11-22.

## Context

sentrel is multi-tenant: every site, zone, device, reading, alarm, command, event and service
key belongs to exactly one tenant, and all tenants share one database. The usual way to keep
them apart is a `WHERE tenant_id = ...` on every query. That holds only as long as nobody ever
forgets one, across REST routes, background jobs, the MCP tools and the assistant. A single
missed filter is a cross-tenant leak, and a code review is the only thing that would catch it.

The isolation guarantee should sit below the application, where a forgotten filter fails
closed.

## Decision

Every tenant-scoped table has Postgres row-level security **enabled and forced**, with one
policy, `tenant_isolation` (`migrations/rls.py`). A row is visible and writable when the
transaction is in system scope, or in tenant scope with a matching tenant id:

- `tenant_session(tenant_id)` (`src/sentrel/db/session.py`) opens one transaction and sets
  `app.scope` and `app.tenant_id` with `set_config(..., true)`, so the context is local to
  that transaction and can never leak to the next user of a pooled connection.
- A session with no context sees zero rows and every write fails the policy's `WITH CHECK`.
- `system_session()` is the narrow exception (identity lookups, the CLI, tenant
  administration, broker authentication, and the per-tenant fan-out of the sweep, pull and
  tick). Its docstring lists every caller; each fan-out then works inside per-tenant sessions.
- The schema owner (`sentrel_owner`) and the runtime role (`sentrel_app`) are both
  `NOBYPASSRLS` (`docker/postgres-init.sql`). Forcing the policy means even the owner is
  filtered.
- Another tenant's resource answers `404`, the same as one that does not exist.

`tests/test_isolation_sweep.py` checks that every tenant-scoped table is forced, that the app
role sees only its own tenant's rows in each one, and that one tenant's admin finds no trace of
another through the API. `tests/test_rls.py` covers the context rules.

## Alternatives

| Option | Verdict |
| --- | --- |
| Application filters only | Rejected: one missed filter leaks; nothing below the code catches it. |
| Schema per tenant | Rejected: migrations run once per tenant, and connection pools and search paths multiply. |
| Database per tenant | Rejected: operational cost far beyond a demo's tenants; cross-tenant jobs get harder. |
| RLS enabled but not forced | Rejected: the table owner bypasses it, so migrations and owner connections would see everything. |
| Session-level `SET app.tenant_id` | Rejected: survives the transaction and leaks to the next borrower of a pooled connection. |

## Consequences

Positive:

- A forgotten filter returns only the current tenant's rows, never another tenant's, and a
  write for the wrong tenant fails.
- REST, MCP, the assistant and background jobs share one guarantee, because they share the
  session helpers.
- The guarantee is tested against real Postgres, table by table.

Negative:

- Every database access must open a transaction with a context; a session opened any other
  way silently sees nothing, which can look like a bug.
- `system_session()` is an escape hatch that must stay small; adding a caller is a review item.
- Jobs that cover every tenant loop over tenants instead of running one query.
- Tests need a real Postgres (see [0003](0003-testcontainers-over-ci-service-containers.md)).

## Revisit if

- A tenant needs physical separation (its own database) for contractual reasons.
- One table's size makes the policy predicate a measurable cost.
- A connection pooler or proxy that rewrites transactions is put in front of Postgres.
