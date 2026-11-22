import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { Chat } from "./Chat";
import { DONE, controlledStream, envelope, serve, sse } from "./testing";

function streams(...list: ReturnType<typeof controlledStream>[]) {
  const fn = serve(...list);
  vi.stubGlobal("fetch", fn);
  return fn;
}
const send = async (user: ReturnType<typeof userEvent.setup>, q: string) => {
  await user.type(screen.getByLabelText("Question"), q);
  await user.click(screen.getByRole("button", { name: "Ask" }));
};

test("chat_stop_keeps_partial", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  streams(s);
  render(<Chat />);
  await send(user, "hello");
  s.push(sse({ type: "text", delta: "half an ans" }));
  expect(await screen.findByText("half an ans")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Stop" }));
  s.push(sse({ type: "text", delta: "LATE" }));
  expect(screen.getByText("half an ans")).toBeInTheDocument();
  expect(screen.getByText("Stopped.")).toBeInTheDocument();
  expect(screen.queryByText(/LATE/)).toBeNull();
  expect(screen.getByRole("button", { name: "Ask" })).toBeInTheDocument();
});

test("chat_retry_only_on_newest", async () => {
  const user = userEvent.setup();
  const a = controlledStream();
  const b = controlledStream();
  const c = controlledStream();
  const fetchMock = streams(a, b, c);
  render(<Chat />);
  await send(user, "first");
  a.push(sse({ type: "error", kind: "timeout", message: "m", retryAfter: null }));
  await screen.findByRole("button", { name: "Retry" });
  await send(user, "second");
  b.push(sse({ type: "error", kind: "no_answer", message: "m", retryAfter: null }));
  await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
  expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);

  await user.click(screen.getByRole("button", { name: "Retry" }));
  c.push(sse({ type: "text", delta: "ok" }) + sse(DONE));
  expect(await screen.findByText("ok")).toBeInTheDocument();
  // retried the newest question, replacing the failed turn; thread holds no failed turns so only it is sent
  const body = JSON.parse((fetchMock.mock.calls[2] as unknown as [string, RequestInit])[1].body as string);
  expect(body.messages).toEqual([{ role: "user", text: "second" }]);
  expect(screen.getAllByText("second")).toHaveLength(1);
});

test("chat_hourly_limit_names_minutes_not_the_model", async () => {
  const user = userEvent.setup();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(envelope("assistant_rate_limited", "m")), { status: 429, headers: { "Retry-After": "3412" } })),
  );
  render(<Chat />);
  await send(user, "q");
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("You've reached the hourly question limit; try again in about 57 minutes.");
  expect(alert.textContent).not.toMatch(/model/);
});

test("chat_model_busy_names_seconds", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  streams(s);
  render(<Chat />);
  await send(user, "q");
  s.push(sse({ type: "error", kind: "model_busy", message: "m", retryAfter: 30 }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The assistant's model is busy or unavailable; try again in 30 s.",
  );
});

test("chat_failed_shows_the_server_sentence", async () => {
  const user = userEvent.setup();
  const a = controlledStream();
  const b = controlledStream();
  streams(a, b);
  render(<Chat />);
  await send(user, "one");
  a.push(sse({ type: "error", kind: "failed", message: "The assistant lost access to its tools; try again.", retryAfter: null }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("The assistant lost access to its tools; try again."));
  await send(user, "two");
  b.push(sse({ type: "error", kind: "failed", message: "Something went wrong while answering; try again.", retryAfter: null }));
  await waitFor(() => expect(screen.getAllByRole("alert")[1]).toHaveTextContent("Something went wrong while answering; try again."));
});

test("chat_refusals_before_the_stream_name_their_cause", async () => {
  const user = userEvent.setup();
  const replies = [
    new Response(JSON.stringify(envelope("forbidden", "Missing permission: one of x")), { status: 403 }),
    new Response(JSON.stringify(envelope("tenant_required", "m")), { status: 400 }),
  ];
  vi.stubGlobal("fetch", vi.fn(async () => replies.shift()!));
  render(<Chat />);
  await send(user, "one");
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent("You don't have access to the data the assistant reads here."),
  );
  await send(user, "two");
  await waitFor(() =>
    expect(screen.getAllByRole("alert")[1]).toHaveTextContent("Choose a tenant before asking the assistant."),
  );
  expect(screen.queryByText(/Missing permission/)).toBeNull();
});

test("chat_model_busy_without_retry_after_has_no_number", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  streams(s);
  render(<Chat />);
  await send(user, "q");
  s.push(sse({ type: "error", kind: "model_busy", message: "m", retryAfter: null }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("The assistant's model is busy or unavailable; try again shortly.");
  expect(alert.textContent).not.toMatch(/\d/);
});

test("late_events_after_site_switch_dropped", async () => {
  const user = userEvent.setup();
  const old = controlledStream();
  streams(old);
  const { rerender } = render(<Chat key="s1" />);
  await send(user, "about s1");
  old.push(sse({ type: "text", delta: "partial" }));
  expect(await screen.findByText("partial")).toBeInTheDocument();

  rerender(<Chat key="s2" />);
  old.push(sse({ type: "text", delta: "STALE" }) + sse(DONE));
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByText(/STALE|partial|about s1/)).toBeNull();
});

test("chat_aborts_in_flight_stream_on_unmount", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  const fetchMock = streams(s);
  const { unmount } = render(<Chat />);
  await send(user, "q");
  const signal = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].signal!;
  expect(signal.aborted).toBe(false);
  unmount();
  expect(signal.aborted).toBe(true);
});

test("late_events_from_a_stopped_stream_do_not_reach_the_next_turn", async () => {
  const user = userEvent.setup();
  const first = controlledStream();
  const second = controlledStream();
  streams(first, second);
  render(<Chat />);
  await send(user, "one");
  await user.click(await screen.findByRole("button", { name: "Stop" }));
  await send(user, "two");
  first.push(sse({ type: "text", delta: "STALE" }) + sse(DONE));
  second.push(sse({ type: "text", delta: "fresh" }));
  expect(await screen.findByText("fresh")).toBeInTheDocument();
  expect(screen.queryByText(/STALE/)).toBeNull();
  expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
});

test("chat_stop_aborts_the_request", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  const fetchMock = streams(s);
  render(<Chat />);
  await send(user, "q");
  await user.click(await screen.findByRole("button", { name: "Stop" }));
  expect((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].signal!.aborted).toBe(true);
});

test("unfinished_tool_calls_say_did_not_finish_after_stop_and_after_errors", async () => {
  const user = userEvent.setup();
  const a = controlledStream();
  const b = controlledStream();
  streams(a, b);
  render(<Chat />);
  await send(user, "one");
  a.push(sse({ type: "tool_start", id: "1", name: "slow_tool", arguments: {} }));
  expect(await screen.findByText(/running…/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Stop" }));
  expect(screen.getByText(/did not finish/)).toBeInTheDocument();
  expect(screen.queryByText(/running…/)).toBeNull();

  await send(user, "two");
  b.push(sse({ type: "tool_start", id: "2", name: "other_tool", arguments: {} }));
  b.close(); // cut off
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  expect(screen.getAllByText(/did not finish/)).toHaveLength(2);
  expect(screen.queryByText(/running…/)).toBeNull();
});

test("chat_enter_sends_shift_enter_adds_newline", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  const fetchMock = streams(s);
  render(<Chat />);
  const box = screen.getByLabelText("Question") as HTMLTextAreaElement;
  await user.type(box, "line one{Shift>}{Enter}{/Shift}line two");
  expect(box.value).toBe("line one\nline two");
  expect(fetchMock).not.toHaveBeenCalled();
  await user.type(box, "{Enter}");
  expect(fetchMock).toHaveBeenCalledTimes(1);
  const body = JSON.parse((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].body as string);
  expect(body.messages).toEqual([{ role: "user", text: "line one\nline two" }]);
  expect(box.value).toBe("");
});

test("chat_enter_while_streaming_does_not_send", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  const fetchMock = streams(s);
  render(<Chat />);
  await send(user, "q");
  const box = screen.getByLabelText("Question") as HTMLTextAreaElement;
  await user.type(box, "more{Enter}");
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(box.value).toBe("more\n");
});

test("the_answer_region_is_busy_while_streaming", async () => {
  const user = userEvent.setup();
  const s = controlledStream();
  streams(s);
  const { container } = render(<Chat />);
  await send(user, "q");
  s.push(sse({ type: "text", delta: "part" }));
  await screen.findByText("part");
  const region = container.querySelector(".answer")!;
  expect(region).toHaveAttribute("aria-live", "polite");
  expect(region).toHaveAttribute("aria-busy", "true");
  s.push(sse({ type: "text", delta: " done" }) + sse(DONE));
  await waitFor(() => expect(region).toHaveAttribute("aria-busy", "false"));
  expect(region).toHaveTextContent("part done");
});
