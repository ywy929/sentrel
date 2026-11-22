import { render, screen, within } from "@testing-library/react";
import { act } from "react";
import { vi } from "vitest";
import { StatusTable } from "./StatusTable";
import { mockFetch } from "./testing";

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
