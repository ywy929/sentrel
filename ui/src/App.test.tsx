import { render, screen } from "@testing-library/react";
import { App } from "./App";
import { getToken } from "./api/auth";
import { envelope, mockFetch } from "./testing";

test("401_returns_to_signin", async () => {
  sessionStorage.setItem("sentrel.token", "stale");
  mockFetch({
    "GET /api/v1/sites": { status: 401, body: envelope("unauthenticated", "Authentication required") },
  });
  render(<App />);
  expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
  expect(getToken()).toBeNull();
});

test("docs_link_present", async () => {
  sessionStorage.setItem("sentrel.token", "tok");
  mockFetch({ "GET /api/v1/sites": { body: { items: [], nextCursor: null } } });
  render(<App />);
  const link = await screen.findByRole("link", { name: "API reference" });
  expect(link).toHaveAttribute("href", "/api/v1/docs");
});

test("signing_in_shows_the_single_site_status", async () => {
  sessionStorage.setItem("sentrel.token", "tok");
  mockFetch({
    "GET /api/v1/sites": {
      body: {
        items: [
          { id: "s1", slug: "depot", name: "Depot", timezone: "UTC", writeLocked: false, createdAt: "2026-01-01T00:00:00Z", updatedAt: "2026-01-01T00:00:00Z" },
        ],
        nextCursor: null,
      },
    },
    "GET /api/v1/sites/s1/status": {
      body: { serverNow: "2026-11-22T10:00:00Z", site: { id: "s1", name: "Depot", timezone: "UTC" }, truncated: false, devices: [], alarms: [] },
    },
  });
  render(<App />);
  expect(await screen.findByRole("table", { name: "Devices" })).toBeInTheDocument();
});
