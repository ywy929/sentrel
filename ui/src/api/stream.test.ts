import { vi } from "vitest";
import { ask } from "./stream";
import type { AssistantEvent } from "./stream";
import { DONE, controlledStream, envelope, sse } from "../testing";

async function collect(signal = new AbortController().signal) {
  const out: AssistantEvent[] = [];
  for await (const e of ask([{ role: "user", text: "hi" }], signal)) out.push(e);
  return out;
}

test("stream_parses_event_split_across_chunks", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", vi.fn(async () => s.response));
  const bytes = new TextEncoder().encode(sse({ type: "text", delta: "héllo" }) + sse(DONE));
  const run = collect();
  // cut inside the two-byte "é" and inside the first event
  const cut = bytes.indexOf(0xc3) + 1;
  s.push(bytes.slice(0, cut));
  s.push(bytes.slice(cut));
  s.close();
  const events = await run;
  expect(events.map((e) => e.type)).toEqual(["text", "done"]);
  expect(events[0]).toMatchObject({ delta: "héllo" });
});

test("stream_sends_bearer_and_body", async () => {
  sessionStorage.setItem("sentrel.token", "tok");
  const s = controlledStream();
  const fetchMock = vi.fn(async () => s.response);
  vi.stubGlobal("fetch", fetchMock);
  s.push(sse(DONE));
  s.close();
  await collect();
  const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
  expect(url).toBe("/api/v1/assistant/ask");
  expect(init.method).toBe("POST");
  expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
  expect(new Headers(init.headers).get("Accept")).toBe("text/event-stream");
  expect(JSON.parse(init.body as string)).toEqual({ messages: [{ role: "user", text: "hi" }] });
});

test("stream_malformed_line_is_unreadable", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", vi.fn(async () => s.response));
  s.push("data: {not json\n\n");
  s.close();
  expect(await collect()).toEqual([expect.objectContaining({ type: "error", kind: "unreadable" })]);
});

test("stream_closed_without_terminal_is_cut_off", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", vi.fn(async () => s.response));
  s.push(sse({ type: "text", delta: "partial" }));
  s.close();
  const events = await collect();
  expect(events.map((e) => e.type)).toEqual(["text", "error"]);
  expect(events[1]).toMatchObject({ kind: "cut_off" });
});

test("stream_maps_envelope_codes_off_busy_signed_out", async () => {
  const reply = (status: number, code: string, headers: Record<string, string> = {}) =>
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(envelope(code, "m")), { status, headers })),
    );

  reply(503, "assistant_off");
  expect(await collect()).toEqual([expect.objectContaining({ kind: "off" })]);

  reply(429, "assistant_rate_limited", { "Retry-After": "42" });
  expect(await collect()).toEqual([expect.objectContaining({ kind: "busy", retryAfter: 42 })]);

  reply(403, "forbidden");
  expect(await collect()).toEqual([expect.objectContaining({ kind: "failed" })]);

  sessionStorage.setItem("sentrel.token", "tok");
  reply(401, "unauthenticated");
  expect(await collect()).toEqual([expect.objectContaining({ kind: "signed_out" })]);
  expect(sessionStorage.getItem("sentrel.token")).toBeNull();
});

test("stream_late_401_for_an_old_token_does_not_sign_out_a_newer_session", async () => {
  sessionStorage.setItem("sentrel.token", "old");
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      sessionStorage.setItem("sentrel.token", "new");
      return new Response(JSON.stringify(envelope("unauthenticated", "m")), { status: 401 });
    }),
  );
  await collect();
  expect(sessionStorage.getItem("sentrel.token")).toBe("new");
});
