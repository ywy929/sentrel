/// <reference types="vite/client" />
import { render, screen, within } from "@testing-library/react";
import { act } from "react";
import { vi } from "vitest";
import { StatusTable } from "./StatusTable";
import css from "./styles.css?raw";
import { deferred, jsonResponse, mockFetch } from "./testing";

const status = {
  serverNow: "2026-11-22T10:00:00Z",
  site: { id: "s1", name: "Depot", timezone: "UTC" },
  truncated: false,
  devices: [
    {
      id: "d1",
      name: "Cold room probe",
      externalId: "probe-1",
      zone: { id: "z1", name: "Cold Room 1" },
      type: "probe",
      inService: true,
      lastReportAt: "2026-11-22T09:59:50Z",
      secondsSinceLastReport: 10,
      liveness: "reporting",
      livenessReason: null,
    },
  ],
  alarms: [
    {
      id: "a1",
      ruleKey: "air.temperature.high",
      severity: "critical",
      state: "open",
      raisedAt: "2026-11-22T08:57:55Z",
      openForSeconds: 3725,
      device: { id: "d1", name: "Cold room probe" },
      zone: { id: "z1", name: "Cold Room 1" },
      lastValue: 9.5,
    },
  ],
};

test("status_table_renders_rows_and_open_for", async () => {
  mockFetch({ "GET /api/v1/sites/s1/status": { body: status } });
  render(<StatusTable siteId="s1" />);

  const devices = await screen.findByRole("table", { name: "Devices" });
  const deviceRow = within(devices).getByText("Cold room probe").closest("tr")!;
  expect(within(deviceRow).getByText("Cold Room 1")).toBeInTheDocument();
  expect(within(deviceRow).getByText("reporting")).toBeInTheDocument();
  expect(within(deviceRow).getByText("10s")).toBeInTheDocument();
  expect(within(deviceRow).getByText("yes")).toBeInTheDocument();

  const alarms = screen.getByRole("table", { name: "Alarms" });
  const alarmRow = within(alarms).getByText("air.temperature.high").closest("tr")!;
  expect(within(alarmRow).getByText("critical")).toBeInTheDocument();
  expect(within(alarmRow).getByText("Cold Room 1")).toBeInTheDocument();
  expect(within(alarmRow).getByText("open")).toBeInTheDocument();
  expect(within(alarmRow).getByText("1h 2m 5s")).toBeInTheDocument();
});

test("status_table_polls_and_pauses_when_hidden", async () => {
  vi.useFakeTimers();
  const fetchMock = mockFetch({ "GET /api/v1/sites/s1/status": { body: status } });
  const setHidden = (hidden: boolean) =>
    Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });

  try {
    render(<StatusTable siteId="s1" />);
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    setHidden(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    setHidden(false);
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(4);
  } finally {
    setHidden(false);
  }
});

const statusFor = (name: string, deviceName = "Probe") => ({
  ...status,
  site: { id: "x", name, timezone: "UTC" },
  devices: [{ ...status.devices[0], name: deviceName }],
  alarms: [],
});

test("a_slow_first_response_does_not_overwrite_a_newer_one", async () => {
  vi.useFakeTimers();
  const first = deferred<Response>();
  const calls: Array<Promise<Response>> = [first.promise, Promise.resolve(jsonResponse(statusFor("s", "Second")))];
  vi.stubGlobal("fetch", vi.fn(() => calls.shift()!));

  render(<StatusTable siteId="s1" />);
  await act(async () => {});
  await act(async () => {
    await vi.advanceTimersByTimeAsync(15_000);
  });
  expect(screen.getByText("Second")).toBeInTheDocument();

  await act(async () => {
    first.resolve(jsonResponse(statusFor("s", "First")));
  });
  expect(screen.getByText("Second")).toBeInTheDocument();
  expect(screen.queryByText("First")).not.toBeInTheDocument();
});

test("a_stale_response_from_the_previous_site_is_discarded", async () => {
  const old = deferred<Response>();
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) =>
      String(input).includes("/sites/s1/") ? old.promise : Promise.resolve(jsonResponse(statusFor("s2", "Harbour probe"))),
    ),
  );
  const { rerender } = render(<StatusTable siteId="s1" />);
  rerender(<StatusTable siteId="s2" />);
  expect(await screen.findByText("Harbour probe")).toBeInTheDocument();

  await act(async () => {
    old.resolve(jsonResponse(statusFor("s1", "Depot probe")));
  });
  expect(screen.queryByText("Depot probe")).not.toBeInTheDocument();
  expect(screen.getByText("Harbour probe")).toBeInTheDocument();
});

test("polling_stops_on_unmount", async () => {
  vi.useFakeTimers();
  const fetchMock = mockFetch({ "GET /api/v1/sites/s1/status": { body: status } });
  const { unmount } = render(<StatusTable siteId="s1" />);
  await act(async () => {});
  unmount();
  await vi.advanceTimersByTimeAsync(60_000);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

test("markup_in_names_renders_as_text", async () => {
  const hostile = "<img src=x onerror=alert(1)>";
  mockFetch({ "GET /api/v1/sites/s1/status": { body: statusFor("s", hostile) } });
  const { container } = render(<StatusTable siteId="s1" />);
  expect(await screen.findByText(hostile)).toBeInTheDocument();
  expect(container.querySelector("img")).toBeNull();
});

test("badges_carry_a_word", async () => {
  const livenesses = ["reporting", "silent", "unknown"] as const;
  const severities = ["critical", "major", "minor", "warning"] as const;
  mockFetch({
    "GET /api/v1/sites/s1/status": {
      body: {
        ...status,
        devices: livenesses.map((liveness, i) => ({ ...status.devices[0], id: `d${i}`, liveness })),
        alarms: severities.map((severity, i) => ({ ...status.alarms[0], id: `a${i}`, severity })),
      },
    },
  });
  render(<StatusTable siteId="s1" />);
  const devices = await screen.findByRole("table", { name: "Devices" });
  const alarms = screen.getByRole("table", { name: "Alarms" });
  const liveBadges = Array.from(devices.querySelectorAll(".badge")).map((b) => b.textContent);
  const sevBadges = Array.from(alarms.querySelectorAll(".badge")).map((b) => b.textContent);
  expect(liveBadges).toEqual([...livenesses]);
  expect(sevBadges).toEqual([...severities]);
});

test("tables_have_scoped_headers", async () => {
  mockFetch({ "GET /api/v1/sites/s1/status": { body: status } });
  render(<StatusTable siteId="s1" />);
  await screen.findByRole("table", { name: "Devices" });
  const headers = screen.getAllByRole("columnheader");
  expect(headers.length).toBe(11);
  for (const th of headers) expect(th).toHaveAttribute("scope", "col");
});

test("long_name_does_not_render_markup", async () => {
  const long = "<b>Freezer</b> ".repeat(15) + "x".repeat(20);
  expect(long.length).toBeGreaterThanOrEqual(200);
  mockFetch({ "GET /api/v1/sites/s1/status": { body: statusFor("s", long) } });
  const { container } = render(<StatusTable siteId="s1" />);
  const cell = await screen.findByText(long.trim());
  expect(cell.tagName).toBe("TD");
  expect(container.querySelector("b")).toBeNull();
});

test("columns_put_state_before_detail", async () => {
  mockFetch({ "GET /api/v1/sites/s1/status": { body: status } });
  render(<StatusTable siteId="s1" />);
  const headers = (name: string) =>
    within(screen.getByRole("table", { name })).getAllByRole("columnheader").map((th) => th.textContent);
  await screen.findByRole("table", { name: "Devices" });
  expect(headers("Devices")).toEqual(["Name", "Liveness", "Since last report", "Zone", "In service"]);
  expect(headers("Alarms")).toEqual(["Severity", "Room", "Open for", "State", "Device", "Rule"]);
});

test("right_to_left_names_stay_text_in_a_wrapping_cell", async () => {
  const rtl = "مجس غرفة التبريد ٢";
  mockFetch({ "GET /api/v1/sites/s1/status": { body: statusFor("s", rtl) } });
  render(<StatusTable siteId="s1" />);
  const cell = await screen.findByText(rtl);
  expect(cell.tagName).toBe("TD");
  expect(cell).toHaveClass("name");
  expect(cell.children).toHaveLength(0);
  // the class is what keeps it inside its cell: wrapping anywhere, direction from its own text
  const rule = css.match(/td\.name,\n\.question,\n\.answer \{[^}]*\}/)?.[0] ?? "";
  expect(rule).toContain("unicode-bidi: plaintext");
  expect(css).toMatch(/td\.name \{[^}]*overflow-wrap: anywhere/);
});

test("liveness_reason_shows_as_text_beside_the_badge", async () => {
  mockFetch({
    "GET /api/v1/sites/s1/status": {
      body: {
        ...status,
        devices: [
          { ...status.devices[0], id: "d1", name: "Behind a quiet gateway", liveness: "unknown", livenessReason: "gateway_silent" },
          { ...status.devices[0], id: "d2", name: "Plainly reporting" },
        ],
      },
    },
  });
  render(<StatusTable siteId="s1" />);
  const quiet = (await screen.findByText("Behind a quiet gateway")).closest("tr")!;
  expect(within(quiet).getByText("unknown")).toHaveClass("badge");
  expect(within(quiet).getByText("gateway silent")).toHaveClass("reason");
  const plain = screen.getByText("Plainly reporting").closest("tr")!;
  expect(plain.querySelector(".reason")).toBeNull();
});

test("table_scrollers_are_focusable_and_named", async () => {
  mockFetch({ "GET /api/v1/sites/s1/status": { body: status } });
  render(<StatusTable siteId="s1" />);
  await screen.findByRole("table", { name: "Devices" });
  for (const name of ["Devices", "Alarms"]) {
    const scroller = screen.getByRole("region", { name });
    expect(scroller).toHaveClass("table-wrap");
    expect(scroller).toHaveAttribute("tabindex", "0");
    expect(within(scroller).getByRole("table", { name })).toBeInTheDocument();
  }
});
