# Changelog

sentrel follows [semantic versioning](https://semver.org/). Before 0.10.0 the version stayed at
0.1.0 while the platform was built; 0.10.0 is the first release and sums up that work, in the
order it was built.

## Unreleased: the `dashboard-api` branch

Additions made for frostline, an operations console that is sentrel's first full client. Each
has its own tests, including one per permission refusal.

### Device catalogue

- Presentation declarations on device types: per channel a label, unit, kind, state words,
  period and reset, additive and running-total markers; per type a kind, a service and up to
  three lead readings.
- Plan coordinates in metres on sites, zones, gateways and devices.
- A cadence read per device type, with a preview of how a proposed overdue threshold would
  grade the type's devices; the site status read carries each device's interval, threshold
  and its source.

### Identity and tenancy

- `/auth/me` lists the caller's tenants with their roles; `/auth/switch` moves a session to
  another of them and keeps the presented token's expiry.

### History

- Aggregated history: one read per site of a channel per device per bucket (hour or day, cut
  at the site's local boundaries) as an average, a sum or the growth of a running total; at
  most 92 days and 50 000 points, with a statement timeout.
- A change history for device status and notes, sensor flags, device edits and type threshold
  changes, with who, from what, to what and a note; sensor flags (faulty or uncalibrated) per
  channel.

### Alarms

- The alarm list filters by rule (`ruleKey`, repeatable), so a client can read one rule's
  alarms without paging through the rest.

### Demo

- Eastgate Distribution Centre, opt-in (`SENTREL_SEED_EASTGATE`): 273 devices in 12 zones,
  four gateways (one a vendor cloud), freezer defrost schedules.
- `sentrel backfill --eastgate --days N` writes Eastgate's history to meet the live simulator.
- Simulator incidents on a schedule and on demand: a silent probe, a silent gateway, a warming
  room, a defrost off schedule and a door flood; a fast-reporting kind and a nonsense probe.
  Eastgate's doors stay shut unless an incident opens them, and its door sensors raise an
  alarm when one does.

## 0.10.0 (2026-11-22)

### Identity and tenancy

- Tenants, sites and zones, with Postgres row-level security forced on every tenant-scoped
  table; another tenant's resource is a `404`.
- Users with roles (`viewer`, `operator`, `admin`), sign-in with short-lived tokens, service
  keys with explicit scopes, platform administrators, member management, cursor pagination.
- In env `public`, a seed password requires `SENTREL_SEED_VIEWER_PASSWORD`: the seeded viewers
  get that password, not the admin one. It must be at least 10 characters and differ from the
  seed password, and a refused start does not print any part of a secret.
- The `sentrel` CLI: `db upgrade`, `admin create-user`, and an idempotent demo `seed`.

### Device catalogue and direct ingest

- Device types with typed channels, gateways (physical, self-reporting, vendor cloud) and
  devices that follow their type.
- Partitioned telemetry storage; REST ingest with per-reading drop reasons; latest, history
  and bulk-latest reads.

### Broker lane

- EMQX with HTTP authentication against the API and a per-gateway ACL; gateway broker
  credentials.
- The forwarder (shared subscription, bounded retry, dead-letter file), the push route's ack
  contract, `passthrough` JSON and `coldroom_v1` binary decoders, and a 90-day reception log.
- The scheduler and partition maintenance; the MQTT simulator.

### Alarms

- Threshold rules on device types, evaluated on every ingest lane and on rule changes.
- Device and gateway silence, with gateway suppression; acknowledge, shelve, unshelve and clear.

### Vendor lane

- A vendor adapter contract, integrations with credential references, and a scheduled pull
  that holds no database transaction while it waits on a vendor.
- `SENTREL_VENDOR_ALLOWED_HOSTS` (a JSON list of host names) limits an integration's base URL:
  any other host is a `422`. Env `public` requires it; elsewhere an empty list allows any host.
- Two invented fake vendor clouds, and feed-failure alarms that suppress their devices' silence.

### Control

- A per-site write lock with its own scope and audit trail.
- Device commands over both transports (an MQTT downlink, or the vendor's API), control
  profiles, zone schedules and an edge-triggered tick. The tick acts only on a boundary later
  than the stored one, so moving a step to an earlier time (or changing a site's time zone)
  no longer fires it at once.

### Blobs and events

- Server-minted blob keys, signed uploads bound to type, size and expiry, and three stores
  (local, S3-compatible, Cloud Storage); a per-device upload rate limit.
- Events with content-derived ids on REST, broker and vendor lanes; snapshot reads through
  short-lived signed URLs.

### MCP server

- Eight read-only tools over streamable HTTP (`/mcp`) and stdio, bound to one tenant, with
  computed liveness and durations, caps and cursors, and errors as sentences. The site overview
  counts alarms the same way as every other surface.

### Assistant, UI and scenarios

- An assistant that answers from the MCP tools with a short-lived per-user grant, over a
  Gemini model seam, streamed as server-sent events; `assistant smoke` and `assistant eval`.
- A thin React UI at `/app`: sign-in, site picker, live status table and chat.
- Scenario mode in the simulator: `room-warming`, `door-left-open` and `gateway-silent`, on a
  schedule or on demand.

### Hardening

- CI with parallel jobs: `python`, `e2e`, `ui`, `image`, `audit`, `leak` and `demo-smoke`,
  plus a migration drift check; Dependabot for Python, npm, Docker and actions.
- A leak check (word list outside the repository, secret shapes always) as a pre-push hook and
  a CI job.
- JSON logs outside local and test; internal routes refuse requests that came through the tunnel.
- One container image for every process; `docker compose --profile demo up --build` from a
  clean checkout to live data.
- Deploy configuration and a runbook for one host behind a Cloudflare Tunnel, with MQTT over
  WebSockets for remote devices.
- Text a database cannot store (a NUL or a lone surrogate) in a request body is a `422`, not a
  `500`; error bodies always encode. Descriptions are bounded, and time zones must be
  canonical names.
- Alarm and command status fields are enums in the API reference, built from the same lists as
  the database check constraints.
- Migration 0024 adds an index for the events list; run `db upgrade` before starting this
  version.
- `scripts/verify_public.sh` requires the MQTT host to complete a WebSocket handshake.
- The leak check reads UTF-16 and UTF-32 files that start with a BOM, and fails closed when it
  cannot read what it must check.
- Cloud Storage credentials are checked when the process starts, not at the first upload.
- No `assert` statements in `src` (enforced by lint); invariants raise explicit errors.
- Public documentation: this changelog, decision records, walkthroughs, a deploy runbook and an
  API reference; MIT licence.
