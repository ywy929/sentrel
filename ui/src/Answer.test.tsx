import { render, screen } from "@testing-library/react";
import { Answer } from "./Answer";

test("answer_markdown_drops_html_and_never_loads_images", () => {
  const { container } = render(
    <Answer text={"**bold** <script>window.x=1</script><b>raw</b>\n\n![chart](http://evil/x.png)\n\n[docs](https://example.com/a) [rel](/app)"} />,
  );
  expect(screen.getByText("bold").tagName).toBe("STRONG");
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("script")).toBeNull();
  expect(container.querySelector("b")).toBeNull();
  expect(container.textContent).toContain("[image: chart]");
  const external = screen.getByRole("link", { name: "docs" });
  expect(external).toHaveAttribute("target", "_blank");
  expect(external).toHaveAttribute("rel", "noopener noreferrer");
  expect(screen.getByRole("link", { name: "rel" })).not.toHaveAttribute("target");
});
