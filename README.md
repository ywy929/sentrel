# sentrel

sentrel is a multi-tenant monitoring platform for cold-chain facilities: freezer and chiller
rooms report over MQTT or through vendor clouds, and sentrel stores the readings, raises alarms,
sends commands, and answers questions about them through an MCP server and a chat assistant.
Each tenant's data is kept apart by Postgres row-level security, and the whole stack starts with
one command.

![The /app console: a device and alarm summary, the devices and alarms tables, and the assistant answering with its tool calls listed above the answer](docs/screenshots/chat-tool-call.png)

```
  simulator: gateways, scenarios                    browser           MCP clients
      | MQTT 5: 1883 locally, wss:// via the tunnel    | /app            | /mcp
      v                                                v                 v
    EMQX ------ HTTP auth on every connect ------>+--------------------------------+
    ^ | shared subscription                       | API: one FastAPI service       |
    | v                                           | REST /api/v1      MCP /mcp     |
    | forwarder ------ HTTP push ---------------->| assistant (SSE)   UI /app      |
    | scheduler ------ sweep, pull, tick -------->| /internal/* (own callers)      |
    |                                             +--------------------------------+
    |                                                |          |             |
    +------------ command downlinks -----------------+          |             +--> Gemini
  fake vendor clouds <------- pulls, commands ------------------+                  (model seam)
  (polarbase, chillnet)                                         v
                                                     Postgres: row-level security
                                                     forced on every tenant table
```

## Quick start

With nothing but Docker installed, and no `.env`:

```bash
docker compose --profile demo up --build
```

It builds one image, migrates and seeds Postgres, and starts the API, EMQX, the forwarder,
the scheduler, the simulator and the two fake vendor clouds. Readings arrive within a minute.
`docker compose --profile demo down` stops it; add `-v` to drop the data.

- The demo password is `demo-password`, for every seeded user; set `SENTREL_SEED_PASSWORD`
  before `up` to choose another (on a fresh volume; existing users keep theirs), and
  `SENTREL_SEED_VIEWER_PASSWORD` to give the viewers one of their own. Never use the default
  anywhere reachable from outside.
- Its ports (8000, 1883, 5432, 9101, 9102) listen on `127.0.0.1` only. To reach the demo from
  another machine, start it with `SENTREL_BIND_ADDRESS=0.0.0.0`, and only on a network you
  trust: its other secrets are the development values in this repository.
- A second `up` without `down` re-runs the seed, which rotates the simulator's broker
  passwords. The running simulator keeps its open sessions until it next reconnects, then
  restarts with the new ones.
- To run the processes on the host instead, see [Running sentrel on the host](docs/development.md).
  A host-run API needs `SENTREL_BROKER_AUTH_URL` exported for the broker (see `.env.example`).

## What to click

1. Open <http://localhost:8000/app> and sign in as `viewer@northwind-cold.example` with
   `demo-password`.
2. Pick **Quayside Hub** in the header. A strip counts the devices by liveness and the open and
   shelved alarms; below it, one table lists every device with its liveness (`reporting`,
   `silent`, `unknown`) and the other the site's alarms with their room and how long they have
   been open. It refreshes every 15 s.
3. Wait for an incident. Every hour (UTC) the simulator warms Blast Freezer 1 from :00 and
   leaves its room sensor's door open from :05; both alarms show from about :06 to :20. Ridge
   Depot's gateway goes quiet from :00, and its `gateway_silence` alarm opens a few minutes in.
4. Sign out, then sign in as `viewer@harbour-foods.example`: another tenant, with its own sites and
   no trace of Northwind's.
5. **API reference** in the header opens the interactive docs (`/api/v1/docs`).

The assistant beside the tables (below them on a smaller screen) lists each tool call above its
answer, and each opens to its raw arguments and result. It answers from the MCP tools once the
API has a Gemini key: set `SENTREL_GEMINI_API_KEY` in your shell or in `.env` before `up`, and
compose passes it to the API. Without one the chat answers "The assistant is turned off." See the
[assistant walkthrough](docs/walkthrough/assistant-ui-scenarios.md) for the questions to ask.

## Tenancy and isolation

- Every tenant-scoped table has row-level security enabled **and forced**; each transaction sets
  its tenant with a transaction-local setting, so a forgotten filter can only return that
  tenant's own rows, and a session with no tenant set sees none.
- Another tenant's site, device or alarm answers `404`, like one that does not exist; MCP and the
  assistant read through the same tenant sessions.
- `tests/test_isolation_sweep.py` checks every table and route against a real Postgres
  ([decision 0001](docs/adr/0001-row-level-security-for-tenancy.md)).

## Tests and the gate

Tests run against real Postgres and EMQX containers started by testcontainers, so Docker must
be running. The gate, one pass after another:

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src
uv run pytest -W error -q -p no:cacheprovider -m "not e2e"   # Postgres
uv run pytest -W error -q -p no:cacheprovider -m e2e         # Postgres and EMQX
npm --prefix ui ci && npm --prefix ui run check              # UI types, tests and build
```

CI (`.github/workflows/ci.yml`) runs these as the `python`, `e2e` and `ui` jobs, beside `image` (build
and boot), `audit` (runtime advisories fail), `leak` and `demo-smoke` (the quick start above,
then a reporting device). `scripts/install-hooks.sh` installs a pre-push hook that runs
`scripts/leak_check.py`; its word list lives outside the repository, and CI reads it from a
secret ([decision 0010](docs/adr/0010-leak-check-word-list-outside-the-repo.md)).

## Documentation

- **Walkthroughs**, one per lane or feature (start at the [docs index](docs/README.md)):
  [identity and tenancy](docs/walkthrough/identity-and-tenancy.md),
  [catalogue and direct ingest](docs/walkthrough/catalogue-and-direct-ingest.md),
  [broker lane](docs/walkthrough/broker-lane.md),
  [vendor lane](docs/walkthrough/vendor-lane.md),
  [alarms](docs/walkthrough/alarms.md),
  [control](docs/walkthrough/control.md),
  [blobs and events](docs/walkthrough/blobs-and-events.md),
  [MCP server](docs/walkthrough/mcp.md),
  [assistant, UI and scenarios](docs/walkthrough/assistant-ui-scenarios.md).
- **Decision records** in [docs/adr/](docs/adr/): why row-level security, one service,
  testcontainers, the MCP grant, the model seam, SSE, scenarios in the simulator, one host behind
  a tunnel, MQTT over WebSockets, the leak list and no API gateway.
- **Deploy runbook:** [one host behind a Cloudflare Tunnel](docs/deploy.md).
- **API reference:** [docs/api.html](docs/api.html) renders the committed `ui/openapi.json`
  (serve the repository with `python3 -m http.server 8080` and open
  <http://localhost:8080/docs/api.html>), and a running API serves `/api/v1/docs`.
- **Changes:** [CHANGELOG.md](CHANGELOG.md).

## Known limits

- **Rate limits are per principal** (a user, a service key, a device), counted in Postgres.
  Nothing limits per client address, sign-in included.
- **The assistant uses Gemini's free tier.** Google may use free-tier prompts and responses to
  improve its products, and the prompts carry tool results. sentrel's data is synthetic; a real
  deployment would use a paid endpoint
  ([decision 0005](docs/adr/0005-gemini-free-tier-behind-a-model-seam.md)).
- **The real-model question set** (`sentrel assistant eval`) has not been run yet, for want of a
  key; the gate drives the assistant with a scripted model.
- **No tracing**: logs only, one JSON object per line outside local and test.
- **The vendor lane talks to two invented fake clouds only**; there is no real vendor adapter.
- **Scenarios are broker lane only**; devices behind the fake vendor clouds have none.
- **Public camera snapshots are off** in the deploy (see the runbook's limits).
- **UI deep links are 404**: the UI has no client-side router, so open `/app` itself.

Each walkthrough has a Known limits section for its own lane.

## Licence

MIT, copyright Yeap Weng Yeow. See [LICENSE](LICENSE).
