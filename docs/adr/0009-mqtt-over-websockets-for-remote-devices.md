# 9. MQTT over WebSockets for remote devices

## Status

Accepted, 2026-11-22.

## Context

Gateways reach sentrel over MQTT (EMQX). Inside compose, every process uses plain
`mqtt://broker:1883`. A device outside the host must reach the broker too, but the deploy opens
no inbound port ([0008](0008-deploy-on-one-host-behind-a-cloudflare-tunnel.md)): the only way in
is the Cloudflare Tunnel, whose public hostnames carry HTTP, including WebSocket upgrades.
Plain MQTT on 1883 or 8883 is raw TCP, which a public hostname does not carry to an ordinary
client without extra software on the client's side.

## Decision

Remote devices speak MQTT over secure WebSockets:

- EMQX's WebSocket listener (8083, path `/mqtt`) is exposed inside the compose network only;
  the tunnel publishes it as `wss://mqtt.<domain>/mqtt`. Plain 1883 stays local.
- `src/sentrel/brokerurl.py` turns `mqtt://`, `mqtts://`, `ws://` and `wss://` URLs into
  client settings, with the URL path as the WebSocket path, and refuses credentials in the URL.
  The forwarder, the command sender and the simulator all accept any of them.
- Authentication and ACL do not change: EMQX asks the API about every client, and a gateway
  may publish only under its own topic.

`tests/test_brokerurl.py` covers the URL shapes and `tests/test_broker_ws_e2e.py` runs the
broker lane over WebSockets against a real EMQX.

## Alternatives

| Option | Verdict |
| --- | --- |
| Open 1883 or 8883 to the internet | Rejected: an inbound port and certificates on the host, the exposure the tunnel avoids. |
| A paid TCP proxy at the edge | Rejected: a cost for a demo. |
| Client-side `cloudflared` on each device | Rejected: every device would run and configure a tunnel client. |
| REST ingest only for remote devices | Rejected: loses the broker contract (topics, downlink commands, the reception log). |

## Consequences

Positive:

- No inbound port; TLS is terminated at Cloudflare.
- A device sees standard MQTT 5 over `wss://`, including downlink commands.
- One URL parser for every process; inside compose nothing changes.

Negative:

- Devices must support MQTT over WebSockets; many embedded stacks do, not all.
- Keepalives must stay under Cloudflare's idle limit (the 60 s default does).
- EMQX sees cloudflared's address, not the device's, so the peer address means nothing.
- Cloudflare is the TLS endpoint, so it sees the MQTT traffic in the clear.

## Revisit if

- Devices that cannot speak WebSockets have to connect.
- Message volume makes the WebSocket framing or the extra hop matter.
- The broker moves to a host with a public address and its own certificates.
