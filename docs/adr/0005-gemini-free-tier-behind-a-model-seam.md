# 5. The Gemini free tier behind a model seam

## Status

Accepted, 2026-11-22.

## Context

The assistant needs a hosted model that can call tools. sentrel is a demo with synthetic data
and no budget for per-question charges. The tests must not depend on a model at all: they need
to be deterministic, free and offline, and still cover the loop, the caps and every error path.

## Decision

- **A model seam.** `src/sentrel/assistant/model.py` defines what the loop asks of a model (a
  session that streams text pieces, then tool calls, then token usage) and a scripted fake of
  it. `src/sentrel/assistant/gemini.py`, using `google-genai`, is the only provider adapter.
  The gate drives the assistant with the scripted model.
- **Gemini's free tier** is the default provider, with `SENTREL_ASSISTANT_MODEL`
  `gemini-2.5-flash`. Without `SENTREL_GEMINI_API_KEY` the assistant is off: the route answers
  `503 assistant_off` and the rest of the API is unaffected. The key stays on the server.
- **By hand against the real model:** `sentrel assistant smoke` checks the key, the model and
  the tool declarations; `sentrel assistant eval` asks a fixed question set through a running
  stack and checks each answer against the status table.

## Alternatives

| Option | Verdict |
| --- | --- |
| Paid Gemini endpoint | Deferred: right for real data, needless cost for synthetic data; the same adapter. |
| Another hosted provider on a paid plan | Deferred: a charge per question for a demo; one new adapter behind the seam if wanted. |
| A local model on the host | Rejected for now: slower on the deploy host, and weaker tool calling at sizes that fit. |
| No assistant | Rejected: the MCP server would have no real client. |

## Consequences

Positive:

- No cost, and the provider is one file to replace.
- Tests never call a model, so the gate is deterministic and runs without a key.

Negative:

- **Data use.** On the free tier Google may use prompts and responses to improve its products.
  The assistant's prompts carry tool results: site, room and device names, readings and
  alarms. That is acceptable only because sentrel's data is synthetic; a real deployment would
  use a paid endpoint whose terms exclude that use.
- Free-tier rate limits are low; a question that hits them ends with `model_busy`.
- The real-model question set (`sentrel assistant eval`) has not been run yet, for want of a
  key, so answer quality against the real model is unmeasured. The gate proves the plumbing,
  not the answers.

## Revisit if

- Any real customer data reaches the assistant: switch to a paid endpoint first.
- Free-tier limits make the public demo unreliable.
- The eval's pass rate shows the model or the prompt needs changing.
