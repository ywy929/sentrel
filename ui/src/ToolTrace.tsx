import type { ToolCall } from "./chat/thread";

/** One tool call, raw: name, arguments, duration and result text; collapsed until opened. */
export function ToolTrace({ call }: { call: ToolCall }) {
  return (
    <details className="tool">
      <summary>
        <code>{call.name}</code>
        {call.finished ? ` ${call.ms} ms` : call.abandoned ? " did not finish" : " running…"}
        {call.isError && <strong className="badge"> error</strong>}
      </summary>
      <pre>{JSON.stringify(call.arguments, null, 2)}</pre>
      {call.finished && <pre>{call.text}</pre>}
    </details>
  );
}
