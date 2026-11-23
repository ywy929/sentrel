import type { ToolCall } from "./chat/thread";

/** One tool call, raw: name, arguments, duration and result text; collapsed until opened. */
export function ToolTrace({ call }: { call: ToolCall }) {
  const state = call.finished ? (call.isError ? "error" : "done") : call.abandoned ? "abandoned" : "running";
  return (
    <details className={`tool tool-${state}`}>
      <summary>
        <span className="tool-glyph" aria-hidden="true" />
        <code className="tool-name">{call.name}</code>{" "}
        <span className="tool-time">
          {call.finished ? `${call.ms} ms` : call.abandoned ? "did not finish" : "running…"}
        </span>
        {call.isError && <strong className="badge badge-error">error</strong>}
      </summary>
      <div className="tool-body">
        <span className="tool-label">Arguments</span>
        <pre>{JSON.stringify(call.arguments, null, 2)}</pre>
        {call.finished && (
          <>
            <span className="tool-label">Result</span>
            <pre>{call.text}</pre>
          </>
        )}
      </div>
    </details>
  );
}
