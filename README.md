# sentrel

A multi-tenant API for monitoring cold-chain facilities: each tenant owns sites, and each site
holds zones such as freezers and chiller rooms. Tenant isolation is enforced by Postgres
row-level security, not just by application filters.

## Prerequisites

Docker, [uv](https://docs.astral.sh/uv/) and Python 3.12. The phase 2 walkthrough also uses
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

## Phase 2: device catalogue and direct ingest

The seed also creates, per tenant, two device types ("Room sensor" and "Refrigeration
controller"), one physical gateway per site (`gw-<site-slug>`), and per zone a room sensor
(`<site-slug>-<n>-rs`, through the site gateway) and a self-reporting controller
(`<site-slug>-<n>-rc`), where `n` is the zone's position in the site, from 1.

Same conventions as phase 1. Gateways, devices and device types use `hierarchy:read` /
`hierarchy:write`; telemetry uses `telemetry:read` (every role and service key) and
`telemetry:write` (service keys only; no user role has it).

| Method | Path | Scope |
| --- | --- | --- |
| POST, GET | `/device-types` | `hierarchy:write`, `hierarchy:read` |
| GET, PATCH, DELETE | `/device-types/{id}` | `hierarchy:read`, `hierarchy:write` |
| POST, GET | `/sites/{site_id}/gateways` | `hierarchy:write`, `hierarchy:read` |
| GET, PATCH, DELETE | `/gateways/{id}` | `hierarchy:read`, `hierarchy:write` |
| POST, GET | `/devices` (filters: `zoneId`, `gatewayId`, `deviceTypeId`) | `hierarchy:write`, `hierarchy:read` |
| GET, PATCH, DELETE | `/devices/{id}` | `hierarchy:read`, `hierarchy:write` |
| POST | `/devices/{id}/telemetry` (ingest) | `telemetry:write` |
| GET | `/devices/{id}/telemetry/latest` | `telemetry:read` |
| GET | `/devices/{id}/telemetry?key=&from=&to=&limit=&cursor=` (history; `key` and `from` required) | `telemetry:read` |
| GET | `/telemetry/latest?deviceId=&deviceId=` (bulk latest, up to 100 ids) | `telemetry:read` |

A gateway is `physical` (broker transport) or `vendor_cloud` (vendor API transport). A
`self_reporting` gateway is never created directly: creating a device without a `gatewayId`
creates one for it, and deleting the device deletes it. A device type with live devices cannot
be deleted (`409 type_in_use`); neither can a physical or vendor gateway with live devices
(`409 gateway_in_use`). Changing a device type's channels updates every live device of that type;
a channel whose data type changes, or that is removed, loses its latest value (history keeps it).

A self-reporting gateway is named after its device and follows it: renaming the device renames
the gateway, and `PATCH /gateways/{id}` with a name on a self-reporting gateway is
`400 self_reporting_gateway` (rename the device instead).

A gateway's `hardwareId` and a device's `externalId` are case-sensitive: `AA:BB` and `aa:bb` are
different ids.

History needs `key` (a channel key) and `from`; `to` defaults to now. The range from `from` to
`to` may not exceed 31 days (`400 range_too_large`), and `limit` is 1 to 1000 (default 500).
Pages are ordered by `ts`; pass `nextCursor` back as `cursor` for the next page.

### Send a reading

Sign in as the seeded admin, create a service key that may write telemetry, then post a sample.
The key is shown once, in the create response.

```bash
BASE=localhost:8000/api/v1
TOKEN=$(curl -s $BASE/auth/login -H 'content-type: application/json' \
  -d '{"email":"admin@northwind-cold.example","password":"<your password>"}' | jq -r .accessToken)

KEY=$(curl -s $BASE/service-principals -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"name":"rest-ingest","scopes":["telemetry:write","telemetry:read"]}' | jq -r .key)

# Find a device (the seeded room sensor of the first zone at Quayside Hub)
DEVICE=$(curl -s "$BASE/devices" -H "authorization: Bearer $TOKEN" \
  | jq -r '.items[] | select(.externalId=="quayside-hub-1-rs") | .id')

TS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
curl -s $BASE/devices/$DEVICE/telemetry -H "authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d "{\"samples\":[{\"ts\":\"$TS\",\"readings\":{\"air.temperature\":-18.4,\"door.open\":false}}]}"
# {"accepted":2,"duplicates":0,"dropped":[]}

curl -s $BASE/devices/$DEVICE/telemetry/latest -H "authorization: Bearer $KEY"
```

Sending the same sample again (same `ts`) stores nothing and reports `"duplicates": 2`.

Limits: 1 to 100 samples per request, 1 to 100 readings per sample, at most 1000 readings per
request (otherwise `422 validation_error`). A `ts` must carry a time zone (else `422`). A reading
key longer than 65 characters is `422` (no channel key is that long).

The first reading in a month without a storage partition creates one. If telemetry storage stays
locked for more than 5 seconds meanwhile, ingest answers `503 telemetry_busy`: nothing from the
request was stored, and it is safe to retry.

### Channels and values

A channel key is one or two lowercase segments joined by a dot, matching
`^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31})?$` (for example `air.temperature`, `door.open`,
`setpoint`). Its data type is `number`, `integer`, `boolean` or `string`. A value is coerced by
the channel's declared type, never by the type of the JSON value sent:

| Data type | Accepted | Rejected |
| --- | --- | --- |
| `number` | JSON numbers; numeric strings such as `"12.5"` | booleans, `NaN`, infinities, values beyond the double range, `null`, objects, lists |
| `integer` | integers; whole floats such as `3.0`; integer strings such as `"7"`; at most 2^53 in size | booleans, fractions, larger values, `null`, objects, lists |
| `boolean` | `true`, `false`, `0`, `1`, and the strings `"true"`, `"false"`, `"1"`, `"0"` (any case) | other numbers and strings, `null`, objects, lists |
| `string` | strings up to 1000 characters | non-strings, longer strings, NUL characters, unencodable text |

### Dropped readings

Ingest never fails a request for a bad reading. It stores what it can and lists the rest under
`dropped`, each with the sample's `ts`, the channel `key` (null when the whole sample went), and
one of four reasons:

| Reason | Meaning |
| --- | --- |
| `unknown_channel` | the device does not declare this key |
| `invalid_value` | the value does not coerce to the channel's data type |
| `future_timestamp` | the sample is more than 1 hour ahead of server time (whole sample) |
| `stale_timestamp` | the sample is more than 90 days old (whole sample) |

Within a request the first value for a `(key, ts)` pair wins, and repeats count as duplicates. An
older sample after a newer one is kept in history but never replaces the latest value.
