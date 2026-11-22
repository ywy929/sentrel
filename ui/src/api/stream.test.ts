import { vi } from "vitest";
import { ask } from "./stream";
import type { AssistantEvent } from "./stream";
import { DONE, controlledStream, envelope, serve, sse } from "../testing";

async function collect(signal = new AbortController().signal) {
  const out: AssistantEvent[] = [];
  for await (const e of ask([{ role: "user", text: "hi" }], signal)) out.push(e);
  return out;
}

test("stream_parses_event_split_across_chunks", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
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
  const fetchMock = serve(s);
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
  vi.stubGlobal("fetch", serve(s));
  s.push("data: {not json\n\n");
  s.close();
  expect(await collect()).toEqual([expect.objectContaining({ type: "error", kind: "unreadable" })]);
});

test("stream_closed_without_terminal_is_cut_off", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse({ type: "text", delta: "partial" }));
  s.close();
  const events = await collect();
  expect(events.map((e) => e.type)).toEqual(["text", "error"]);
  expect(events[1]).toMatchObject({ kind: "cut_off" });
});

test("stream_maps_envelope_codes_to_client_kinds", async () => {
  const reply = (status: number, code: string, headers: Record<string, string> = {}) =>
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(envelope(code, "m")), { status, headers })),
    );

  reply(503, "assistant_off");
  expect(await collect()).toEqual([expect.objectContaining({ kind: "off" })]);

  reply(429, "assistant_rate_limited", { "Retry-After": "42" });
  expect(await collect()).toEqual([expect.objectContaining({ kind: "rate_limited", retryAfter: 42 })]);

  reply(403, "forbidden");
  expect(await collect()).toEqual([expect.objectContaining({ kind: "no_access" })]);

  reply(400, "tenant_required");
  expect(await collect()).toEqual([expect.objectContaining({ kind: "no_tenant" })]);

  reply(500, "internal_error");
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

test("stream_crlf_separators", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse({ type: "text", delta: "a" }).replace(/\n/g, "\r\n") + sse(DONE).replace(/\n/g, "\r\n"));
  s.close();
  expect((await collect()).map((e) => e.type)).toEqual(["text", "done"]);
});

test("stream_crlf_split_between_cr_and_lf_across_chunks", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  const crlf = (x: string) => x.replace(/\n/g, "\r\n");
  const text = crlf(sse({ type: "text", delta: "a" }));
  s.push(text.slice(0, -1)); // ends with "\r"
  s.push("\n" + crlf(sse(DONE)));
  s.close();
  expect((await collect()).map((e) => e.type)).toEqual(["text", "done"]);
});

test("stream_lf_split_between_two_newlines_across_chunks", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  const text = sse({ type: "text", delta: "a" });
  s.push(text.slice(0, -1));
  s.push("\n" + sse(DONE));
  s.close();
  expect((await collect()).map((e) => e.type)).toEqual(["text", "done"]);
});

test("stream_data_line_without_a_space_parses", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(`data:${JSON.stringify(DONE)}\n\n`);
  s.close();
  expect((await collect()).map((e) => e.type)).toEqual(["done"]);
});

test("stream_trailing_partial_event_at_eof_is_cut_off", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse({ type: "text", delta: "a" }) + sse(DONE).slice(0, -2)); // last event lacks its blank line
  s.close();
  const events = await collect();
  expect(events.map((e) => e.type)).toEqual(["text", "error"]);
  expect(events[1]).toMatchObject({ kind: "cut_off" });
});

test("stream_unknown_event_type_is_ignored", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse({ type: "progress", pct: 5 }) + sse({ type: "text", delta: "a" }) + sse(DONE));
  s.close();
  expect((await collect()).map((e) => e.type)).toEqual(["text", "done"]);
});

test("stream_malformed_known_event_is_unreadable", async () => {
  for (const bad of [
    { type: "text" },
    { type: "tool_start", id: "1", name: "x" },
    { type: "tool_end", id: "1", ms: "7", isError: false, text: "" },
    { type: "done", inputTokens: 1 },
    { type: "error", message: "m" },
  ]) {
    const s = controlledStream();
    vi.stubGlobal("fetch", serve(s));
    s.push(sse(bad));
    s.close();
    expect(await collect(), JSON.stringify(bad)).toEqual([expect.objectContaining({ kind: "unreadable" })]);
  }
});

test("stream_unknown_error_kind_becomes_failed", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse({ type: "error", kind: "brand_new", message: "m", retryAfter: null }));
  s.close();
  expect(await collect()).toEqual([expect.objectContaining({ type: "error", kind: "failed", retryAfter: null })]);
});

test("stream_abort_ends_quietly_with_no_event", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  const abort = new AbortController();
  const got: AssistantEvent[] = [];
  const run = (async () => {
    for await (const e of ask([{ role: "user", text: "hi" }], abort.signal)) got.push(e);
  })();
  s.push(sse({ type: "text", delta: "a" }));
  await vi.waitFor(() => expect(got).toHaveLength(1));
  abort.abort();
  await run;
  expect(got.map((e) => e.type)).toEqual(["text"]);
});

test("stream_consumer_stopping_cancels_the_reader", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse({ type: "text", delta: "a" }));
  for await (const _e of ask([{ role: "user", text: "hi" }], new AbortController().signal)) break;
  expect(s.cancelled).toBe(true);
});

test("stream_terminal_event_cancels_the_reader", async () => {
  const s = controlledStream();
  vi.stubGlobal("fetch", serve(s));
  s.push(sse(DONE));
  await collect();
  expect(s.cancelled).toBe(true);
});
