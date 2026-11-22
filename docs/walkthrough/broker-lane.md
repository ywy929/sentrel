# Broker lane: MQTT gateways

Gateways on the `broker` transport (`physical` and `self_reporting`) publish uplinks to an EMQX
broker. The forwarder, the broker's only subscriber, wraps each message in a Pub/Sub-push-shaped
envelope and posts it to the API, which decodes it, stores the readings and logs a reception.

```
gateway --MQTT--> EMQX --shared subscription--> forwarder --HTTP--> API /internal/broker/push
                   \--HTTP auth--> API /internal/broker/authenticate
```

## Run it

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
latest values as in [Send a reading](catalogue-and-direct-ingest.md#send-a-reading) (`GET /devices/{id}/telemetry/latest`).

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

## Topics and credentials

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

## Payload formats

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

## Ack contract and reception log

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

## Known limits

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
