# 6. Server-sent events over a POST for answers

## Status

Accepted, 2026-11-22.

## Context

An answer takes seconds to tens of seconds: the model calls tools, reads results, calls more,
then writes. The user should see the tool calls as they happen and the answer as it is
written. The request carries the whole thread (the assistant keeps no server-side state) and a
bearer token. The answer must also fit inside Cloudflare's 100-second limit on a proxied
request that sends nothing.

## Decision

`POST /api/v1/assistant/ask` takes the thread as JSON and answers `text/event-stream`
(`src/sentrel/assistant/routes.py`):

- one `data: <json>` line per event: `tool_start`, `tool_end`, `text`, then exactly one `done`
  or one `error`;
- every refusal (assistant off, no tenant, no scope, bad thread, rate limited) comes before the
  stream opens, as the API's ordinary JSON error envelope;
- `Cache-Control: no-cache` and `X-Accel-Buffering: no`, so proxies pass events through;
- a client that leaves cancels the question and closes its MCP session.

The UI reads the stream with `fetch` and parses the frames itself (`ui/src/api/stream.ts`).
`ui/src/api/stream-contract.json`, written by `tests/test_stream_contract.py` from the event
models, keeps the UI's copy of the event shapes in step with the server's.

## Alternatives

| Option | Verdict |
| --- | --- |
| Browser `EventSource` (GET) | Rejected: no request body and no custom headers, so the thread and the token would go in the URL. |
| WebSocket | Rejected: two-way traffic is not needed; a separate handshake, auth and error model. |
| One JSON response at the end | Rejected: nothing to show for up to 90 s, close to the proxy timeout. |
| Start a job, then poll | Rejected: needs server-side state the stateless assistant avoids. |

## Consequences

Positive:

- Plain HTTP: the same authentication, error envelope and OpenAPI entry as every other route.
- Tool calls are visible while they run, which makes answers easy to check.
- The server stays stateless; each question is one request.

Negative:

- No `EventSource`, so no built-in reconnect: a dropped stream is a lost answer, and the user
  retries the question.
- A proxy that buffers responses breaks the stream; that has to be configured by hand
  (nginx honours `X-Accel-Buffering`).
- OpenAPI cannot describe the event shapes, hence the separate stream contract file.

## Revisit if

- Answers must survive a dropped connection (resume by event id).
- The server needs to push without a question (live alarms), which a long-lived channel suits.
