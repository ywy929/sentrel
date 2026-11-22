# Device catalogue and direct ingest

The seed also creates, per tenant, two device types ("Room sensor" and "Refrigeration
controller"), one physical gateway per site (`gw-<site-slug>`), and per zone a room sensor
(`<site-slug>-<n>-rs`, through the site gateway) and a self-reporting controller
(`<site-slug>-<n>-rc`), where `n` is the zone's position in the site, from 1.

Same conventions as [identity and tenancy](identity-and-tenancy.md#endpoints). Gateways, devices and device types use `hierarchy:read` /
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

## Send a reading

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

## Channels and values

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

## Dropped readings

Ingest never fails a request for a bad reading. It stores what it can and lists the rest under
`dropped`, each with the sample's `ts`, the channel `key` (null when the whole sample went), and
one of four reasons:

| Reason | Meaning |
| --- | --- |
| `unknown_channel` | the device does not declare this key |
| `invalid_value` | the value does not coerce to the channel's data type |
| `future_timestamp` | the sample is more than 1 hour ahead of server time (whole sample) |
| `stale_timestamp` | the sample is more than 90 days old (whole sample) |

Within a request the first value for a `(key, ts)` pair wins, and repeats count as duplicates.
A repeat whose value is invalid counts as `invalid_value` instead. An older sample after a
newer one is kept in history but never replaces the latest value.

## Known limits

- **Telemetry is kept for ever.** It is stored in monthly partitions, but no job drops old ones
  (only the broker reception log has a retention window).
- **History is raw samples only**: no aggregates or downsampling, at most 31 days and 1000
  samples per request.
- **Changing a channel's data type, or removing the channel, drops its latest value**; history
  keeps the old samples.
- **No backfill beyond 90 days**: older samples are dropped as `stale_timestamp`.
- **External ids are case-sensitive**, so `AA:BB` and `aa:bb` are two devices.
