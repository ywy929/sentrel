# Blobs and events

A device (a door camera, say) keeps its images in a bucket, not in the database. The API only
signs short-lived URLs; the bytes go straight to the store. An image is announced afterwards as
an event, so the event row holds the key, never the bytes.

## The upload flow: mint, upload, announce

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

## Keys

`t/{tenantId}/d/{deviceId}/{YYYY}/{MM}/{DD}/{id}.{ext}`, with the date in UTC and `id` a
time-sortable 26-character lowercase base32 string (a 48-bit millisecond time, then 80 random
bits). The server mints every key, never the device: a device cannot pick a name that points
into another tenant's or another device's prefix, and a snapshot event whose key is not under
its own `t/{tenant}/d/{device}/` prefix is refused. The tenant prefix also lets a bucket policy or
lifecycle rule act per tenant. Readers treat the rest of a key as opaque.

## What the signature binds

The content type, the maximum size and the expiry (5 minutes) are bound into the signed upload,
so the store itself refuses a different type, a larger body or a late request; the API is not in
that path. On S3 this is a presigned POST policy (`content-length-range`, an exact
`Content-Type`); on GCS a V4 signed PUT (type and `x-goog-content-length-range` signed); on the
local store a signed token the token route checks. The mint response lists the exact headers or
form fields to send, so a client handles two shapes (PUT with headers, POST with fields).

## The three stores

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

## The rate limit

A device may mint 10 upload URLs a minute. The count is in Postgres, so it holds across API
instances. Authentication runs first, so a caller without a valid key never touches the counter;
the 11th mint within the minute is a `429` with `Retry-After`, and another device is unaffected.

## Reading snapshots

`GET /devices/{id}/snapshot` is the device's latest `snapshot` event with a 60-second download
URL; `GET /events/{id}/blob` does the same for a named event (`404` for an event that is not a
snapshot). Both need `telemetry:read`. A stored key outside the caller's tenant prefix is never
signed: the read fails closed with a `404` and a warning in the log. A device with no snapshot
is a `404` (`no_snapshot`).

## Events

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

## Vendor events

The scheduler's fifth job (`POST /internal/vendors/events`, every 300 s, `--events-interval`)
pulls door events from vendors that report them: chillnet's `door_open` and `door_closed`
become `door.opened` and `door.closed`, with source `vendor`. Each run re-reads the last six
hours, and the derived id keeps the overlap from storing anything twice. It touches none of the
telemetry pull's markers. A vendor error records nothing from that gateway; the other gateways in the run still ingest.

## Try it with the seed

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

## Known limits

- **Nothing verifies an upload.** A snapshot event can name a key that was never uploaded; it
  fails only when read.
- **No app-side retention or deletion.** Blobs expire by bucket lifecycle rule, which is the bucket's
  own configuration (the repository sets none); there is no deletion API.
- **No episodes.** Alarms stay as in [Alarms](alarms.md); vendor events are plain events, so a
  "door open" episode is two events, with no reconciliation and no link to alarms.
- **Events are never deleted** and the table is not partitioned.
- **The local store is for development only.** The API serves the bytes and the files sit on
  its disk.
- The vendor event pull re-reads six hours every five minutes, which costs vendor calls.
