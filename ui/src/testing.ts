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
