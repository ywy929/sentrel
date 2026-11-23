# Assistant, UI and scenarios

A question in plain words ("which room is too warm, and for how long?") goes to a Gemini model
that answers from sentrel's own MCP tools. A thin browser UI shows a site's devices and alarms
beside a chat with the assistant, and the simulator can stage incidents (a room warming up, a
door left open, a gateway going quiet) so there is something to ask about.

```
browser --POST /api/v1/assistant/ask--> API --MCP session, 120 s grant--> /mcp tools
                    <--server-sent events--  \--prompt + tool results--> Gemini
```

## The assistant

Per question the API mints a grant for the asking user: a JWT valid for 120 s, for the MCP
audience, bound to the user's tenant and to the read scopes the user holds (`hierarchy:read`,
`telemetry:read`, `alarms:read`) plus `mcp:use`. It opens one MCP session to `/mcp` with that
grant, so the model sees exactly the tools and rows the user may read, and runs the model's tool
calls itself (the SDK's automatic function calling is off). A grant is refused as a REST bearer.
The assistant is stateless: the browser sends the whole thread with each question and nothing is
stored on the server.

Set the key in the API's environment (or `.env`) and restart it. In the demo
(`docker compose --profile demo up`), set `SENTREL_GEMINI_API_KEY` in the shell or in `.env`
before `up`: compose passes it to the API container. Without a key the assistant is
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

## The stream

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

## Check it against the real model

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

## The UI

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

Sign in (the UI asks for a tenant when the account has several), pick a site, and a summary
strip and two tables show its devices with their liveness and its open and shelved alarms with
their room and how long they have been open, from `GET /sites/{id}/status`, the same reads the
MCP tools use, so the tables and the assistant agree. It refreshes every 15 s, and not while
the tab is hidden. The chat shows each answer as Markdown (raw HTML dropped, images never
loaded) with the tool calls listed above it: name, arguments, result text and duration, folded by default. A busy model reads
"try again in N s"; the user's own hourly limit reads "try again in about N minutes"; a lost MCP
session and other failures show the server's own sentence; a user without the read scopes, or
without a tenant, is told so. The newest question has a retry. A link opens the API reference
(`/api/v1/docs`). The token lives in the tab's session storage; a `401` returns to sign-in.

## Scenario mode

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

In the demo (`docker compose --profile demo up`), the simulator's endpoint listens on its
container's loopback, so run the commands inside that container:

```bash
docker compose --profile demo exec simulator sentrel scenario start room-warming --target <zone id> --minutes 15
docker compose --profile demo exec simulator sentrel scenario list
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

## Try it

With the broker lane running (see [Run it](broker-lane.md#run-it)), the API started with a key, and the
simulator running:

```bash
uv run sentrel scenario start room-warming --target <Blast Freezer 1 zone id> --minutes 15
# about five minutes later the table at /app shows temp_high in Blast Freezer 1; ask:
#   "Which room is too warm right now, and for how long?"
```

## Known limits

- **Free tier.** Rate limits are low and the prompts may be used by Google (see above).
- **No scenario button.** Scenarios start from the command line or the schedule, and need a
  running simulator; the vendor lane has none.
- **No memory between questions** beyond the thread the browser sends, so a question may repeat
  the discovery calls of the one before. The assistant does not know which site the UI shows.
- **The real-model question set is run by hand** (`assistant eval`); the gate uses a scripted
  model.
