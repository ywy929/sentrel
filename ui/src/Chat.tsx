import { useEffect, useReducer, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";
import { ask } from "./api/stream";
import { Answer } from "./Answer";
import { errorCopy, historyFor, reducer } from "./chat/thread";
import type { Turn } from "./chat/thread";
import { ToolTrace } from "./ToolTrace";

/** The assistant chat. State lives here, so remounting it (a site switch) clears the thread. */
export function Chat() {
  const [turns, dispatch] = useReducer(reducer, []);
  const [draft, setDraft] = useState("");
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const nextId = useRef(1);

  useEffect(
    () => () => {
      generation.current++;
      controller.current?.abort();
    },
    [],
  );

  const streaming = turns.length > 0 && turns[turns.length - 1].status === "streaming";

  async function start(question: string, base: Turn[]) {
    const mine = ++generation.current;
    controller.current?.abort();
    const abort = new AbortController();
    controller.current = abort;
    dispatch({ type: "ask", id: nextId.current++, question });
    for await (const event of ask(historyFor(base, question), abort.signal)) {
      if (mine !== generation.current) return;
      dispatch({ type: "event", event });
    }
  }

  function submit(e?: FormEvent) {
    e?.preventDefault();
    const question = draft.trim();
    if (!question || streaming) return;
    setDraft("");
    void start(question, turns);
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || streaming) return;
    e.preventDefault();
    submit();
  }

  function stop() {
    generation.current++;
    controller.current?.abort();
    dispatch({ type: "stop" });
  }

  function retry(turn: Turn) {
    const base = turns.slice(0, -1);
    dispatch({ type: "drop_last" });
    void start(turn.question, base);
  }

  return (
    <section className="chat" aria-label="Assistant">
      <div className="thread">
        {turns.map((turn, i) => (
          <article key={turn.id}>
            <p className="question">{turn.question}</p>
            {turn.tools.map((call) => (
              <ToolTrace key={call.id} call={call} />
            ))}
            {turn.answer && <Answer text={turn.answer} />}
            {turn.status === "stopped" && <p className="note">Stopped.</p>}
            {turn.status === "error" && turn.error && (
              <p role="alert">
                {errorCopy(turn.error.kind, turn.error.retryAfter, turn.error.message)}{" "}
                {i === turns.length - 1 && (
                  <button type="button" onClick={() => retry(turn)}>
                    Retry
                  </button>
                )}
              </p>
            )}
          </article>
        ))}
      </div>
      <form className="composer" onSubmit={submit}>
        <textarea
          aria-label="Question"
          value={draft}
          maxLength={4000}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
        />
        {streaming ? (
          <button type="button" onClick={stop}>
            Stop
          </button>
        ) : (
          <button type="submit" disabled={!draft.trim()}>
            Ask
          </button>
        )}
      </form>
    </section>
  );
}
