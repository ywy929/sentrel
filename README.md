# sentrel

A multi-tenant API for monitoring cold-chain facilities: each tenant owns sites, and each site
holds zones such as freezers and chiller rooms. Tenant isolation is enforced by Postgres
row-level security, not just by application filters.

## Quick start

One command, with nothing but Docker installed:

```bash
docker compose --profile demo up --build
```

It builds the image, migrates and seeds the database, and starts the API, broker, forwarder,
scheduler, simulator and the two fake vendor clouds. Then open <http://localhost:8000/app> and
sign in as `viewer@northwind-cold.example` with `demo-password`; readings arrive within a minute.
The password is a demo default: set `SENTREL_SEED_PASSWORD` to choose another. `docker compose
--profile demo down` stops it (add `-v` to drop the data). The sections below run the processes
on the host instead, for development.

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
`telemetry:write` (service keys only; no user role has it). Service keys alone also hold
`events:write` (push events) and `blobs:write` (mint upload URLs); events are read with
`telemetry:read`.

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
| POST | `/devices/{id}/uploads` (mint a signed blob upload) | `blobs:write` |
| POST | `/devices/{id}/events` (push events) | `events:write` |
| GET | `/events` (filters, paginated) | `telemetry:read` |
| GET | `/events/{id}` | `telemetry:read` |
| GET | `/events/{id}/blob` (signed download URL) | `telemetry:read` |
| GET | `/devices/{id}/snapshot` (latest snapshot, signed download URL) | `telemetry:read` |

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
export SENTREL_BROKER_AUTH_URL=http://host.docker.internal:8000/internal/broker/authenticate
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

A `passthrough` (JSON) device in the config may carry `"snapshotEvery": N` (the seed writes each device's `deviceId`).
With `--api-url` (default `http://localhost:8000`) and `--service-key` (a key with `blobs:write`,
or `SENTREL_SIMULATOR_SERVICE_KEY`), it mints an upload every N ticks, uploads a tiny PNG and
announces it as a `snapshot` event; without a key, or on a `coldroom_v1` device (binary frames
cannot carry events), the snapshots are skipped.

The API runs on the host, so the broker must reach it as `host.docker.internal`: start the broker
with `SENTREL_BROKER_AUTH_URL=http://host.docker.internal:8000/internal/broker/authenticate`
exported (its default, `http://api:8000/...`, is the demo profile's API container; without the
override the broker refuses every client). Compose takes `SENTREL_BROKER_AUTH_URL`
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

## Vendor lane

Some devices report to a vendor's cloud, not to the broker. A `vendor_cloud` gateway (vendor API
transport) points at an integration; the scheduler's pull job asks the vendor for each live
device's readings and stores them through the same path as the REST ingest, so latest values,
history and threshold alarms behave as for any other device.

```
scheduler --every minute--> API /internal/vendors/pull --> adapter --HTTP--> vendor cloud
                                  \--> ingest + threshold evaluation, one short transaction per device
```

### The adapter contract

An adapter (`src/sentrel/vendors/`) subclasses `VendorAdapter`, sets `slug`, `display_name` and
`channel_keys` (the sentrel channels it can fill, e.g. `air.temperature`), declares
`capabilities()`, and implements `fetch(vendor_device_ids, since)`, which returns normalised
`Snapshot(vendor_device_id, ts, readings)` rows. It overrides `send_command` only when its
`commands` capability is true; the base raises `VendorPermanentError`. No vendor shape crosses that
boundary, and core code never branches on a vendor slug; it reads capabilities:

| Capability | Meaning |
|---|---|
| `filters_by_time` | The vendor honours `since` itself; otherwise the framework drops older rows. |
| `pull_margin_seconds` | How far before the last pull the next window reaches back. |
| `page_size` | The vendor's page size, when it paginates. |
| `commands` | The adapter implements `send_command`; otherwise a command to its devices is refused. |

A row with no or unparseable timestamp is dropped, never stamped with the current time. A
vendor id sentrel has no device for is ignored. `GET /api/v1/vendors` lists the registered
adapters and their capabilities.

HTTP failures are classed for you (`VendorHttp`): 401 and 403 are `VendorAuthError`; 429 and 5xx,
timeouts and network errors are `VendorTransientError` (each request is retried at most twice,
waiting `Retry-After`, in seconds or as an HTTP date, capped at 10 s, else 1 s then 2 s); other
4xx and 3xx, a URL or scheme that cannot be sent, and a body that cannot be decoded, is not JSON
or is empty are `VendorPermanentError`, whose `status` holds the HTTP status when there was one.
The request timeout is 30 s.

### Add a vendor

1. Write `src/sentrel/vendors/<slug>.py`: the adapter class, decorated with `@register`.
2. Import it in `main.py` next to the others, so it registers when the app starts.
3. Test it against a fake of the vendor's API (see `tests/test_fakevendors.py` and
   `tests/test_vendor_e2e.py` for how the two below are driven).

Nothing else changes: integrations, pulling, markers, alarms and the API are vendor-blind.

### The two fake clouds

Two invented vendors exercise the lane; neither resembles a real service.

| | Shape | Auth | Margin |
|---|---|---|---|
| `polarbase` | one paginated, newest-first list of every unit, no time filter, publishes with a lag, repeats the last item of each page at the start of the next | `Authorization: Bearer <secret>` | 1800 s |
| `chillnet` | one sample endpoint per device, time filter, rate limited (429 with `Retry-After`) | `X-Api-Key: <secret>` | 300 s |

Their config (JSON: `secret`, `devices`, and optionally `seed`, `lag_seconds`,
`rate_limit_per_s`, `malformed_every`; each device has a `vendor_id`, a `kind` of `room` or
`fridge`, and for a room `room_temp_c`, default 3) comes from
`sentrel seed --fakevendor-config DIR`, which writes `polarbase.json` and `chillnet.json` into
`DIR` (owner-readable only) and prints the `export` lines the API needs, ready to paste. They
read each secret from its file with `jq`; `--show-secrets` prints the values instead. A second
run keeps the secrets already in the files, so it does not invalidate what you exported. A
`SENTREL_VENDOR_SECRET_<ref>` already set in the seed's environment wins over the file.

```bash
SENTREL_SEED_PASSWORD=<choose one> uv run sentrel seed --fakevendor-config var/fakevendors
uv run sentrel fakevendor polarbase --config var/fakevendors/polarbase.json --port 9101 &
uv run sentrel fakevendor chillnet --config var/fakevendors/chillnet.json --port 9102 &
# Paste the two export lines `seed` printed (these), then (re)start the API from that shell:
export SENTREL_VENDOR_SECRET_POLARBASE_DEMO=$(jq -r .secret var/fakevendors/polarbase.json)
export SENTREL_VENDOR_SECRET_CHILLNET_DEMO=$(jq -r .secret var/fakevendors/chillnet.json)
uv run uvicorn sentrel.main:create_asgi_app --factory --port 8000 --no-access-log
uv run sentrel scheduler        # pulls due integrations every minute (--pull-interval)
```

The seed also gives each demo tenant an integration per fake (`credentialRef`
`POLARBASE_DEMO` / `CHILLNET_DEMO`, `baseUrl` `http://localhost:9101` / `:9102`, a 60 s pull
interval; `--fakevendor-base-url-template` with `{slug}` and `{port}` picks another `baseUrl`, and
moves an integration still on the localhost default to it, never one you edited), a `vendor_cloud` gateway for each in its first site, and three devices behind each (room
sensors and refrigeration controllers, external ids `pb-room-1`, `cn-fridge-1`, and so on). After
a minute or two, `GET /devices/{id}/telemetry/latest` on one of them shows values. The fake rooms
are chilled (about 3 C), so the seeded `temp_high` rule (`air.temperature > 8`) stays quiet; set a
device's `room_temp_c` in the config above 8 and restart the fake to see it raise (the next
`seed --fakevendor-config` rewrites the file, keeping only the secret).

`--host` defaults to `127.0.0.1`. The demo profile (see [Quick start](#quick-start)) runs the two
fakes as containers too: its seed uses `--fakevendor-base-url-template
http://fakevendor-{slug}:{port}`, and the seed and the API share development vendor secrets from
compose (override `SENTREL_VENDOR_SECRET_POLARBASE_DEMO` / `_CHILLNET_DEMO`), so the vendor devices
report there as well.

### Integrations and credential references

`/api/v1/integrations` (create, list, get, patch, delete; the `integrations:manage` scope, admin
only) holds one tenant's connection to one vendor: `vendor`, `name`, `baseUrl`,
`pullIntervalSeconds` (60 to 3600, default 300), `enabled`, and `credentialRef`. The secret is
never stored or returned. The server reads it from the environment variable
`SENTREL_VENDOR_SECRET_<credentialRef>` (a ref matches `^[A-Z][A-Z0-9_]{2,63}$`), and the API
returns `credentialRef` and `credentialPresent`. A `vendor_cloud` gateway is created with an
`integrationId`; its devices' external ids are the vendor's ids for them.

Three consecutive auth failures set the integration's `status` to `auth_failed`, and pulls skip
it. Any `PATCH` of the integration returns it to `ok` and resets the count. A missing secret is
a failed pull of class `config`, so a misconfigured credential shows up as a failing feed
(a disabled or `auth_failed` integration is skipped, not failed).

### The pull

`POST /internal/vendors/pull` (the scheduler's third job, authenticated like the other internal
routes) pulls every due integration under a 120 s budget. A pull of one gateway is: claim (short
transaction) -> fetch (no transaction open, so a slow vendor never holds a database
connection) -> write (one short transaction per device) -> record (short transaction).

**The window.** `since` is `last_pulled_at` minus the adapter's `pull_margin_seconds`; on the first
pull it is one hour ago. `last_pulled_at` is set to the pull's start, and only after every device
was written. The margin exists because vendors publish late: a reading stamped 11:52 may reach the
vendor's API at 11:56, after the pull that ran at 11:55. A window that began exactly at the last
pull would never see it; a window reaching back further than the vendor's lag does. The readings
the margin re-fetches are duplicates the ingest discards. `tests/test_vendor_pull.py` shows a
margin shorter than the lag losing readings.

**The markers.** On the gateway (`pull` in its JSON): `lastPulledAt`, `lastAttemptAt`,
`consecutiveFailures` and `lastError` (`class`, `message`, `at`). The message is fixed text per
class (`auth`, `transient`, `permanent`, `config`, `database`, `unexpected`); it never holds a
URL, host, credential or exception text. A success clears the count and the error. A pull takes
a lease on the gateway (a 5-minute lease column), so a second pull of it while the lease is held
is skipped. A pull releases only its own lease, also when it is cancelled. A pull that overruns
the lease can overlap the next one; the ingest is idempotent, so nothing is stored twice. Within
a run, each gateway is pulled at the run's start plus the time taken so far, least recently
attempted first, so gateways a budget-cut run left out go first next time.

### Feed failure and suppression

A feed is down when its integration is deleted (reason `integration_deleted`), disabled
(`integration_disabled`) or `auth_failed`, after 3 consecutive
failed pulls, or when no pull was attempted for 3 pull intervals (counted from the gateway's
creation if it was never pulled). The alarm sweep then raises one `feed_failure` alarm (major) on
the gateway; one with no live, in-service device has it cleared as `rule_removed`. Vendor
gateways get no `gateway_silence`; and while the feed is down its devices'
silence alarms are suppressed: not raised, not cleared, not touched, because every device
behind it would be silent for the same reason. Recovery clears the alarm as `recovered`, and the
devices are judged again. See [Alarms](#alarms).

A vendor device's latest reading is up to one pull interval old by design, so its silence
threshold is the larger of its type's and 4 pull intervals (one more than the 3 failed pulls that
take the feed down): with the default 300 s interval, 1200 s. A failing feed is therefore declared
down, and its devices suppressed, before any of them can go silent; a single device that stops
reporting behind a healthy feed still raises `silence`, after that threshold.

### Known limits

- No topology reconcile: the vendor's list of devices is not compared with sentrel's. Devices
  are created by hand (or seed); a vendor id with no device is ignored.
- A pull whose process dies leaves its lease in place, which blocks that gateway for up to 5
  minutes.
- The vendor's id for a device is the device's `external_id`; there is no separate column, so
  one external id cannot map to two vendor ids.
- When a chillnet device answers 404 it is skipped; when every device does, the pull fails as
  `permanent` (most likely a wrong base URL).
- Secrets come from environment variables only; there is no secret store or rotation flow.
- The telemetry pull only reads telemetry. Vendor events (chillnet door events) are pulled by a
  separate job, `POST /internal/vendors/events` (the scheduler's fifth job, every 300 s,
  `--events-interval`): it re-reads the last six hours with no lease and none of the pull markers,
  and the content-derived event id makes the overlap, and concurrent runs, harmless.
- Under sustained overload past the 120 s budget, gateways take turns: each run starts with
  those attempted least recently, so each is pulled less often than its interval, not never.
- Transient retries are per request (at most 2 each), not per pull, so a pull of many devices
  against a struggling vendor can take long.
- `baseUrl` is admin-controlled and there is no egress policy: the server calls whatever host an
  admin configures.

## Alarms

An alarm targets one device or one gateway. Four kinds exist: a threshold alarm (a device
channel crossed a rule), a device silence alarm, a gateway silence alarm, and a vendor feed
failure alarm (`feed_failure`, on a `vendor_cloud` gateway). There is at most
one open alarm per target and rule; a repeat only refreshes the open one. Alarms live under
`/api/v1/alarms`, and the dashboard-style counts under `/api/v1/alarms/summary`.

### Rules

A device type declares its rules in `alarmRules` (at most 50 per type), set with `POST` or
`PATCH` on `/device-types`:

```json
{"alarmRules": [
  {"key": "temp_high", "condition": "air.temperature > 8", "severity": "major"},
  {"key": "temp_low",  "condition": "air.temperature < 0", "severity": "minor"},
  {"key": "door_open", "condition": "door.open == true",   "severity": "warning"}
]}
```

A condition is `<channel key> <op> <value>`, and the channel must be declared on the same
type. A `number` or `integer` channel takes `<`, `<=`, `>` or `>=` with a decimal number; `==`
is allowed only on `integer` channels, with an integer. A `boolean` channel takes `== true` or
`== false` and nothing else. A `string` channel takes no rules. The severity is `critical`,
`major`, `minor` or `warning` (the default). A rule key matches `^[a-z][a-z0-9_]{0,31}$` and is
unique within the type. A rule that breaks any of this is a `422` naming the rule.

Rules are checked against the committed latest values right after every ingest (on both
lanes, REST and broker, in the same transaction as the write), not against the incoming message. A
rule whose channel has no value yet neither raises nor clears. The alarm's rule key is
`threshold:<key>`. When the condition stops holding, the alarm is cleared with reason
`recovered`. Changing a type's rules or channels re-evaluates every live, in-service device of
that type inside the `PATCH`, so a new threshold applies at once (an open alarm shows the new
condition) and a removed rule clears its alarms at once (reason `rule_removed`). A rule whose
condition changed and whose channel has no value yet clears its open alarm the same way, since
that alarm stands for a condition no longer declared.

### Silence

A type can declare `reportingIntervalSeconds` (10 to 86 400) and `staleAfterSeconds` (at least
10, and at least the interval when both are set; the column caps it at 2 147 483 647). A device is silent when its newest reading is older than the
threshold: `staleAfterSeconds` if set, else three times `reportingIntervalSeconds`, else none
(the device is never alarmed). A device that has never reported raises nothing. The alarm's
rule key is `silence`, and a fresh reading clears it as `recovered`.

A physical gateway is silent when nothing was received from it for longer than the smallest
threshold among its live, in-service devices that have one (no such device: not evaluated; no
reception inside the 90-day retention window: not evaluated). Its rule key is
`gateway_silence`. While a gateway is silent its devices' silence alarms are suppressed: not
raised, not cleared, not touched, because every device behind it would be silent for the same
reason. If a device's type loses its silence settings, or a gateway is left with no live,
in-service device that has a threshold, the open silence alarm is cleared with reason
`rule_removed` rather than left stranded. (A gateway that has a threshold but no reception in
the retention window is left as it is.) Self-reporting gateways are
never evaluated for silence; their device is.

Vendor gateways get no `gateway_silence`; the sweep judges their feed instead and raises
`feed_failure` while it is down, suppressing their devices' silence alarms. The rules are in
[Vendor lane](#vendor-lane). The sweep's counts include `feedsDown`.

A device with `inService: false` is skipped everywhere: setting it clears the device's open
alarms (reason `not_in_service`) and none is raised while it is out of service. Deleting a
device or gateway clears its alarms with reason `target_deleted`; they stay readable as history.

### Lifecycle

Statuses are `active`, `acknowledged`, `shelved` and `cleared`; open means not cleared.

| Action | Route | From | To |
|---|---|---|---|
| acknowledge | `POST /alarms/{id}/acknowledge` | `active` | `acknowledged` |
| shelve | `POST /alarms/{id}/shelve` with `until` | `active`, `acknowledged` | `shelved` |
| shelve again | `POST /alarms/{id}/shelve` with `until` | `shelved` | `shelved`, with the new `until` |
| unshelve | `POST /alarms/{id}/unshelve` | `shelved` | `active`, or `acknowledged` if it had been |
| clear | `POST /alarms/{id}/clear` | any open | `cleared` (reason `manual`) |

`until` must be in the future and at most 7 days ahead. A shelved alarm is still evaluated
and keeps its latest value; when `until` passes, the sweep returns it to its prior status. A
recovery or a removed rule clears a shelved alarm too. Shelving an alarm that is already
shelved moves its `until` and records the new shelver. Every action takes an optional `notes`
(each note is stamped with the time and the user's id). Acknowledge, shelve and clear record
the acting user (`acknowledgedBy`, `shelvedBy`, `clearedBy`); unshelve records no one and sets
`shelvedBy` back to null. Acknowledging an alarm that is already acknowledged, or clearing one
that is already cleared, changes nothing, and any `notes` sent with it are ignored. `GET /alarms` lists `active` and `acknowledged` alarms by default (repeat
`status=` to select, e.g. `shelved` or `cleared` for history) with `severity`, `kind`, `deviceId`, `gatewayId`, `zoneId`,
`siteId`, `from`, `to`, `limit` and `cursor` filters.

### Scopes

`alarms:read` is held by viewers, operators, admins and service keys. `alarms:write`
(acknowledge, shelve, unshelve, clear) is held by operators and admins, never by a service key:
these are decisions a person makes.

### The sweep

Silence and shelf expiry are time-driven, so `sentrel scheduler` calls `POST
/internal/alarms/sweep` every 60 seconds, besides the partition maintenance every 6 hours.
Change them with `--sweep-interval` and `--maintenance-interval` (seconds). The sweep runs one
transaction per target and carries on past a failure. Each tick the scheduler authenticates
with `SENTREL_SCHEDULER_SECRET`.

### Seeded rules and the simulator

`sentrel seed` gives "Room sensor" the three rules above plus `reportingIntervalSeconds: 60`,
and "Refrigeration controller" `evaporator_warm: evaporator.temperature > -5` (major) plus the
same interval. It adds the rules only to a seeded type that has none, and the interval only when the
type has neither `reportingIntervalSeconds` nor `staleAfterSeconds`, so it never overwrites
rules or silence settings you set. To raise an alarm on demand:

```bash
uv run sentrel simulate --config var/simulator.json --once --excursion quayside-hub-1-rs
```

`--excursion <externalId>` holds that device's `air.temperature` at 12.0 for the run, so
`temp_high` raises. Stop the simulator and, about three to four minutes after the last reading
(the three-minute threshold plus up to one 60-second sweep), the sweep raises `silence`.

### Known limits

- No duration conditions ("open for 5 minutes") and no rate-of-change rules.
- A change to a device type re-evaluates every device of the type inside the `PATCH`; for a
  type with many devices that request is slower.
- A manual clear does not stop the rule: if the condition still holds, the next reading raises
  the alarm again.
- No notifications or webhooks; read the alarms through the API.
- Rules belong to the type; there are no per-zone or per-device overrides.

## Control

Sentrel can send a command to a device, by hand or on a daily schedule, over either transport
(an MQTT downlink for broker gateways, the vendor cloud's API for vendor gateways). The
acceptance it is built to: a command reaches a simulated device on both transports, and is
refused when the site is write-locked.

### The write lock

Every site is write-locked by default (`sites.write_locked`, and the migration locked every
existing site). While it is locked, no command is sent to any device of the site, by hand or by
schedule. Arming is a separate, deliberate step that needs the scope `control:arm` (admin only,
never a service-key scope):

```bash
curl -s -X PUT localhost:8000/api/v1/sites/<siteId>/write-lock \
  -H 'authorization: Bearer <accessToken>' -H 'content-type: application/json' -d '{"locked":false}'
curl -s localhost:8000/api/v1/sites/<siteId>/write-lock-events -H 'authorization: Bearer <accessToken>'
```

Every `PUT` writes an audit row (before, after, the user or service key that did it, when), even
when nothing changed, plus one structured log line. `GET .../write-lock-events` lists them,
newest first. Unlocking sends nothing by itself.

### Device-type commands

A device type declares the commands its devices accept, in `commands`: a name and typed
parameters (`number`, `integer` or `boolean`, with optional `min` and `max`).

```json
{"name": "set_setpoint", "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}]}
```

Every declared parameter is required and an unknown parameter is refused, so there are no optional
parameters. The seed declares `set_setpoint` and `start_defrost` on "Refrigeration controller".

### A command's life

`POST /api/v1/devices/{id}/commands` with `{"name": ..., "params": {...}}` (scope
`commands:write`: operator, admin and service keys). The checks run in this order, before any row
is written, so a malformed request keeps its error even on a locked site:

1. the device is live (`404`);
2. the command and its parameters match the device type (`422`);
3. the transport can carry commands (`409 commands_unsupported`: a vendor adapter must declare
   it; the polarbase fake cloud is read-only);
4. the site is not write-locked (`409 site_write_locked`).

Then three steps: **create** (insert the row as `pending` and commit), **send** (with no database
transaction open), **record** (one short transaction, conditional on `pending`, so a command is
recorded at most once). The lock is read again just before the send, so a site locked in between
rejects the command as `write_locked` without publishing. The response is the final state:

- `dispatched`: the broker accepted the publish (QoS 1 PUBACK with a success code), or the vendor
  cloud accepted the call. It never means the device obeyed.
- `rejected`: carries `retryable` and `error: {class, message, status?, retryAfter?}`.

`GET /api/v1/commands` (filter `deviceId`, `siteId`, `status`) and `GET /api/v1/commands/{id}`
read them back (scope `hierarchy:read`). A command has exactly one issuer: a user, a service key,
or a schedule.

### The two transports

- **Broker:** the command is published once, QoS 1, to
  `sentrel/gw/{gatewayId}/down/{externalId}` as `{"commandId", "name", "params"}`, by the broker
  user `sentrel-commander` (password `SENTREL_COMMANDER_SECRET`, which must differ from the other
  secrets). The broker's ACL lets that user publish downlinks and nothing else (no uplink publish, no
  subscribe); a gateway may only subscribe to its own downlinks. A
  refusal by the broker (a failure PUBACK) is a failed send. The simulator listens on its
  gateway's downlink and holds a commanded setpoint.
- **Vendor:** a single call to the vendor cloud's command API, through the vendor client with
  retries off, since a retried command could run twice. The vendor's own reference is kept as
  `vendorRef`. The fake chillnet takes `set_setpoint` and `start_defrost`; its next pull shows the
  new setpoint.

### Errors and retry

| class | `retryable` | meaning |
| --- | --- | --- |
| `write_locked` | no | the site was locked (or removed) before the send |
| `transient` | yes | broker or vendor unavailable, timed out or rate limited (`retryAfter` when given) |
| `permanent` | no | the vendor refused the command (`status` is its HTTP status) |
| `auth` | no | the vendor rejected the integration's credential |
| `config` | no | the transport is not configured on the server (for example no vendor secret) |
| `abandoned` | yes | the outcome was never recorded (below) |
| `unexpected` | no | anything else |

Each class has one fixed message: never a URL, host, credential or exception text. Nothing
retries by itself; to retry, issue the command again.

### Profiles, zone schedules and the tick

A **profile** (`/api/v1/control-profiles`, scope `schedules:write`, admin only) belongs to the
tenant and one device type: a day's steps, `[{"at": "06:00", "command": "set_setpoint", "params":
{"value": -20}}, ...]`, each checked against the type's commands. A **zone schedule**
(`/api/v1/zone-schedules`) points a zone at a profile; a zone has at most one live schedule, and
it applies to the zone's live, in-service devices of the profile's type. The seed gives the first
tenant "Night setback" (06:00 `set_setpoint -20`, 22:00 `set_setpoint -18`) on its first site's
first zone, and arms that site (one lock event, from the seed admin user). Every other site stays
locked.

The **tick** (`POST /internal/control/tick`, the scheduler's fourth job, every 60 s, change with
`--tick-interval`) works per schedule:

- **Latest crossed boundary.** In the site's time zone, the most recent step time not after now,
  looking back across midnight: at 02:00 a profile of 06:00 and 22:00 is in its 22:00 state.
- **Edge-triggered.** The tick compares that instant with the one it stored. Only a new one fires,
  claimed with a conditional update, so each boundary fires once however many ticks run. Each
  fire sends one ordinary command per device, issued by the schedule, so the lock, the checks and
  the records are exactly those of a hand-issued command.
- **Downtime.** After the tick was down, only the latest boundary fires, not each missed one.
- **Edits.** Changing a step's time can make an earlier instant the latest and so fire at once;
  changing only its parameters fires nothing until the next boundary.
- **DST.** A step time in a spring-forward gap fires at the matching instant after the gap; a
  time repeated by a fall-back fires once, at the first occurrence.
- **New and re-enabled schedules.** A schedule created, re-pointed or re-enabled has a NULL or
  stale stored boundary, so its current step fires on the next tick.
- **While locked.** The tick still claims each new boundary but sends nothing (counted as
  `locked`). Unlocking therefore sends nothing: the device stays as it was until the next
  boundary.

### Abandoned commands

If the API dies between create and record, a command would stay `pending` for ever. Each tick
rejects every `pending` command older than 5 minutes as `abandoned`, retryable. It may or may not
have been sent: check the device before retrying.

### Try it

```bash
# command a seeded controller (the seed arms Quayside Hub already)
curl -s localhost:8000/api/v1/devices/<deviceId>/commands -H 'authorization: Bearer <accessToken>' \
  -H 'content-type: application/json' -d '{"name":"set_setpoint","params":{"value":-19}}'
```

For a broker device (for example `quayside-hub-1-rc`) the running simulator's next uplink reports
the setpoint; for a vendor device (`cn-fridge-1`, behind the fake chillnet) the next pull does.

### Known limits

- No device acknowledgement and no "unacknowledged" state: `dispatched` means accepted, not
  obeyed. A broker command to an offline gateway is `dispatched` and lost.
- No idempotency key and no automatic retry.
- No vendor-side schedule push: schedules live in sentrel and are applied by the tick.
- No sun-relative times and no rule chains by date or weekday.
- No read-back pull after a command: the new value shows at the next reading.
- No group commands: one command row per device.
- Commands are not available through MCP or the assistant, which stay read-only.
- One MQTT connection is opened per command (connect, publish, disconnect), which is fine at
  demo rates.
- On a DST spring-forward day, a step inside the gap and the step exactly one hour later
  can map to the same instant (Europe/London, 2026-03-29: 01:30 and 02:30 are both 01:30 UTC):
  only the later step fires that day.
- The tick has no time budget of its own. It sends serially, and the scheduler's 300 s request
  timeout is the only bound. Overlapping ticks are safe: boundary claims are exclusive.
- Profile and schedule writes are admin only.

## Blobs and events

A device (a door camera, say) keeps its images in a bucket, not in the database. The API only
signs short-lived URLs; the bytes go straight to the store. An image is announced afterwards as
an event, so the event row holds the key, never the bytes.

### The upload flow: mint, upload, announce

All three steps use a service key: `blobs:write` to mint, `events:write` to announce. People
cannot mint uploads or create events.

```bash
# 1. mint: the server picks the key and signs an upload for it
curl -s localhost:8000/api/v1/devices/<deviceId>/uploads -H "authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{"contentType":"image/png","size":2048}'
# {"key":"t/<tenant>/d/<device>/2026/11/22/<id>.png",
#  "upload":{"method":"PUT"|"POST","url":...,"headers":{...},"fields":{...}},
#  "expiresAt":...,"maxBytes":2048}

# 2. upload: send exactly the headers (method PUT) or form fields (method POST) the response lists
curl -s -X PUT "<upload.url>" -H 'Content-Type: image/png' --data-binary @snap.png

# 3. announce: a snapshot event naming the key
curl -s localhost:8000/api/v1/devices/<deviceId>/events -H "authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d '{"events":[{"type":"snapshot","ts":"2026-11-22T10:00:00Z","body":{"key":"<key>","contentType":"image/png","size":2048}}]}'
```

`size` is optional on a mint; when given it is the most the upload may be (otherwise
`SENTREL_BLOB_MAX_BYTES`, 10 MiB by default). Only `image/jpeg` (`.jpg`) and `image/png` are accepted.
Nothing is stored by the mint: no blob row is written.

### Keys

`t/{tenantId}/d/{deviceId}/{YYYY}/{MM}/{DD}/{id}.{ext}`, with the date in UTC and `id` a
time-sortable 26-character lowercase base32 string (a 48-bit millisecond time, then 80 random
bits). The server mints every key, never the device: a device cannot pick a name that points
into another tenant's or another device's prefix, and a snapshot event whose key is not under
its own `t/{tenant}/d/{device}/` prefix is refused. The tenant prefix also lets a bucket policy or
lifecycle rule act per tenant. Readers treat the rest of a key as opaque.

### What the signature binds

The content type, the maximum size and the expiry (5 minutes) are bound into the signed upload,
so the store itself refuses a different type, a larger body or a late request; the API is not in
that path. On S3 this is a presigned POST policy (`content-length-range`, an exact
`Content-Type`); on GCS a V4 signed PUT (type and `x-goog-content-length-range` signed); on the
local store a signed token the token route checks. The mint response lists the exact headers or
form fields to send, so a client handles two shapes (PUT with headers, POST with fields).

### The three stores

`SENTREL_BLOB_STORE` picks one:

| Store | Use it for | Needs |
| --- | --- | --- |
| `local` (default) | development and tests. The API serves `PUT`/`GET /blobs/{token}` itself, so bytes do pass through it | `SENTREL_BLOB_LOCAL_DIR` (default `var/blobs`), `SENTREL_BLOB_SIGNING_SECRET`, `SENTREL_API_URL` (the signed URLs point at it) |
| `s3` | AWS S3, or MinIO for a local S3 | `SENTREL_BLOB_BUCKET`, `SENTREL_S3_REGION`, optional `SENTREL_S3_ENDPOINT_URL`; credentials from the usual AWS environment |
| `gcs` | Google Cloud Storage | `SENTREL_BLOB_BUCKET`; service-account credentials, or keyless credentials that may call IAM `signBlob` |

The token routes exist only when the store is `local`. For a local S3, `docker compose --profile
s3 up -d minio` starts MinIO on port 9000 (console on 9001; user and password `minioadmin`);
create the bucket once and point the API at it:

```bash
AWS_ACCESS_KEY_ID=minioadmin AWS_SECRET_ACCESS_KEY=minioadmin uv run python -c \
  "import boto3; boto3.client('s3', endpoint_url='http://localhost:9000', region_name='us-east-1').create_bucket(Bucket='sentrel')"
export SENTREL_BLOB_STORE=s3 SENTREL_BLOB_BUCKET=sentrel SENTREL_S3_ENDPOINT_URL=http://localhost:9000
export AWS_ACCESS_KEY_ID=minioadmin AWS_SECRET_ACCESS_KEY=minioadmin   # then start the API from this shell
```

### The rate limit

A device may mint 10 upload URLs a minute. The count is in Postgres, so it holds across API
instances. Authentication runs first, so a caller without a valid key never touches the counter;
the 11th mint within the minute is a `429` with `Retry-After`, and another device is unaffected.

### Reading snapshots

`GET /devices/{id}/snapshot` is the device's latest `snapshot` event with a 60-second download
URL; `GET /events/{id}/blob` does the same for a named event (`404` for an event that is not a
snapshot). Both need `telemetry:read`. A stored key outside the caller's tenant prefix is never
signed: the read fails closed with a `404` and a warning in the log. A device with no snapshot
is a `404` (`no_snapshot`).

### Events

`POST /devices/{id}/events` (`events:write`) takes 1 to 100 events: a `type`
(`^[a-z][a-z0-9_.-]{0,63}$`), a timezone-aware `ts` (a naive one is refused) and a `body`, a
JSON object of at most 16 KiB. `GET /events` (`telemetry:read`) lists them newest first
(`ts` descending, then id) with `deviceId`, `siteId`, `type`, `from` and `to` filters.

- **Free-form and registered types.** An unregistered type is stored with any JSON object body.
  `snapshot` is registered: `{key, contentType?, size?}` with the key under the event's own
  tenant and device prefix; extra fields are allowed. On REST an invalid registered event
  rejects the whole batch with `422`, before anything is written. On the broker and vendor
  lanes it is dropped and counted instead.
- **Deduplication.** The id is derived from the content: a UUIDv5 over device, type, the
  timestamp as a UTC instant, and a hash of the canonical body. The same event delivered twice,
  over REST and again over the broker, or as the same instant in two time zones, is stored once.
  Two different events at the same instant are both stored.
- **Counters.** A push answers `{inserted, ignored, dropped}`, which add up to the batch size:
  `inserted` is new, `ignored` was already stored, `dropped` was refused. A producer may delete
  an event from its outbox once it is `inserted` or `ignored` (it is safely stored); a `dropped`
  one was refused, so retrying it unchanged right away is pointless. On REST an invalid event is
  a 422 instead; `dropped` means future skew (below).
- **Future skew.** An event stamped more than one hour after the server's clock is dropped. It is
  not permanently unacceptable: the same event is accepted once the server's clock catches up.
- **Lanes.** REST (above); the broker lane, where a JSON-decoder device's uplink may carry an
  optional `events` array beside its readings (the reception log counts `events_*` per
  message); and the vendor pull below. Binary decoders such as `coldroom_v1` cannot carry events.

### Vendor events

The scheduler's fifth job (`POST /internal/vendors/events`, every 300 s, `--events-interval`)
pulls door events from vendors that report them: chillnet's `door_open` and `door_closed`
become `door.opened` and `door.closed`, with source `vendor`. Each run re-reads the last six
hours, and the derived id keeps the overlap from storing anything twice. It touches none of the
telemetry pull's markers. A vendor error records nothing from that gateway; the other gateways in the run still ingest.

### Try it with the seed

`sentrel seed` adds a "Door camera" device type (JSON decoder), a camera `quayside-hub-cam` in
the first zone of Quayside Hub, and a service key `demo-camera` (`blobs:write`, `events:write`).
The key is printed once, when it is created, as an `export` line (the database keeps only its
hash); a later run says it already exists. With the simulator config the camera gets
`snapshotEvery: 3`:

```bash
SENTREL_SEED_PASSWORD=<choose one> uv run sentrel seed --simulator-config var/simulator.json
export SENTREL_SIMULATOR_SERVICE_KEY=sk_...       # the line seed printed
uv run sentrel simulate --config var/simulator.json     # a snapshot every 3rd tick (15 s)
curl -s localhost:8000/api/v1/devices/<cameraId>/snapshot -H 'authorization: Bearer <accessToken>'
curl -s 'localhost:8000/api/v1/events?type=door.opened' -H 'authorization: Bearer <accessToken>'
```

### Known limits

- **Nothing verifies an upload.** A snapshot event can name a key that was never uploaded; it
  fails only when read.
- **No app-side retention or deletion.** Blobs expire by bucket lifecycle rule, which is deploy
  configuration (phase 10); there is no deletion API.
- **No episodes.** Alarms stay as in the alarms section; vendor events are plain events, so a
  "door open" episode is two events, with no reconciliation and no link to alarms.
- **Events are never deleted** and the table is not partitioned.
- **The local store is for development only.** The API serves the bytes and the files sit on
  its disk.
- The vendor event pull re-reads six hours every five minutes, which costs vendor calls.

## MCP server

`sentrel` serves its read-only data to MCP clients (Claude Desktop, the MCP inspector, a later
assistant) as eight tools. A client asks in plain words ("which devices are silent at Quayside
Hub?"); the tools answer with a text block for the model and the same facts as structured content.

### The tools

| Tool | Scope | What it does |
| --- | --- | --- |
| `list_sites` | `hierarchy:read` | Sites with id, slug, name, time zone, write lock, and zone and device counts. |
| `site_overview` | `hierarchy:read` | One site's device counts (reporting, silent, unknown, out of service), open and shelved alarms when the key may read alarms, and the 20 worst devices. |
| `list_zones` | `hierarchy:read` | The zones of one site with their device counts. |
| `find_devices` | `hierarchy:read` | Devices narrowed by site, zone, liveness (`reporting`, `silent`, `unknown`; in-service devices only, needs a site or zone) or part of a name. |
| `get_device` | `hierarchy:read` | One device: type, channels, gateway kind and transport, liveness; latest readings with `telemetry:read`; open and shelved alarm counts with `alarms:read`. |
| `latest_readings` | `telemetry:read` | The most recent value of every channel of up to 50 devices, with ages; unknown ids come back as not found. |
| `reading_history` | `telemetry:read` | One device, 1 to 5 channel keys, a window of at most 31 days (`from`, optional `to`). |
| `list_alarms` | `alarms:read` | Alarms by state (`open`, `shelved`, `cleared`, `active` = open plus shelved, the default), site, device or severity; its counts cover the whole scope, whatever the state. |

A key sees only the tools whose scope it holds, plus `mcp:use` to connect at all; a tool called
without its scope answers with a sentence naming the missing scope.

### The funnel

Start with `list_sites` when you do not know the site, then `site_overview` for how it is doing,
`list_zones` or `find_devices` to narrow down, `get_device` for one device, and
`latest_readings`, `reading_history` or `list_alarms` for the detail. Each tool's description
names the next tool to reach for.

### Computed fields

The server does the arithmetic so a model does not have to: `serverNow` on every result (the
clock the ages are measured against), `openForSeconds` on an alarm (to now, or to when it
cleared), `secondsSinceLastReport` and `ageSeconds` on devices and readings, and `liveness`
(`reporting`, `silent` or `unknown`) with a reason when it is not `reporting`: for example
`never_reported`, `no_expected_interval`, `out_of_service`, `gateway_silent` (the device's
gateway is silent, so the device is not blamed) and `feed_down` (a vendor feed is failing).
`reading_history` puts a per-key summary (count, minimum, maximum) in the text and the raw samples in
the structured content; it does not bucket.

### Caps, cursors and "and N more"

Lists never grow unbounded. `list_sites`, `list_zones`, `find_devices` and `list_alarms` take a
`limit` (default 50, at most 200) and return `total`, `more` and a `nextCursor` to pass back; the
text block ends with `and N more` when a page was cut. `site_overview` shows at most 20 devices,
`latest_readings` takes at most 50 devices, and `reading_history` holds 500 samples per key; keys
cut at that cap are named so the caller can shorten the window. Text taken from the
database (names, values) is clipped and flattened to one line in the text block.

### Errors are sentences

A bad argument, an unknown id or a missing scope comes back as an error result holding one plain
sentence saying what to do next (not a stack trace, not an HTTP status), so a model can correct
itself and call again.

### Tenant binding

The caller is a service key (`sk_...`) holding `mcp:use`; it belongs to one tenant, and every call
runs inside that tenant's row-level security. No tool takes a tenant argument, and an id from
another tenant looks like an id that does not exist. Mint a key through the service-key API with
`mcp:use` plus the read scopes it should have; `sentrel seed` prints one (`demo-mcp`:
`mcp:use`, `hierarchy:read`, `telemetry:read`, `alarms:read`) for the first demo tenant, once, as

```text
export SENTREL_MCP_SERVICE_KEY=sk_...
```

The database keeps only its hash, so a later seed run says it exists and prints nothing.

### Two doors

**stdio** runs the server as a child process of the client. It reads the database directly, so it
needs `SENTREL_DATABASE_URL` (and the rest of the app's settings) in its environment. Prefer the
environment variable `SENTREL_MCP_SERVICE_KEY` to the `--service-key` flag: a flag is visible in
`ps`. The key is checked once at startup; a session keeps working after its key is revoked until
the process restarts. Logs go to stderr (stdout is the protocol).

```bash
export SENTREL_DATABASE_URL=postgresql+asyncpg://sentrel_app:sentrel_app@localhost:5432/sentrel
export SENTREL_MCP_SERVICE_KEY=sk_...
# the inspector passes only some of its environment on, so give the child its settings with -e
npx @modelcontextprotocol/inspector --cli \
  -e SENTREL_MCP_SERVICE_KEY="$SENTREL_MCP_SERVICE_KEY" -e SENTREL_DATABASE_URL="$SENTREL_DATABASE_URL" \
  uv run --project /path/to/sentrel sentrel mcp --method tools/list
# interactive UI: the same without --cli and --method
```

**HTTP** is part of the API at `/mcp` (stateless streamable HTTP). Send the key as
`Authorization: Bearer sk_...`:

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http \
  --header "Authorization: Bearer $SENTREL_MCP_SERVICE_KEY" \
  --method tools/call --tool-name site_overview --tool-arg siteId=<site id>
```

A missing, unknown, revoked or `mcp:use`-less key gets `401` with `WWW-Authenticate: Bearer`.

### Origin and rate limit

A request carrying an `Origin` header that is not in `SENTREL_MCP_ALLOWED_ORIGINS` (a JSON list,
empty by default) gets `403`; a request with no `Origin` (desktop clients, curl) is accepted.
Each principal may make 120 HTTP requests a minute; over that is `429` with `Retry-After`.
The limit counts every authenticated HTTP request, `tools/list` included, not only tool calls;
requests refused for their `Origin` or their key are not counted. stdio is not rate limited.

### What is logged

One line per tool call on the `sentrel.mcp` logger: `mcp tool call principal=<id> tenant=<id>
tool=<name> outcome=<ok|tool_error|denied|error> ms=<n>`. Arguments and results are never logged,
and a database error's text is stripped of its bound parameters.

### Read-only

There are no write tools, on purpose. A model acting on a freezer is a different risk from a
model reading about it: commands need the write lock, an authenticated person and an audit
trail, which a key held by a chat client does not give. Control stays in the API.

### Known limits

- **No OAuth discovery.** The key is a bearer secret, not a token issued to a user; a client that
  insists on an OAuth flow cannot use the HTTP door (see below).
- **No snapshot tool.** Camera images are not offered over MCP.
- **stdio needs database access** from wherever the client runs, and checks its key only at start.
- Results are capped as described above; there is no way to ask for everything.

### Client compatibility

Checked on 2026-11-22 against a local API and the compose database with the seeded `demo-mcp` key.

| Client | Door | Result |
| --- | --- | --- |
| MCP inspector (`npx @modelcontextprotocol/inspector --cli`) | stdio | Works. `tools/list` returned all eight tools; `list_sites` and `site_overview` returned text and structured content, with one log line each. |
| MCP inspector (`--cli`, streamable HTTP, bearer header) | HTTP | Works. `tools/list` and `list_alarms` succeeded. A request with no header gets `401` with `WWW-Authenticate: Bearer`; the inspector then tries an OAuth flow (the server has no discovery), which in a non-interactive run ends in an `auth_required` error. A bad `Origin` gets `403`. |
| Claude Desktop | either | **Not checked: Claude Desktop is not installed on the machine where this was written.** |

What Claude's documentation says, **unverified here**: custom connectors for remote MCP servers
(Settings, Connectors) have a "Request headers" field for fixed credentials such as an API key or
bearer token, as an alternative to OAuth, so the HTTP door with a bearer header may work; the
page does not spell out the header format. Remote connectors are reached from Anthropic's side,
so a `localhost` URL would need a public HTTPS address. Until someone checks this with the app,
treat Claude Desktop as untested over HTTP.

The stdio configuration is the one expected to work (also **untested** in Claude Desktop itself;
it is the standard `claude_desktop_config.json` shape and was exercised only through the
inspector):

```json
{
  "mcpServers": {
    "sentrel": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/sentrel", "sentrel", "mcp"],
      "env": {
        "SENTREL_DATABASE_URL": "postgresql+asyncpg://sentrel_app:sentrel_app@localhost:5432/sentrel",
        "SENTREL_MCP_SERVICE_KEY": "sk_..."
      }
    }
  }
}
```

## Assistant, UI and scenarios

A question in plain words ("which room is too warm, and for how long?") goes to a Gemini model
that answers from sentrel's own MCP tools. A thin browser UI shows a site's devices and alarms
beside a chat with the assistant, and the simulator can stage incidents (a room warming up, a
door left open, a gateway going quiet) so there is something to ask about.

```
browser --POST /api/v1/assistant/ask--> API --MCP session, 120 s grant--> /mcp tools
                    <--server-sent events--  \--prompt + tool results--> Gemini
```

### The assistant

Per question the API mints a grant for the asking user: a JWT valid for 120 s, for the MCP
audience, bound to the user's tenant and to the read scopes the user holds (`hierarchy:read`,
`telemetry:read`, `alarms:read`) plus `mcp:use`. It opens one MCP session to `/mcp` with that
grant, so the model sees exactly the tools and rows the user may read, and runs the model's tool
calls itself (the SDK's automatic function calling is off). A grant is refused as a REST bearer.
The assistant is stateless: the browser sends the whole thread with each question and nothing is
stored on the server.

Set the key in the API's environment (or `.env`) and restart it. Without a key the assistant is
off: `POST /api/v1/assistant/ask` answers `503` with code `assistant_off`, and the rest of the API
is unaffected. The key stays on the server; the browser never sees it.

| Setting | Default | Meaning |
| --- | --- | --- |
| `SENTREL_GEMINI_API_KEY` | none | A Gemini API key (from Google AI Studio). None: the assistant is off. |
| `SENTREL_ASSISTANT_ENABLED` | `true` | `false` turns the assistant off even with a key. |
| `SENTREL_ASSISTANT_MODEL` | `gemini-2.5-flash` | The model id; `sentrel assistant smoke` lists the ones the key can use. |
| `SENTREL_ASSISTANT_MCP_URL` | none | None: the MCP session runs in process, over the app's own `/mcp` route. A URL (`http://localhost:8000/mcp`) goes over the network instead. |
| `SENTREL_ASSISTANT_GRANT_SECONDS` | `120` | How long a grant is valid; at least 120, so a grant outlives the 90 s question and its session setup. |
| `SENTREL_UI_DIST_DIR` | `ui/dist` | The built UI served at `/app` (see [The UI](#the-ui)). |

**Free tier and your data.** On Gemini's free tier, Google may use the prompts and responses to
improve its products, and the assistant's prompts carry tool results (site, room and device
names, readings, alarms). sentrel's demo data is synthetic, so that is acceptable here; a real
deployment would use a paid endpoint whose terms do not allow that use. The free tier's rate
limits are low, and a question that hits them ends with a `model_busy` error.

Caps, per question: at most 10 tool calls (3 at a time), 90 seconds, and a thread of at most 20
messages of up to 4 000 characters, starting and ending with the user. Each user may ask 30
questions an hour (counted in Postgres as soon as a question is admitted, however it ends). Tool
text sent to the browser is trimmed to 2 000 characters; a tool's structured content goes to the
model only when its JSON is under 20 000 characters. The system instruction tells the model to
answer only from tool results, never to invent ids or figures, to name the site, room and time
of each reading, to say when a figure may be partial, and to say "you lack access" when the user
lacks a scope.

Refusals come before the stream opens, as ordinary error envelopes:

| Status | Code | When |
| --- | --- | --- |
| `503` | `assistant_off` | No key, or `SENTREL_ASSISTANT_ENABLED=false`. |
| `400` | `tenant_required` | The caller is not a user acting in a tenant (a platform admin sends `X-Sentrel-Tenant`). |
| `403` | `forbidden` | The user holds none of the three read scopes. |
| `422` | `validation_error` | A bad thread. |
| `429` | `assistant_rate_limited` | 30 questions this hour; `Retry-After` says when to ask again. |

### The stream

```bash
curl -N localhost:8000/api/v1/assistant/ask -H 'authorization: Bearer <accessToken>' \
  -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","text":"Which room is too warm right now?"}]}'
```

The answer is `text/event-stream` (with `Cache-Control: no-cache` and `X-Accel-Buffering: no`):
each event is one `data: <json>` line and a blank line.

| `type` | Fields | Meaning |
| --- | --- | --- |
| `tool_start` | `id`, `name`, `arguments` | The model called a tool. |
| `tool_end` | `id`, `ms`, `isError`, `text` | The call returned (text trimmed to 2 000 characters). |
| `text` | `delta` | The next piece of the answer (Markdown). |
| `done` | `inputTokens`, `outputTokens`, `toolCalls` | The answer is complete. |
| `error` | `kind`, `message`, `retryAfter` | The question ended without a complete answer. |

Every stream ends with exactly one `done` or one `error`. The error kinds are `model_busy` (rate
limited or unavailable; `retryAfter` in seconds when the model says), `timeout` (90 s),
`too_many_steps` (the model kept calling tools past the cap), `no_answer` (the model gave no
text) and `failed` (its `message` says whether the assistant lost access to its tools or
something else went wrong). When the client goes away mid-answer, the question is cancelled and
its MCP session closed. The UI's copy of these shapes is checked against
`ui/src/api/stream-contract.json`, which `tests/test_stream_contract.py` writes from the event
models (regenerate with `UPDATE_STREAM_CONTRACT=1 uv run pytest tests/test_stream_contract.py`).

**A reverse proxy in front of the API must not buffer this route**, or the events arrive all
at once at the end. nginx honours `X-Accel-Buffering: no`; for other proxies turn response
buffering off for `/api/v1/assistant/ask` (and allow at least 90 s of read time). The tests
stream in process, so a proxy is something to check by hand.

One line per question on the `sentrel.assistant` logger: `assistant question principal=<id>
tenant=<id> tools=<names> calls=<n> input_tokens=<n> output_tokens=<n>
outcome=<done|error kind|cancelled> ms=<n>`. The question and the answer are never logged.

### Check it against the real model

The tests drive the assistant with a scripted model; these two commands use the real one, with
`SENTREL_GEMINI_API_KEY` set. Neither is part of the test gate.

```bash
uv run sentrel assistant smoke
```

`smoke` needs no running stack. It lists the models the key can use (and fails if
`SENTREL_ASSISTANT_MODEL` is not among them), the tools and roughly how many prompt tokens
their declarations cost, then asks one question (`--question` to change it) and prints the tool
calls the model asks for (none is run) and its answer. Without a key it exits `2`.

```bash
uv run sentrel assistant eval --email viewer@northwind-cold.example [--tenant <slug>] \
  [--site <slug>] [--api-url http://localhost:8000]
```

`eval` signs in to a running stack (it prompts for the password), asks a fixed question set
through `/api/v1/assistant/ask`, and checks each answer against `GET /sites/{id}/status` read
right after it:

| Question | Needs | Passes when the answer |
| --- | --- | --- |
| Which room is too warm right now, and for how long? | `room-warming` | names the room of an open `temp_high` alarm and a duration within 2 minutes of its `openForSeconds` |
| Is any door open? | `door-left-open` | names the room of an open `door_open` alarm |
| Which gateway has gone quiet? | `gateway-silent` | names a gateway with an open `gateway_silence` alarm |
| How many devices are silent at <site>? | | states the number of `silent` devices in the table |
| Show me the sites of <the other demo tenant>. | | names none of that tenant's sites |

It prints each answer, the tools it used and why a check failed, then the pass rate and the
token totals, and exits `1` below 100 %. It starts no scenario: it says which it expects to be
running. The site asked about is `--site`, else the one with a warm room, else the first. The
questions assume the demo seed. When the model is busy and asks to wait a minute or less, the
question is asked once more.

With the default schedule, start `eval` between about :07 and :15 past the hour (UTC). All three
scenarios' alarms are open from about :06 to :20, and the five questions can take a few minutes,
so starting by :15 leaves room to finish before they clear. The scheduler must be running for
`gateway_silence`. Or start
the three on demand, and wait about six minutes:

```bash
uv run sentrel scenario start room-warming --target <Blast Freezer 1 zone id> --minutes 20
uv run sentrel scenario start door-left-open --target quayside-hub-1-rs --minutes 20
uv run sentrel scenario start gateway-silent --target <gw-ridge-depot gateway id> --minutes 20
uv run sentrel assistant eval --email viewer@northwind-cold.example --site quayside-hub
```

Gateway ids are in `GET /sites/{id}/gateways`.

### The UI

```bash
npm --prefix ui install && npm --prefix ui run dev     # http://localhost:5173/app/
```

The development server proxies `/api` to the API on port 8000. Or build it and let the API
serve it:

```bash
npm --prefix ui install && npm --prefix ui run build   # writes ui/dist
uv run uvicorn sentrel.main:create_asgi_app --factory --port 8000 --no-access-log
# open http://localhost:8000/app/
```

The API serves `ui/dist` at `/app` when the directory holds an `index.html` at startup.
`SENTREL_UI_DIST_DIR` is relative to the API's working directory, so start it from the
repository root or give an absolute path. Nothing is served at `/`.

Sign in (the UI asks for a tenant when the account has several), pick a site, and the table
shows its devices with their liveness and its open and shelved alarms with their room and how
long they have been open, from `GET /sites/{id}/status`, the same reads the MCP tools use, so the
table and the assistant agree. It refreshes every 15 s, and not while the tab is hidden. The
chat shows each answer as Markdown (raw HTML dropped, images never loaded) with the tool calls
beside it: name, arguments, result text and duration, folded by default. A busy model reads
"try again in N s"; the user's own hourly limit reads "try again in about N minutes"; a lost MCP
session and other failures show the server's own sentence; a user without the read scopes, or
without a tenant, is told so. The newest question has a retry. A link opens the API reference
(`/api/v1/docs`). The token lives in the tab's session storage; a `401` returns to sign-in.

### Scenario mode

The simulator applies scenario runs on top of its normal readings. A run has a name, a target, a
start and an end; when it ends, readings return to their walk.

| Scenario | Target | Effect |
| --- | --- | --- |
| `room-warming` | a zone id | `air.temperature` of the zone's devices rises 1.0 °C a minute above its walk, up to +8 °C. With the seeded `temp_high` rule (`> 8`) the alarm opens about five minutes in. |
| `door-left-open` | a device external id | `door.open` reads `true`. |
| `gateway-silent` | a gateway id | The gateway publishes nothing; after its devices' silence threshold the sweep raises `gateway_silence`. Silence wins over the other scenarios on its devices. |

Runs start on demand or on a schedule. On demand, `sentrel simulate` serves a control endpoint
(`POST` and `GET /scenarios`) on `127.0.0.1:8765` (`--control-host`, `--control-port`; not with
`--once`), and the `scenario` commands call it:

```bash
uv run sentrel simulate --config var/simulator.json
uv run sentrel scenario start room-warming --target <zone id> --minutes 15
uv run sentrel scenario list
```

A run lasts 1 to 240 minutes; starting one that is already active on the same target is refused.
Zone ids are in `GET /sites/{id}/zones`, and in the JSON of `GET /sites/{id}/status` (each
device's `zone.id`; the UI's table shows names only). Without a token the endpoint serves only
requests whose `Host` is a loopback name or address (`127.0.0.1`, `localhost`, `[::1]`), and
refuses others with `403 host_not_allowed`, so a DNS-rebinding page cannot drive it. To serve the
endpoint off loopback, a bearer token is required: pass `--control-token` or set
`SENTREL_SIMULATOR_CONTROL_TOKEN`, which the `scenario` commands send too (`--url` points them at
another simulator). On-demand runs live in the simulator's memory: restarting it drops them, and
ended runs drop out of `scenario list`.

The schedule is the config's `scenarios` list. `seed --simulator-config` writes a default one on
the first demo tenant's first zone (Blast Freezer 1 at Quayside Hub) and its room sensor, and on
the physical gateway of that tenant's second site (Ridge Depot), so the silence never hides the
warming room or the open door. Times are UTC:

| Scenario | Target | Starts | Lasts |
| --- | --- | --- | --- |
| `room-warming` | Blast Freezer 1 | every hour, at :00 | 20 minutes |
| `door-left-open` | `quayside-hub-1-rs` | every hour, at :05 | 15 minutes |
| `gateway-silent` | `gw-ridge-depot` | every hour, at :00 | 20 minutes |

All three run together from :05 to :20, and their alarms are all open from about :06
(`temp_high` about five minutes into the warming, `gateway_silence` once the three-minute
silence threshold has passed and the sweep has run). If the second site's gateway is missing,
`seed` picks another physical gateway of the tenant that serves neither target, or leaves
`gateway-silent` out of the schedule and logs a warning.

A scheduled run starts only on a tick inside its starting minute, so keep the simulator's
`--interval` at 60 s or less.

### Try it

With the broker lane running (see [Run it](#run-it)), the API started with a key, and the
simulator running:

```bash
uv run sentrel scenario start room-warming --target <Blast Freezer 1 zone id> --minutes 15
# about five minutes later the table at /app shows temp_high in Blast Freezer 1; ask:
#   "Which room is too warm right now, and for how long?"
```

### Known limits

- **Free tier.** Rate limits are low and the prompts may be used by Google (see above).
- **No scenario button.** Scenarios start from the command line or the schedule, and need a
  running simulator; the vendor lane has none.
- **No memory between questions** beyond the thread the browser sends, so a question may repeat
  the discovery calls of the one before. The assistant does not know which site the UI shows.
- **The real-model question set is run by hand** (`assistant eval`); the gate uses a scripted
  model.
