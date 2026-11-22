/// <reference types="vite/client" />
import { render, screen } from "@testing-library/react";
import css from "./styles.css?raw";
import { ToolTrace } from "./ToolTrace";

test("tool_trace_shows_name_args_ms_and_text", () => {
  const { container } = render(
    <ToolTrace call={{ id: "1", name: "list_devices", arguments: { siteId: "s1" }, finished: true, ms: 123, isError: true, text: "not found" }} />,
  );
  expect(screen.getByText("list_devices")).toBeInTheDocument();
  expect(screen.getByText(/123 ms/)).toBeInTheDocument();
  expect(screen.getByText(/"siteId": "s1"/)).toBeInTheDocument();
  expect(screen.getByText("not found")).toBeInTheDocument();
  expect(screen.getByText("error")).toBeInTheDocument();
  expect(container.querySelector("details")).not.toHaveAttribute("open");
});

test("tool_trace_renders_html_like_text_literally", () => {
  const { container } = render(
    <ToolTrace call={{ id: "1", name: "t", arguments: { q: "<i>x</i>" }, finished: true, ms: 1, isError: false, text: "<b>bold</b><img src=x>" }} />,
  );
  expect(screen.getByText("<b>bold</b><img src=x>")).toBeInTheDocument();
  expect(container.querySelector("b, img, i")).toBeNull();
});

test("tool_trace_unfinished_states", () => {
  const call = { id: "1", name: "t", arguments: {}, finished: false };
  const { rerender } = render(<ToolTrace call={call} />);
  expect(screen.getByText(/running…/)).toBeInTheDocument();
  rerender(<ToolTrace call={{ ...call, abandoned: true }} />);
  expect(screen.getByText(/did not finish/)).toBeInTheDocument();
});

test("a_long_tool_result_stays_text_inside_its_scrolling_block", () => {
  const long = Array.from({ length: 30 }, (_, i) => `- Freezer ${i} room sensor <b>x</b> id ${"f".repeat(40)}`).join("\n");
  expect(long.length).toBeGreaterThan(2000);
  const { container } = render(
    <ToolTrace call={{ id: "1", name: "find_devices", arguments: {}, finished: true, ms: 9, isError: false, text: long }} />,
  );
  const pre = Array.from(container.querySelectorAll("pre")).find((p) => p.textContent === long)!;
  expect(pre).toBeDefined();
  expect(pre.closest("details")).toHaveClass("tool");
  expect(container.querySelector("b")).toBeNull();
  // the block wraps and scrolls inside the trace rather than widening the chat
  const rule = css.match(/\.tool pre \{[^}]*\}/)?.[0] ?? "";
  expect(rule).toContain("max-height");
  expect(rule).toContain("overflow: auto");
  expect(rule).toContain("white-space: pre-wrap");
  expect(rule).toContain("overflow-wrap: anywhere");
});
