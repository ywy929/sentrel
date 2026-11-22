# sentrel documentation

The [front page](../README.md) has the one-command demo and what to click. This index lists
everything else.

## Running it

- [Running sentrel on the host](development.md): prerequisites, starting the processes one by
  one for development, and the tests.
- [Deploying on one host behind a Cloudflare Tunnel](deploy.md): the public deploy runbook,
  with verification, rollback and backups.
- [API reference](api.html): the committed OpenAPI document (`ui/openapi.json`) rendered by
  Redoc. Browsers refuse to fetch the schema from a `file://` page, so serve the repository
  root (`python3 -m http.server 8080`) and open <http://localhost:8080/docs/api.html>. A
  running API serves the same reference, interactive, at `/api/v1/docs`.

## Walkthroughs

One page per lane or feature, each with the routes, the rules, commands to try and its known
limits. They assume an API on `localhost:8000`, run as in [development](development.md) or by
the demo. In the demo the simulator's scenario control endpoint listens inside its container
only, so run the `scenario` commands there:
`docker compose --profile demo exec simulator sentrel scenario list`.

| Page | What it covers |
| --- | --- |
| [Identity and tenancy](walkthrough/identity-and-tenancy.md) | Sign-in, users, platform administrators, tenant routes and scopes. |
| [Device catalogue and direct ingest](walkthrough/catalogue-and-direct-ingest.md) | Device types, gateways, devices, REST telemetry ingest and reads. |
| [Broker lane](walkthrough/broker-lane.md) | MQTT gateways, EMQX authentication, the forwarder, payload formats, the reception log. |
| [Vendor lane](walkthrough/vendor-lane.md) | Vendor adapters, the two fake clouds, integrations, the scheduled pull, feed failure. |
| [Alarms](walkthrough/alarms.md) | Threshold rules, silence, the alarm lifecycle and the sweep. |
| [Control](walkthrough/control.md) | The write lock, device commands on both transports, profiles and schedules. |
| [Blobs and events](walkthrough/blobs-and-events.md) | Signed uploads, the three blob stores, events and vendor events. |
| [MCP server](walkthrough/mcp.md) | The eight read-only tools, tenant binding, the stdio and HTTP doors. |
| [Assistant, UI and scenarios](walkthrough/assistant-ui-scenarios.md) | The assistant and its stream, the UI, scenario mode. |

## Decision records

Each record states one decision: its context, the alternatives with verdicts, the consequences,
and when to revisit it. A changed decision gets a new record that supersedes the old one.

| # | Decision |
| --- | --- |
| [0001](adr/0001-row-level-security-for-tenancy.md) | Row-level security for tenancy |
| [0002](adr/0002-one-fastapi-service-for-api-mcp-and-assistant.md) | One FastAPI service for the API, MCP and the assistant |
| [0003](adr/0003-testcontainers-over-ci-service-containers.md) | Testcontainers over CI service containers |
| [0004](adr/0004-assistant-as-a-real-mcp-client-with-a-short-lived-grant.md) | The assistant as a real MCP client with a short-lived grant |
| [0005](adr/0005-gemini-free-tier-behind-a-model-seam.md) | The Gemini free tier behind a model seam |
| [0006](adr/0006-server-sent-events-over-a-post-for-answers.md) | Server-sent events over a POST for answers |
| [0007](adr/0007-scenario-mode-lives-in-the-simulator.md) | Scenario mode lives in the simulator |
| [0008](adr/0008-deploy-on-one-host-behind-a-cloudflare-tunnel.md) | Deploy on one host behind a Cloudflare Tunnel |
| [0009](adr/0009-mqtt-over-websockets-for-remote-devices.md) | MQTT over WebSockets for remote devices |
| [0010](adr/0010-leak-check-word-list-outside-the-repo.md) | The leak-check word list outside the repository |
| [0011](adr/0011-no-api-gateway.md) | No API gateway |

## Changes and licence

[CHANGELOG.md](../CHANGELOG.md) and [LICENSE](../LICENSE) (MIT).
