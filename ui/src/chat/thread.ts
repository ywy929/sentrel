import type { AssistantEvent, ErrorKind, Message } from "../api/stream";

export type ToolCall = {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
  finished: boolean;
  /** the turn ended while this call had no result */
  abandoned?: boolean;
  ms?: number;
  isError?: boolean;
  text?: string;
};

export type Turn = {
  id: number;
  question: string;
  tools: ToolCall[];
  answer: string;
  status: "streaming" | "done" | "error" | "stopped";
  error?: { kind: ErrorKind; retryAfter: number | null };
};

export type Action =
  | { type: "ask"; id: number; question: string }
  | { type: "event"; event: AssistantEvent }
  | { type: "stop" }
  | { type: "drop_last" };

/** Events and stop only ever touch the newest turn, and only while it is streaming. */
export function reducer(turns: Turn[], action: Action): Turn[] {
  if (action.type === "ask") {
    return [...turns, { id: action.id, question: action.question, tools: [], answer: "", status: "streaming" }];
  }
  if (action.type === "drop_last") return turns.slice(0, -1);
  const last = turns[turns.length - 1];
  if (!last || last.status !== "streaming") return turns;
  return [...turns.slice(0, -1), applyToTurn(last, action)];
}

const abandon = (turn: Turn): ToolCall[] => turn.tools.map((t) => (t.finished ? t : { ...t, abandoned: true }));

function applyToTurn(turn: Turn, action: Action): Turn {
  if (action.type === "stop") return { ...turn, status: "stopped", tools: abandon(turn) };
  if (action.type !== "event") return turn;
  const e = action.event;
  switch (e.type) {
    case "tool_start":
      return { ...turn, tools: [...turn.tools, { id: e.id, name: e.name, arguments: e.arguments, finished: false }] };
    case "tool_end":
      return {
        ...turn,
        tools: turn.tools.map((t) =>
          t.id === e.id ? { ...t, finished: true, ms: e.ms, isError: e.isError, text: e.text } : t,
        ),
      };
    case "text":
      return { ...turn, answer: turn.answer + e.delta };
    case "done":
      return { ...turn, status: "done", tools: abandon(turn) };
    case "error":
      return { ...turn, status: "error", tools: abandon(turn), error: { kind: e.kind, retryAfter: e.retryAfter } };
  }
}

export const MAX_MESSAGES = 20;
export const MAX_CHARS = 4000;

/** The request thread: finished turns that gave an answer, then the new question; capped like the server. */
export function historyFor(turns: Turn[], question: string): Message[] {
  const messages: Message[] = [];
  for (const t of turns) {
    if (t.status !== "done" || !t.answer.trim()) continue;
    messages.push({ role: "user", text: t.question.slice(0, MAX_CHARS) });
    messages.push({ role: "assistant", text: t.answer.slice(0, MAX_CHARS) });
  }
  messages.push({ role: "user", text: question.slice(0, MAX_CHARS) });
  const newest = messages.slice(-MAX_MESSAGES);
  while (newest[0].role === "assistant") newest.shift();
  return newest;
}

export function errorCopy(kind: ErrorKind, retryAfter: number | null): string {
  switch (kind) {
    case "model_busy":
    case "busy":
      return `The assistant's model is busy or unavailable; try again${retryAfter === null ? " shortly" : ` in ${retryAfter} s`}.`;
    case "off":
      return "The assistant is turned off.";
    case "timeout":
      return "The question took too long and was stopped.";
    case "too_many_steps":
      return "The assistant needed too many tool calls to answer this question.";
    case "no_answer":
      return "The assistant did not produce an answer.";
    case "cut_off":
      return "The connection ended before the answer finished.";
    case "unreadable":
      return "The assistant's reply could not be read.";
    case "failed":
    case "signed_out":
      return "The assistant could not answer this question.";
  }
}
