import { vi } from "vitest";

type Reply = { status?: number; body: unknown } | ((init?: RequestInit) => { status?: number; body: unknown });

/** Stubs fetch; routes are keyed "METHOD /path" (query string ignored). Returns the mock for call inspection. */
export function mockFetch(routes: Record<string, Reply>) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const key = `${init?.method ?? "GET"} ${url.pathname}`;
    const route = routes[key];
    if (!route) throw new Error(`unmocked fetch: ${key}`);
    const reply = typeof route === "function" ? route(init) : route;
    return new Response(JSON.stringify(reply.body), {
      status: reply.status ?? 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

export const envelope = (code: string, message: string, details: unknown = null) => ({
  error: { code, message, details },
});

/** A promise you resolve by hand, for ordering responses. */
export function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

export const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const enc = new TextEncoder();

/** A streaming response whose chunks you push by hand. */
export function controlledStream(status = 200) {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  let cancelled = false;
  const body = new ReadableStream<Uint8Array>({
    start: (c) => (controller = c),
    cancel: () => {
      cancelled = true;
    },
  });
  return {
    get cancelled() {
      return cancelled;
    },
    /** Like a real fetch: aborting the signal errors the body. */
    bind: (signal?: AbortSignal | null) =>
      signal?.addEventListener("abort", () => {
        try {
          controller.error(new DOMException("aborted", "AbortError"));
        } catch {
          /* already closed */
        }
      }),
    response: new Response(body, { status, headers: { "Content-Type": "text/event-stream" } }),
    /** Silently ignored once the body has been aborted or closed, like a dead socket. */
    push: (chunk: string | Uint8Array) => {
      try {
        controller.enqueue(typeof chunk === "string" ? enc.encode(chunk) : chunk);
      } catch {
        /* errored or closed */
      }
    },
    close: () => {
      try {
        controller.close();
      } catch {
        /* errored */
      }
    },
  };
}

export const sse = (event: object) => `data: ${JSON.stringify(event)}\n\n`;
export const DONE = { type: "done", inputTokens: 1, outputTokens: 1, toolCalls: 0 };

/** A fetch stub that serves these streams in order and honours the request's abort signal. */
export function serve(...list: ReturnType<typeof controlledStream>[]) {
  return vi.fn(async (_url: unknown, init?: RequestInit) => {
    const s = list.shift()!;
    s.bind(init?.signal);
    return s.response;
  });
}
