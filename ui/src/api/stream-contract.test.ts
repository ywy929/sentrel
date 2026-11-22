import { vi } from "vitest";
import contract from "./stream-contract.json";
import { ask } from "./stream";
import type { AssistantEvent, ServerErrorKind } from "./stream";
import { controlledStream, serve, sse } from "../testing";

// One sample of every event the server sends; stream-contract.json is written from the server's
// models by tests/test_stream_contract.py, so a field or kind changed there fails here.
const SAMPLES: Record<string, AssistantEvent> = {
  tool_start: { type: "tool_start", id: "1", name: "list_sites", arguments: { limit: 5 } },
  tool_end: { type: "tool_end", id: "1", ms: 12, isError: false, text: "2 sites" },
  text: { type: "text", delta: "Two sites." },
  done: { type: "done", inputTokens: 10, outputTokens: 2, toolCalls: 1 },
  error: { type: "error", kind: "failed", message: "m", retryAfter: 3 },
};

async function roundTrip(event: AssistantEvent) {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse(event));
  s.close();
  const out: AssistantEvent[] = [];
  for await (const e of ask([{ role: "user", text: "q" }], new AbortController().signal)) out.push(e);
  return out[0];
}

test("every_contract_event_has_a_sample_with_exactly_its_fields", () => {
  expect(Object.keys(SAMPLES).sort()).toEqual(Object.keys(contract.events).sort());
  for (const [type, fields] of Object.entries(contract.events)) {
    expect(Object.keys(SAMPLES[type]).sort(), type).toEqual([...fields].sort());
  }
});

test("stream_accepts_a_sample_of_every_contract_event", async () => {
  for (const event of Object.values(SAMPLES)) {
    expect(await roundTrip(event), event.type).toEqual(event);
  }
});

test("stream_keeps_every_contract_error_kind", async () => {
  for (const kind of contract.errorKinds) {
    const event = { type: "error", kind: kind as ServerErrorKind, message: "m", retryAfter: null } as const;
    expect(await roundTrip(event), kind).toEqual(event);
  }
});
