import { getToken, handleUnauthorized } from "./auth";

// Written by hand to mirror src/sentrel/assistant/events.py (the stream is not in the OpenAPI schema).
export type ServerErrorKind = "model_busy" | "timeout" | "too_many_steps" | "no_answer" | "failed";
/** Failures that never come from the server's stream: refused before it opened, or broken in transit. */
export type ClientErrorKind = "off" | "busy" | "signed_out" | "unreadable" | "cut_off";
export type ErrorKind = ServerErrorKind | ClientErrorKind;

export type AssistantEvent =
  | { type: "tool_start"; id: string; name: string; arguments: Record<string, unknown> }
  | { type: "tool_end"; id: string; ms: number; isError: boolean; text: string }
  | { type: "text"; delta: string }
  | { type: "done"; inputTokens: number; outputTokens: number; toolCalls: number }
  | { type: "error"; kind: ErrorKind; message: string; retryAfter: number | null };

export type Message = { role: "user" | "assistant"; text: string };

const TYPES = new Set(["tool_start", "tool_end", "text", "done", "error"]);

const failure = (kind: ErrorKind, message: string, retryAfter: number | null = null): AssistantEvent => ({
  type: "error",
  kind,
  message,
  retryAfter,
});

function retryAfterSeconds(response: Response): number | null {
  const n = Number.parseInt(response.headers.get("Retry-After") ?? "", 10);
  return Number.isFinite(n) && n >= 0 ? n : null;
}

async function refusal(response: Response, token: string | null): Promise<AssistantEvent> {
  let code = "";
  try {
    code = (await response.json()).error.code ?? "";
  } catch {
    /* not an envelope */
  }
  if (response.status === 401 || code === "unauthenticated") handleUnauthorized(token);
  switch (code) {
    case "assistant_off":
      return failure("off", "The assistant is turned off.");
    case "assistant_rate_limited":
      return failure("busy", "Too many questions.", retryAfterSeconds(response));
    case "unauthenticated":
      return failure("signed_out", "Authentication required.");
    default:
      return failure("failed", `Request failed (${response.status}).`);
  }
}

function parseBlock(block: string): AssistantEvent | null | "bad" {
  const data = block
    .split("\n")
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.slice(5).replace(/^ /, ""))
    .join("\n");
  if (!data) return null;
  try {
    const event = JSON.parse(data);
    if (event && typeof event === "object" && TYPES.has(event.type)) return event as AssistantEvent;
  } catch {
    /* fall through */
  }
  return "bad";
}

/**
 * Asks the assistant. Yields the server's events; any other way the question can fail is yielded as a
 * final `error` event, so every sequence ends in exactly one `done` or `error` (unless aborted).
 */
export async function* ask(messages: Message[], signal: AbortSignal): AsyncGenerator<AssistantEvent> {
  const token = getToken();
  const headers = new Headers({ "Content-Type": "application/json", Accept: "text/event-stream" });
  if (token) headers.set("Authorization", `Bearer ${token}`);

  let response: Response;
  try {
    response = await fetch("/api/v1/assistant/ask", {
      method: "POST",
      headers,
      body: JSON.stringify({ messages }),
      signal,
    });
  } catch {
    if (!signal.aborted) yield failure("failed", "Could not reach the server.");
    return;
  }
  if (response.status !== 200 || !response.body) {
    yield await refusal(response, token);
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done }).replace(/\r\n/g, "\n");
      let at: number;
      while ((at = buffer.indexOf("\n\n")) >= 0) {
        const parsed = parseBlock(buffer.slice(0, at));
        buffer = buffer.slice(at + 2);
        if (parsed === "bad") {
          yield failure("unreadable", "Unreadable event.");
          return;
        }
        if (parsed === null) continue;
        yield parsed;
        if (parsed.type === "done" || parsed.type === "error") return;
      }
      if (done) break;
    }
    yield failure("cut_off", "The stream ended early.");
  } catch {
    if (!signal.aborted) yield failure("cut_off", "The stream broke.");
  } finally {
    reader.cancel().catch(() => {});
  }
}
