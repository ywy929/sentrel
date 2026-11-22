# MCP server

`sentrel` serves its read-only data to MCP clients (Claude Desktop, the MCP inspector, sentrel's
own [assistant](assistant-ui-scenarios.md)) as eight tools. A client asks in plain words ("which devices are silent at Quayside
Hub?"); the tools answer with a text block for the model and the same facts as structured content.

## The tools

| Tool | Scope | What it does |
| --- | --- | --- |
| `list_sites` | `hierarchy:read` | Sites with id, slug, name, time zone, write lock, and zone and device counts. |
| `site_overview` | `hierarchy:read` | One site's device counts (reporting, silent, unknown, out of service), open and shelved alarms when the key may read alarms, and the 20 worst devices. |
| `list_zones` | `hierarchy:read` | The zones of one site with their device counts. |
| `find_devices` | `hierarchy:read` | Devices narrowed by site, zone, liveness (`reporting`, `silent`, `unknown`; in-service devices only, needs a site or zone) or part of a name. |
| `get_device` | `hierarchy:read` | One device: type, channels, gateway kind and transport, liveness; latest readings with `telemetry:read`; open and shelved alarm counts with `alarms:read`. |
| `latest_readings` | `telemetry:read` | The most recent value of every channel of up to 50 devices, with ages; unknown ids come back as not found. |
| `reading_history` | `telemetry:read` | One device, 1 to 5 channel keys, a window of at most 31 days (`from`, optional `to`). |
| `list_alarms` | `alarms:read` | Alarms by state (`open`, `shelved`, `cleared`, `active` = open plus shelved, the default), site, device or severity; its counts cover the whole scope, whatever the state. |

A key sees only the tools whose scope it holds, plus `mcp:use` to connect at all; a tool called
without its scope answers with a sentence naming the missing scope.

## The funnel

Start with `list_sites` when you do not know the site, then `site_overview` for how it is doing,
`list_zones` or `find_devices` to narrow down, `get_device` for one device, and
`latest_readings`, `reading_history` or `list_alarms` for the detail. Each tool's description
names the next tool to reach for.

## Computed fields

The server does the arithmetic so a model does not have to: `serverNow` on every result (the
clock the ages are measured against), `openForSeconds` on an alarm (to now, or to when it
cleared), `secondsSinceLastReport` and `ageSeconds` on devices and readings, and `liveness`
(`reporting`, `silent` or `unknown`) with a reason when it is not `reporting`: for example
`never_reported`, `no_expected_interval`, `out_of_service`, `gateway_silent` (the device's
gateway is silent, so the device is not blamed) and `feed_down` (a vendor feed is failing).
`reading_history` puts a per-key summary (count, minimum, maximum) in the text and the raw samples in
the structured content; it does not bucket.

## Caps, cursors and "and N more"

Lists never grow unbounded. `list_sites`, `list_zones`, `find_devices` and `list_alarms` take a
`limit` (default 50, at most 200) and return `total`, `more` and a `nextCursor` to pass back; the
text block ends with `and N more` when a page was cut. `site_overview` shows at most 20 devices,
`latest_readings` takes at most 50 devices, and `reading_history` holds 500 samples per key; keys
cut at that cap are named so the caller can shorten the window. Text taken from the
database (names, values) is clipped and flattened to one line in the text block.

## Errors are sentences

A bad argument, an unknown id or a missing scope comes back as an error result holding one plain
sentence saying what to do next (not a stack trace, not an HTTP status), so a model can correct
itself and call again.

## Tenant binding

The caller is a service key (`sk_...`) holding `mcp:use`; it belongs to one tenant, and every call
runs inside that tenant's row-level security. No tool takes a tenant argument, and an id from
another tenant looks like an id that does not exist. Mint a key through the service-key API with
`mcp:use` plus the read scopes it should have; `sentrel seed` prints one (`demo-mcp`:
`mcp:use`, `hierarchy:read`, `telemetry:read`, `alarms:read`) for the first demo tenant, once, as

```text
export SENTREL_MCP_SERVICE_KEY=sk_...
```

The database keeps only its hash, so a later seed run says it exists and prints nothing.

## Two doors

**stdio** runs the server as a child process of the client. It reads the database directly, so it
needs `SENTREL_DATABASE_URL` (and the rest of the app's settings) in its environment. Prefer the
environment variable `SENTREL_MCP_SERVICE_KEY` to the `--service-key` flag: a flag is visible in
`ps`. The key is checked once at startup; a session keeps working after its key is revoked until
the process restarts. Logs go to stderr (stdout is the protocol).

```bash
export SENTREL_DATABASE_URL=postgresql+asyncpg://sentrel_app:sentrel_app@localhost:5432/sentrel
export SENTREL_MCP_SERVICE_KEY=sk_...
# the inspector passes only some of its environment on, so give the child its settings with -e
npx @modelcontextprotocol/inspector --cli \
  -e SENTREL_MCP_SERVICE_KEY="$SENTREL_MCP_SERVICE_KEY" -e SENTREL_DATABASE_URL="$SENTREL_DATABASE_URL" \
  uv run --project /path/to/sentrel sentrel mcp --method tools/list
# interactive UI: the same without --cli and --method
```

**HTTP** is part of the API at `/mcp` (stateless streamable HTTP). Send the key as
`Authorization: Bearer sk_...`:

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http \
  --header "Authorization: Bearer $SENTREL_MCP_SERVICE_KEY" \
  --method tools/call --tool-name site_overview --tool-arg siteId=<site id>
```

A missing, unknown, revoked or `mcp:use`-less key gets `401` with `WWW-Authenticate: Bearer`.

## Origin and rate limit

A request carrying an `Origin` header that is not in `SENTREL_MCP_ALLOWED_ORIGINS` (a JSON list,
empty by default) gets `403`; a request with no `Origin` (desktop clients, curl) is accepted.
Each principal may make 120 HTTP requests a minute; over that is `429` with `Retry-After`.
The limit counts every authenticated HTTP request, `tools/list` included, not only tool calls;
requests refused for their `Origin` or their key are not counted. stdio is not rate limited.

## What is logged

One line per tool call on the `sentrel.mcp` logger: `mcp tool call principal=<id> tenant=<id>
tool=<name> outcome=<ok|tool_error|denied|error> ms=<n>`. Arguments and results are never logged,
and a database error's text is stripped of its bound parameters.

## Read-only

There are no write tools, on purpose. A model acting on a freezer is a different risk from a
model reading about it: commands need the write lock, an authenticated person and an audit
trail, which a key held by a chat client does not give. Control stays in the API.

## Known limits

- **No OAuth discovery.** The key is a bearer secret, not a token issued to a user; a client that
  insists on an OAuth flow cannot use the HTTP door (see below).
- **No snapshot tool.** Camera images are not offered over MCP.
- **stdio needs database access** from wherever the client runs, and checks its key only at start.
- Results are capped as described above; there is no way to ask for everything.

## Client compatibility

Checked on 2026-11-22 against a local API and the compose database with the seeded `demo-mcp` key.

| Client | Door | Result |
| --- | --- | --- |
| MCP inspector (`npx @modelcontextprotocol/inspector --cli`) | stdio | Works. `tools/list` returned all eight tools; `list_sites` and `site_overview` returned text and structured content, with one log line each. |
| MCP inspector (`--cli`, streamable HTTP, bearer header) | HTTP | Works. `tools/list` and `list_alarms` succeeded. A request with no header gets `401` with `WWW-Authenticate: Bearer`; the inspector then tries an OAuth flow (the server has no discovery), which in a non-interactive run ends in an `auth_required` error. A bad `Origin` gets `403`. |
| Claude Desktop | either | **Not checked: Claude Desktop is not installed on the machine where this was written.** |

What Claude's documentation says, **unverified here**: custom connectors for remote MCP servers
(Settings, Connectors) have a "Request headers" field for fixed credentials such as an API key or
bearer token, as an alternative to OAuth, so the HTTP door with a bearer header may work; the
page does not spell out the header format. Remote connectors are reached from Anthropic's side,
so a `localhost` URL would need a public HTTPS address. Until someone checks this with the app,
treat Claude Desktop as untested over HTTP.

The stdio configuration is the one expected to work (also **untested** in Claude Desktop itself;
it is the standard `claude_desktop_config.json` shape and was exercised only through the
inspector):

```json
{
  "mcpServers": {
    "sentrel": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/sentrel", "sentrel", "mcp"],
      "env": {
        "SENTREL_DATABASE_URL": "postgresql+asyncpg://sentrel_app:sentrel_app@localhost:5432/sentrel",
        "SENTREL_MCP_SERVICE_KEY": "sk_..."
      }
    }
  }
}
```
