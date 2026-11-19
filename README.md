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

## Broker lane: MQTT gateways

Gateways on the `broker` transport (`physical` and `self_reporting`) publish uplinks to an EMQX
broker. The forwarder, the broker's only subscriber, wraps each message in a Pub/Sub-push-shaped
envelope and posts it to the API, which decodes it, stores the readings and logs a reception.

```
gateway --MQTT--> EMQX --shared subscription--> forwarder --HTTP--> API /internal/broker/push
                   \--HTTP auth--> API /internal/broker/authenticate
```

### Run it

Each process below runs in its own terminal, from the repository root. The broker calls the
API to authenticate every client, so start the API before connecting anything.

```bash
docker compose up -d db broker
uv run sentrel db upgrade
uv run uvicorn sentrel.main:create_asgi_app --factory --port 8000 --no-access-log   # the API
uv run sentrel forwarder
uv run sentrel scheduler            # partition maintenance every 6 hours, alarm sweep every minute
SENTREL_SEED_PASSWORD=<choose one> uv run sentrel seed --simulator-config var/simulator.json
uv run sentrel simulate --config var/simulator.json            # a tick every 5 s; Ctrl-C stops
uv run sentrel simulate --config var/simulator.json --once     # or a single tick
```

`seed --simulator-config` issues new broker credentials to every broker gateway of the demo
tenants (the previous ones stop working) and writes them, with each gateway's devices, to the
file. That file holds passwords: `var/` is git-ignored, keep it that way. Then read a device's
latest values as in [Send a reading](#send-a-reading) (`GET /devices/{id}/telemetry/latest`).

The simulator connects one client per gateway and publishes one uplink per device per tick.
Room sensors send `coldroom_v1` frames; controllers send JSON. Values wander slowly (a number
within 0.3 of its base, a boolean flips with probability 0.02, an integer moves by 1), and
physical gateways add `rssi` and `snr` user properties.

The API runs on the host, so the broker reaches it as `host.docker.internal`. Compose takes
`SENTREL_BROKER_AUTH_URL` (default `http://host.docker.internal:8000/internal/broker/authenticate`)
and `SENTREL_BROKER_AUTH_SECRET` (default: the development value, as in `.env.example`) and hands
them to EMQX. With Docker Desktop that reaches an API bound to `127.0.0.1`; on Linux, run uvicorn
with `--host 0.0.0.0` so the bridge can reach it. When the API was down, EMQX notices it is back
within about 15 s; until then it refuses every client. If host port 1883 is taken, start the broker with `SENTREL_BROKER_PORT=11883` and
set `SENTREL_BROKER_URL=mqtt://localhost:11883` for the forwarder and `seed`. EMQX's own
configuration is in `docker/emqx/` (`emqx.conf`, `acl.conf`).

### Topics and credentials

A gateway publishes each device's uplinks to

```
sentrel/gw/{gatewayId}/up/{externalId}
```

Identity comes from the topic, never from the payload. The broker lets a gateway publish only
under its own id; the API accepts a message only for a device whose gateway is that gateway.
Nothing else may be published or subscribed to.

Credentials belong to the gateway: the MQTT username is the gateway id, the client id must be
the same, and the password comes from

| Method | Path | Scope |
| --- | --- | --- |
| POST | `/gateways/{id}/broker-credentials` | `hierarchy:write` |
| GET | `/gateways/{id}/receptions?from=&to=&deviceId=&outcome=&limit=&cursor=` | `telemetry:read` |

The credentials response (`{username, password, topic, issuedAt}`) shows the password once;
only its hash is stored. Calling it again replaces the password. A self-reporting device uses
its own gateway's credentials. Clients without valid credentials are refused at connect.

### Payload formats

The device type's `decoder` says how a payload reads. At most 65 536 bytes; a larger message is
dropped (`payload_too_large`), and the broker refuses packets over 70 KB outright.

`passthrough`: UTF-8 JSON, either one sample, stamped with the time the forwarder received it,

```json
{"readings": {"control.setpoint": -20.0, "compressor.running": true}}
```

or the REST ingest body (`{"samples": [{"ts": ..., "readings": {...}}]}`).

`coldroom_v1`: six bytes, big-endian, stamped with the receive time.

| Byte | Field | Encoding |
| --- | --- | --- |
| 0 | version | `0x01` |
| 1 | flags | bit 0: `door.open`; other bits ignored |
| 2-3 | `air.temperature` | int16, hundredths of a degree C; `0x8000` = sensor fault (no reading) |
| 4-5 | `air.humidity` | uint16, tenths of a percent |

For example `01 01 F8 C6 02 6F` is door open, -18.50 °C, 62.3 %.

### Ack contract and reception log

The push route answers `200` for every outcome the message itself decides (`stored`,
`dropped`, `duplicate`), `401` only for a bad caller secret, and `5xx` only for a transient
failure (database error, `503 telemetry_busy`). The forwarder retries any response that is not a
`2xx` or `4xx` (so `5xx` and `3xx`) and any transport or other client exception, after 0.5, 1, 2
and 4 s (five attempts in all). A `4xx` means misconfiguration and goes straight to the
dead-letter file, as does a message whose attempts run out (`SENTREL_DEAD_LETTER_PATH`, default
`var/dead-letter.jsonl`).

Each message for a known gateway is logged as a reception: `stored` with its counts, or
`dropped` with a reason (`unknown_device`, `payload_too_large`, `decode_error`). Messages with an
unusable envelope or an unknown gateway are dropped without a reception (there is no gateway to
file them under). A message already logged (same gateway, message id and `receivedAt`) is a `duplicate` and
changes nothing. Receptions are kept at least 90 days: the scheduler drops a whole month once its last
day is more than 90 days old. Reads cover at most 31 days per request (default: the last 24 h).

### Known limits

- Rotating a gateway's credentials does not disconnect a session that is already connected;
  the new password applies from its next connect.
- Messages for devices that are not registered under the publishing gateway are dropped by
  design (`unknown_device`); nothing is created on the fly.
- Delivery from the broker into the forwarder is at most once (messages are acknowledged on
  receipt, so a forwarder crash loses what it held); from the forwarder to the API it is at
  least once, ending in the dead-letter file. There is no replay tool for that file yet.
- A message whose topic ends in something that is not a valid external id passes the broker's
  ACL (`+` matches any level) but the forwarder skips it with a log warning, so it leaves no
  reception row. The same holds for any topic that is not an uplink topic.
- The forwarder delivers one message at a time. A slow or failing API holds the queue for up
  to five attempts, with backoff, per message. The incoming queue is unbounded and is lost if
  the forwarder stops.
