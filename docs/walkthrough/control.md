# Control

Sentrel can send a command to a device, by hand or on a daily schedule, over either transport
(an MQTT downlink for broker gateways, the vendor cloud's API for vendor gateways). The
acceptance it is built to: a command reaches a simulated device on both transports, and is
refused when the site is write-locked.

## The write lock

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

## Device-type commands

A device type declares the commands its devices accept, in `commands`: a name and typed
parameters (`number`, `integer` or `boolean`, with optional `min` and `max`).

```json
{"name": "set_setpoint", "params": [{"key": "value", "dataType": "number", "min": -30, "max": 10}]}
```

Every declared parameter is required and an unknown parameter is refused, so there are no optional
parameters. The seed declares `set_setpoint` and `start_defrost` on "Refrigeration controller".

## A command's life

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

## The two transports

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

## Errors and retry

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

## Profiles, zone schedules and the tick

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
- **Edge-triggered.** The tick compares that instant with the one it stored. Only a later one
  fires; an older one, from a slow or overlapping tick, never does. The claim is a conditional
  update, so each boundary fires once however many ticks run. Each fire sends one ordinary
  command per device, issued by the schedule, so the lock, the checks and the records are
  exactly those of a hand-issued command.
- **Downtime.** After the tick was down, only the latest boundary fires, not each missed one.
- **Edits.** After an edit, a step fires at once only if the new latest crossed boundary is
  later than the stored one. Moving a step to an earlier instant, changing only its
  parameters, or changing the site's time zone (which can move the latest boundary to an
  earlier instant) fires nothing until the next later boundary.
- **DST.** A step time in a spring-forward gap fires at the matching instant after the gap; a
  time repeated by a fall-back fires once, at the first occurrence.
- **New and re-enabled schedules.** A schedule created, re-pointed or re-enabled has a NULL or
  stale stored boundary, so its current step fires on the next tick.
- **While locked.** The tick still claims each new boundary but sends nothing (counted as
  `locked`). Unlocking therefore sends nothing: the device stays as it was until the next
  boundary.

## Abandoned commands

If the API dies between create and record, a command would stay `pending` for ever. Each tick
rejects every `pending` command older than 5 minutes as `abandoned`, retryable. It may or may not
have been sent: check the device before retrying.

## Try it

```bash
# command a seeded controller (the seed arms Quayside Hub already)
curl -s localhost:8000/api/v1/devices/<deviceId>/commands -H 'authorization: Bearer <accessToken>' \
  -H 'content-type: application/json' -d '{"name":"set_setpoint","params":{"value":-19}}'
```

For a broker device (for example `quayside-hub-1-rc`) the running simulator's next uplink reports
the setpoint; for a vendor device (`cn-fridge-1`, behind the fake chillnet) the next pull does.

## Known limits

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
- The tick has a 120 s budget: it starts no new schedule after that, and the next tick fires
  the ones left. Overlapping ticks are safe: a boundary is claimed only if it is later than the
  stored one, so a slow tick can never send an older step.
- Editing a step's time to an earlier instant, or changing the site's time zone so that the
  latest boundary is earlier than the stored one, does not fire at once; nothing fires until
  the next later boundary (for a time zone change, up to about a day).
- Profile and schedule writes are admin only.
