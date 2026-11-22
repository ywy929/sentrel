import { render, screen } from "@testing-library/react";
import { App } from "./App";
import { getToken, signOut } from "./api/auth";
import { api } from "./api/client";
import { deferred, envelope, jsonResponse, mockFetch } from "./testing";
import { vi } from "vitest";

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

test("stored_token_with_a_single_site_shows_its_status", async () => {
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

test("a_401_during_polling_returns_to_signin", async () => {
  sessionStorage.setItem("sentrel.token", "tok");
  const site = { id: "s1", slug: "depot", name: "Depot", timezone: "UTC", writeLocked: false, createdAt: "2026-01-01T00:00:00Z", updatedAt: "2026-01-01T00:00:00Z" };
  mockFetch({
    "GET /api/v1/sites": { body: { items: [site], nextCursor: null } },
    "GET /api/v1/sites/s1/status": { status: 401, body: envelope("unauthenticated", "Authentication required") },
  });
  render(<App />);
  expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
  expect(getToken()).toBeNull();
});

test("sign_out_clears_the_stored_site", () => {
  sessionStorage.setItem("sentrel.token", "tok");
  sessionStorage.setItem("sentrel.site", "s1");
  signOut();
  expect(sessionStorage.getItem("sentrel.site")).toBeNull();
});

test("a_late_401_from_an_older_token_does_not_sign_out_a_newer_session", async () => {
  sessionStorage.setItem("sentrel.token", "old");
  const late = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => late.promise));
  const pending = api("/api/v1/auth/me").catch(() => undefined);
  sessionStorage.setItem("sentrel.token", "new");
  late.resolve(jsonResponse(envelope("unauthenticated", "Authentication required"), 401));
  await pending;
  expect(getToken()).toBe("new");
});

test("skip_link_present", async () => {
  sessionStorage.setItem("sentrel.token", "tok");
  mockFetch({ "GET /api/v1/sites": { body: { items: [], nextCursor: null } } });
  render(<App />);
  const skip = await screen.findByRole("link", { name: "Skip to main content" });
  expect(skip).toHaveAttribute("href", "#main");
  expect(document.getElementById("main")?.tagName).toBe("MAIN");
});
