import { render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { SitePicker } from "./SitePicker";
import { mockFetch } from "./testing";

const site = (id: string, name: string) => ({
  id,
  slug: name.toLowerCase(),
  name,
  timezone: "UTC",
  writeLocked: false,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
});

test("site_picker_auto_selects_single_and_restores_stored", async () => {
  mockFetch({ "GET /api/v1/sites": { body: { items: [site("s1", "Depot")], nextCursor: null } } });
  const onChange = vi.fn();
  const { unmount } = render(<SitePicker value={null} onChange={onChange} />);
  await waitFor(() => expect(onChange).toHaveBeenCalledWith("s1"));
  unmount();

  mockFetch({
    "GET /api/v1/sites": { body: { items: [site("s1", "Depot"), site("s2", "Harbour")], nextCursor: null } },
  });
  sessionStorage.setItem("sentrel.site", "s2");
  const restored = vi.fn();
  render(<SitePicker value={null} onChange={restored} />);
  await waitFor(() => expect(restored).toHaveBeenCalledWith("s2"));
});

test("site_picker_shows_choices_when_several_and_none_stored", async () => {
  mockFetch({
    "GET /api/v1/sites": { body: { items: [site("s1", "Depot"), site("s2", "Harbour")], nextCursor: null } },
  });
  const onChange = vi.fn();
  render(<SitePicker value={null} onChange={onChange} />);
  expect(await screen.findByLabelText("Site")).toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
});

test("a_stale_stored_site_is_ignored", async () => {
  mockFetch({
    "GET /api/v1/sites": { body: { items: [site("s1", "Depot"), site("s2", "Harbour")], nextCursor: null } },
  });
  sessionStorage.setItem("sentrel.site", "gone");
  const onChange = vi.fn();
  render(<SitePicker value={null} onChange={onChange} />);
  await screen.findByLabelText("Site");
  expect(onChange).not.toHaveBeenCalled();
});
