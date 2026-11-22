# 11. No API gateway

## Status

Accepted, 2026-11-22.

## Context

A public API usually sits behind a gateway that terminates TLS, authenticates callers, applies
rate limits and quotas, adds request ids and routes to services. sentrel is one service
([0002](0002-one-fastapi-service-for-api-mcp-and-assistant.md)) behind a Cloudflare Tunnel
([0008](0008-deploy-on-one-host-behind-a-cloudflare-tunnel.md)). Most of a gateway's jobs are
already done, either by the edge or by the app, and are tested there.

## Decision

No gateway between Cloudflare and the app. The jobs are split:

- **Cloudflare's edge:** TLS, DNS, and the path allow-list; everything not listed is a 404.
- **The app:**
  - authentication (user tokens, service keys, assistant grants) and a declared scope on every
    route; `tests/test_isolation_sweep.py` fails if a route has none;
  - rate limits per principal, counted in Postgres so they hold across API instances
    (`src/sentrel/ratelimit.py`): MCP requests, assistant questions, and upload URLs per device;
  - a request id on every response (`x-request-id`) and one access-log line per request;
  - one JSON error envelope for every failure.
- **uvicorn** trusts `X-Forwarded-*` only from the hop named in `SENTREL_FORWARDED_ALLOW_IPS`
  (in the public deploy, cloudflared's fixed address).

## Alternatives

| Option | Verdict |
| --- | --- |
| A managed cloud API gateway | Rejected: cost, and a second authentication layer whose configuration the test suite cannot see. |
| A self-hosted gateway container | Rejected: another service to configure, secure and keep in step with the routes. |
| A reverse proxy for limits and buffering | Rejected: Cloudflare is already the proxy, and buffering would break the answer stream. |

## Consequences

Positive:

- Every rule lives in code and is tested against real Postgres.
- Nothing between the edge and the app to misconfigure.

Negative:

- No per-address limits: sign-in is not throttled per client address. The runbook suggests a
  Cloudflare rate-limiting rule for `/api/v1/auth/login`.
- No quotas, plans or key management for third-party developers.
- Each rate-limited call costs a Postgres round trip.

## Revisit if

- Third-party developers need keys, quotas or plans.
- There is more than one backend service to route to.
- Sign-in or anonymous traffic is abused.
