import { historyFor, reducer } from "./thread";
import type { Turn } from "./thread";

const turn = (over: Partial<Turn> & { id: number }): Turn => ({
  question: `q${over.id}`,
  tools: [],
  answer: `a${over.id}`,
  status: "done",
  ...over,
});

test("thread_tool_start_end_pairs_by_id", () => {
  let t = reducer([], { type: "ask", id: 1, question: "q" });
  t = reducer(t, { type: "event", event: { type: "tool_start", id: "a", name: "x", arguments: { k: 1 } } });
  t = reducer(t, { type: "event", event: { type: "tool_start", id: "b", name: "y", arguments: {} } });
  t = reducer(t, { type: "event", event: { type: "tool_end", id: "b", ms: 7, isError: true, text: "bad" } });
  const [a, b] = t[0].tools;
  expect(a).toMatchObject({ id: "a", finished: false });
  expect(b).toMatchObject({ id: "b", finished: true, ms: 7, isError: true, text: "bad" });
});

test("history_caps_20_trims_4000_drops_leading_assistant_and_failed_turns", () => {
  const turns: Turn[] = [];
  for (let i = 1; i <= 15; i++) turns.push(turn({ id: i, answer: "x".repeat(5000) }));
  turns.push(turn({ id: 16, status: "error" }), turn({ id: 17, status: "stopped" }), turn({ id: 18, answer: " " }));
  const h = historyFor(turns, "new?");
  // 30 history messages + new = 31; newest 20 start on an assistant message, which is dropped
  expect(h).toHaveLength(19);
  expect(h[0].role).toBe("user");
  expect(h[h.length - 1]).toEqual({ role: "user", text: "new?" });
  expect(h.filter((m) => m.role === "assistant").every((m) => m.text === "x".repeat(4000))).toBe(true);
  expect(h.map((m) => m.text).join()).not.toContain("q16");
});

test("history_for_a_first_question_is_just_that_question", () => {
  expect(historyFor([], "hi")).toEqual([{ role: "user", text: "hi" }]);
});
