// Dev-only: mounts each screen state from fixtures with fetch stubbed, at /app/preview.html#<state>.
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "../App";
import type { ErrorKind } from "../api/stream";
import "../styles.css";
import * as F from "./fixtures";

type Route = (init?: RequestInit) => Response | Promise<Response>;
type Step = object | string;

const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));
const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const envelope = (code: string, message: string, details: unknown = null) => ({ error: { code, message, details } });
const never = () => new Promise<Response>(() => {});

/** An event stream that sends these steps a beat apart, then closes (or stays open), and honours abort. */
function events(steps: Step[], init?: RequestInit, hold = false): Response {
  const enc = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    async start(c) {
      init?.signal?.addEventListener("abort", () => {
        try {
          c.error(new DOMException("aborted", "AbortError"));
        } catch {
          /* closed */
        }
      });
      for (const step of steps) {
        await wait(40);
        try {
          c.enqueue(enc.encode(typeof step === "string" ? step : `data: ${JSON.stringify(step)}\n\n`));
        } catch {
          return;
        }
      }
      if (!hold) c.close();
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

const DONE = { type: "done", inputTokens: 1, outputTokens: 1, toolCalls: 2 };
const STATUS_PATH = `GET /api/v1/sites/${F.SITE_ID}/status`;
const overview = { type: "tool_start", id: "t1", name: "site_overview", arguments: { siteId: F.SITE_ID } };
const overviewEnd = { type: "tool_end", id: "t1", ms: 184, isError: false, text: F.TOOL_RESULT_OVERVIEW };
const alarms = { type: "tool_start", id: "t2", name: "list_alarms", arguments: { siteId: F.SITE_ID, state: "open" } };
const alarmsEnd = { type: "tool_end", id: "t2", ms: 97, isError: false, text: F.TOOL_RESULT_ALARMS };
const words = (text: string) => text.match(/\S+\s*/g)!.map((delta) => ({ type: "text", delta }));
const serverError = (kind: string, message = "m", retryAfter: number | null = null) => ({
  type: "error",
  kind,
  message,
  retryAfter,
});

const ERRORS: Record<ErrorKind, Route> = {
  model_busy: (init) => events([overview, serverError("model_busy", "m", 30)], init),
  timeout: (init) => events([overview, overviewEnd, alarms, serverError("timeout")], init),
  too_many_steps: (init) => events([overview, overviewEnd, serverError("too_many_steps")], init),
  no_answer: (init) => events([overview, overviewEnd, serverError("no_answer")], init),
  failed: (init) => events([serverError("failed", "The assistant lost access to its tools; try again.")], init),
  off: () => json(envelope("assistant_off", "m"), 503),
  rate_limited: () => json(envelope("assistant_rate_limited", "m"), 429, { "Retry-After": "3412" }),
  no_access: () => json(envelope("forbidden", "m"), 403),
  no_tenant: () => json(envelope("tenant_required", "m"), 400),
  signed_out: () => {
    // a newer session has replaced the token, so this late 401 shows its sentence without signing out
    sessionStorage.setItem("sentrel.token", "preview-newer");
    return json(envelope("unauthenticated", "m"), 401);
  },
  unreadable: (init) => events(["data: {not json\n\n"], init),
  cut_off: (init) => events([overview, overviewEnd, ...words("The Kestrel Yard gateway has been")], init),
};

type State = {
  signedIn?: boolean;
  routes: Record<string, Route>;
  drive?: () => Promise<void>;
};

const sites = (list = F.SITES.slice(0, 1)) => () => json({ items: list, nextCursor: null });
const status = (body: unknown) => () => json(body);
const workspace = (statusRoute: Route = status(F.STATUS.populated), ask?: Route): Record<string, Route> => ({
  "GET /api/v1/sites": sites(),
  [STATUS_PATH]: statusRoute,
  ...(ask ? { "POST /api/v1/assistant/ask": ask } : {}),
});

async function find<T extends Element>(selector: string, text?: string): Promise<T> {
  for (let i = 0; i < 200; i++) {
    const hit = Array.from(document.querySelectorAll<T>(selector)).find((el) => !text || el.textContent?.trim() === text);
    if (hit) return hit;
    await wait(25);
  }
  throw new Error(`preview: ${selector} ${text ?? ""} never appeared`);
}

function fill(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

async function signInForm() {
  fill(await find<HTMLInputElement>('input[type="email"]'), "ops@kestrel-cold.example");
  fill(await find<HTMLInputElement>('input[type="password"]'), "not-a-real-password");
  (await find<HTMLButtonElement>("button", "Sign in")).click();
}

async function askQuestion(question = "Which devices are silent, and what alarms are open?") {
  fill(await find<HTMLTextAreaElement>('textarea[aria-label="Question"]'), question);
  await wait(30);
  (await find<HTMLButtonElement>("button", "Ask")).click();
}

/** Waits for the turn to end: Stop shows while streaming, Ask once it is over. */
async function settled() {
  await find("button", "Stop");
  await find("button", "Ask");
}

const STATES: Record<string, State> = {
  signin: { signedIn: false, routes: {} },
  "signin-tenant": {
    signedIn: false,
    routes: {
      "POST /api/v1/auth/login": () =>
        json(envelope("tenant_required", "Choose a tenant", { tenants: ["kestrel-cold", "larkfield-foods"] }), 400),
    },
    drive: signInForm,
  },
  "signin-error": {
    signedIn: false,
    routes: { "POST /api/v1/auth/login": () => json(envelope("unauthenticated", "Invalid credentials"), 401) },
    drive: signInForm,
  },
  "sites-one": { routes: workspace() },
  "sites-several": { routes: { "GET /api/v1/sites": sites(F.SITES) } },
  "status-loading": { routes: workspace(never) },
  "status-empty": { routes: workspace(status(F.STATUS.empty)) },
  "status-populated": { routes: workspace() },
  "status-truncated": { routes: workspace(status(F.STATUS.truncated)) },
  "status-error": {
    routes: workspace(() => json(envelope("internal_error", "The server could not load this site's status."), 500)),
  },
  "status-long": { routes: workspace(status(F.STATUS.long)) },
  "chat-empty": { routes: workspace() },
  "chat-streaming": {
    routes: workspace(undefined, (init) =>
      events([overview, overviewEnd, alarms, ...words("The Kestrel Yard gateway is quiet, so the room sensors behind it")], init, true),
    ),
    drive: () => askQuestion(),
  },
  "chat-answered": {
    routes: workspace(undefined, (init) => events([overview, overviewEnd, alarms, alarmsEnd, ...words(F.ANSWER), DONE], init)),
    drive: async () => {
      await askQuestion();
      await settled();
      (await find<HTMLElement>(".tool summary")).click();
      // a draft in the composer, so the Ask button shows enabled
      fill(await find<HTMLTextAreaElement>('textarea[aria-label="Question"]'), "Show Freezer 3 over the last day");
    },
  },
  "chat-stopped": {
    routes: workspace(undefined, (init) => events([overview, ...words("The Kestrel Yard gateway is quiet, so")], init, true)),
    drive: async () => {
      await askQuestion();
      await find(".answer p");
      await wait(400);
      (await find<HTMLButtonElement>("button", "Stop")).click();
    },
  },
  "chat-long": {
    routes: workspace(status(F.STATUS.long), (init) =>
      events(
        [
          { type: "tool_start", id: "t1", name: "reading_history", arguments: F.HISTORY_ARGUMENTS },
          { type: "tool_end", id: "t1", ms: 1532, isError: false, text: F.HISTORY_RESULT },
          { type: "tool_start", id: "t2", name: "find_devices", arguments: { siteId: F.SITES[1].id } },
          { type: "tool_end", id: "t2", ms: 212, isError: false, text: F.LONG_TOOL_RESULT },
          { type: "tool_start", id: "t3", name: "get_device", arguments: { deviceId: "00000000-0000-4000-8000-000000000000" } },
          { type: "tool_end", id: "t3", ms: 41, isError: true, text: F.NOT_FOUND },
          ...words("The room sensor held between −21.4 and 9.4 °C. <script>alert(1)</script> مرحبا بالعالم " + "x".repeat(120)),
          DONE,
        ],
        init,
      ),
    ),
    drive: async () => {
      await askQuestion("A".repeat(60) + " " + "<i>question with markup</i> and a long tail ".repeat(4));
      await settled();
      (await find<HTMLElement>(".tool:nth-child(2) summary")).click();
    },
  },
  ...Object.fromEntries(
    (Object.keys(ERRORS) as ErrorKind[]).map((kind) => [
      `chat-error-${kind}`,
      {
        routes: workspace(undefined, ERRORS[kind]),
        drive: async () => {
          await askQuestion();
          await find(".chat-error");
        },
      },
    ]),
  ),
};

function index() {
  const root = document.getElementById("root")!;
  const list = document.createElement("ul");
  for (const name of Object.keys(STATES)) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = `#${name}`;
    link.textContent = name;
    item.append(link);
    list.append(item);
  }
  root.append(list);
}

window.addEventListener("hashchange", () => location.reload());

const state = STATES[location.hash.slice(1)];
sessionStorage.clear();
if (!state) {
  index();
} else {
  if (state.signedIn !== false) sessionStorage.setItem("sentrel.token", "preview");
  window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), location.href);
    const route = state.routes[`${init?.method ?? "GET"} ${url.pathname}`];
    return route ? route(init) : json(envelope("not_found", "No preview route"), 404);
  };
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
  // A screenshot script waits for this flag, so it captures the finished state.
  void find(".topbar, .signin")
    .then(() => state.drive?.())
    .then(() => {
      // on a narrow screen the chat sits below the tables; bring it into view for chat states
      if (location.hash.startsWith("#chat-")) document.querySelector(".chat")?.scrollIntoView({ block: "end" });
    })
    .then(() => wait(300))
    .then(() => document.documentElement.setAttribute("data-preview-ready", ""));
}
