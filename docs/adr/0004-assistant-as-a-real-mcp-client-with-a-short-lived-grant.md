# 4. The assistant as a real MCP client with a short-lived grant

## Status

Accepted, 2026-11-22.

## Context

The assistant answers a signed-in user's question from sentrel's data. It must never show that
user anything they could not read themselves: not another tenant's rows, and not alarms when
their role lacks `alarms:read`. The MCP server already exposes exactly those reads, bound to a
tenant and filtered by scope, for outside clients that hold a service key.

The question is what credential the assistant presents, and whether it uses the MCP server at
all or calls the read functions directly.

## Decision

The assistant is a real MCP client of sentrel's own MCP server, with a grant minted per
question:

- `issue_grant` (`src/sentrel/mcp/grant.py`) signs a JWT with audience `sentrel-mcp`, valid
  for `SENTREL_ASSISTANT_GRANT_SECONDS` (default and minimum 120 s), bound to the user's tenant
  and to the read scopes the user holds (`hierarchy:read`, `telemetry:read`, `alarms:read`),
  plus `mcp:use`.
- User access tokens carry no audience, so a grant is refused as a REST bearer, and the MCP
  door refuses a user token.
- Per question the API opens one MCP session with that grant
  (`src/sentrel/assistant/mcp_client.py`), lists the tools the grant allows, and runs the
  model's tool calls itself (`src/sentrel/assistant/loop.py`); the SDK's automatic function
  calling is off. The session closes when the answer ends or the client leaves.

## Alternatives

| Option | Verdict |
| --- | --- |
| Call the read functions in process | Rejected: skips the door, so the assistant and outside MCP clients could drift apart. |
| A tenant service key for the assistant | Rejected: tenant-wide and long-lived; ignores the asking user's role. |
| Forward the user's access token to MCP | Rejected: a 60-minute token, valid at the REST API with the user's write scopes. |
| Let the model provider call `/mcp` directly | Rejected: the server would have to be reachable by the provider, and the provider would hold a credential. |

## Consequences

Positive:

- The model sees exactly the tools and rows the user may read; isolation comes from the same
  forced row-level security as everything else.
- A leaked grant reads only, for one tenant, for at most a couple of minutes, and cannot be
  used at the REST API.
- Every question exercises the MCP door end to end.

Negative:

- An MCP session per question costs a few round trips before the first tool call.
- A grant outlives a revoked membership by up to its lifetime.
- Two kinds of JWT share a signing key; keeping them apart depends on the audience checks,
  which `tests/test_assistant_grant.py` pins.

## Revisit if

- Write tools are added to MCP: acting needs a consent step, not a silent grant.
- Questions routinely need longer than the grant.
- MCP gains a standard delegated-authorisation flow the door could adopt.
