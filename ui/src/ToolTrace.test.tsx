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
