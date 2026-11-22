# Vendor lane

Some devices report to a vendor's cloud, not to the broker. A `vendor_cloud` gateway (vendor API
transport) points at an integration; the scheduler's pull job asks the vendor for each live
device's readings and stores them through the same path as the REST ingest, so latest values,
history and threshold alarms behave as for any other device.

```
scheduler --every minute--> API /internal/vendors/pull --> adapter --HTTP--> vendor cloud
                                  \--> ingest + threshold evaluation, one short transaction per device
```

## The adapter contract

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

## Add a vendor

1. Write `src/sentrel/vendors/<slug>.py`: the adapter class, decorated with `@register`.
2. Import it in `main.py` next to the others, so it registers when the app starts.
3. Test it against a fake of the vendor's API (see `tests/test_fakevendors.py` and
   `tests/test_vendor_e2e.py` for how the two below are driven).

Nothing else changes: integrations, pulling, markers, alarms and the API are vendor-blind.

## The two fake clouds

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

`--host` defaults to `127.0.0.1`. The demo profile (see [Quick start](../../README.md#quick-start)) runs the two
fakes as containers too: its seed uses `--fakevendor-base-url-template
http://fakevendor-{slug}:{port}`, and the seed and the API share development vendor secrets from
compose (override `SENTREL_VENDOR_SECRET_POLARBASE_DEMO` / `_CHILLNET_DEMO`), so the vendor devices
report there as well.

## Integrations and credential references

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

## The pull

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

## Feed failure and suppression

A feed is down when its integration is deleted (reason `integration_deleted`), disabled
(`integration_disabled`) or `auth_failed`, after 3 consecutive
failed pulls, or when no pull was attempted for 3 pull intervals (counted from the gateway's
creation if it was never pulled). The alarm sweep then raises one `feed_failure` alarm (major) on
the gateway; one with no live, in-service device has it cleared as `rule_removed`. Vendor
gateways get no `gateway_silence`; and while the feed is down its devices'
silence alarms are suppressed: not raised, not cleared, not touched, because every device
behind it would be silent for the same reason. Recovery clears the alarm as `recovered`, and the
devices are judged again. See [Alarms](alarms.md).

A vendor device's latest reading is up to one pull interval old by design, so its silence
threshold is the larger of its type's and 4 pull intervals (one more than the 3 failed pulls that
take the feed down): with the default 300 s interval, 1200 s. A failing feed is therefore declared
down, and its devices suppressed, before any of them can go silent; a single device that stops
reporting behind a healthy feed still raises `silence`, after that threshold.

## Known limits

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
- `baseUrl` is admin-controlled. `SENTREL_VENDOR_ALLOWED_HOSTS` (a JSON list) limits its host:
  with a list set, creating or changing an integration to any other host is a `422`. It matches
  host names only (any case), not ports: a listed host is reachable on any port. Env
  `public` requires a list (the public deploy lists the two fake vendor clouds); without one,
  as in the local demo, the server calls whatever host an admin configures.
