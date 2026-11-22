import { render, screen } from "@testing-library/react";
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
