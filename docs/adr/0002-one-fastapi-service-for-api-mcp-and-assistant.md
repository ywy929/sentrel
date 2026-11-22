# 2. One FastAPI service for the API, MCP and the assistant

## Status

Accepted, 2026-11-22.

## Context

sentrel exposes its data three ways: a REST API for people and service keys, an MCP server for
model clients, and an assistant that answers questions in plain words from those MCP tools. A
browser UI sits on top. Each could be its own service. Separate services would each need the
same authentication, scopes, tenant sessions and error envelope, and they would have to agree
on what "a silent device" or "an open alarm" means.

## Decision

One FastAPI app (`create_app` in `src/sentrel/main.py`) serves all of it:

- the REST API under `/api/v1`, with its OpenAPI document and docs at `/api/v1/docs`;
- the MCP server at `/mcp` (stateless streamable HTTP), as a route for exactly that path, so
  every other path keeps the API's own 404;
- the assistant at `POST /api/v1/assistant/ask`. By default its MCP session runs in process,
  over the app's own `/mcp` route (`SENTREL_ASSISTANT_MCP_URL` unset);
- the built UI at `/app`, from the same origin;
- the internal routes that EMQX, the forwarder and the scheduler call.

The other processes (forwarder, scheduler, simulator, fake vendor clouds, migrate, seed) are
separate processes, but run from the same image and the same `sentrel` CLI, and reach the API
over HTTP. `sentrel mcp` serves the same tools over stdio for desktop clients.

The MCP tools and `GET /sites/{id}/status` share their reads, and
`tests/test_site_status.py` checks they agree, so the UI's table and the assistant's answers
describe the same facts.

## Alternatives

| Option | Verdict |
| --- | --- |
| Separate MCP service | Rejected: duplicates authentication and tenant sessions, adds a network hop and a deploy unit. |
| Separate assistant service | Rejected: it would still call MCP over the network and hold the model key; nothing gained at this size. |
| UI on its own host | Rejected: a second origin means CORS, and the token would cross origins. |
| Microservices per lane | Rejected: the lanes share ingest, alarms and tenancy; splitting them splits one transaction model. |

## Consequences

Positive:

- One authentication path, one scope check, one tenant session helper, one error envelope.
- One deploy unit and one origin; the UI needs no CORS.
- The assistant is the MCP server's first real client, so outside MCP clients get a door that
  is exercised on every question.

Negative:

- The parts cannot be scaled separately. A burst of assistant questions (each up to 90 s)
  shares the API's event loop and database pool.
- The image runs one uvicorn worker; CPU-heavy work anywhere in the app slows everything.
- A fault in one part (say the assistant) can affect the REST API's availability.

## Revisit if

- Assistant traffic needs its own scaling or its own failure domain.
- The MCP door needs OAuth discovery tied to a separate authorisation server.
- Separate teams own the API and the assistant.
