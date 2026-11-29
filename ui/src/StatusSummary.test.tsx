import { render, screen } from "@testing-library/react";
import { vi } from "vitest";
import type { components } from "./api/schema";
import { StatusSummary } from "./StatusSummary";

type SiteStatus = components["schemas"]["SiteStatus"];
type Device = SiteStatus["devices"][number];
type Alarm = SiteStatus["alarms"][number];

const device = (i: number, liveness: Device["liveness"]): Device => ({
  id: `d${i}`,
  name: `Probe ${i}`,
  externalId: `p-${i}`,
  zone: null,
  type: "probe",
  inService: true,
  lastReportAt: null,
  secondsSinceLastReport: null,
  liveness,
  livenessReason: null,
  typeId: "t",
  plan: null,
  flags: [],
  intervalSeconds: 60,
  thresholdSeconds: 180,
  thresholdFrom: "interval",
  consecutivePullFailures: null,
});

const alarm = (i: number, state: Alarm["state"]): Alarm => ({
  id: `a${i}`,
  ruleKey: "air.temperature.high",
  severity: "major",
  state,
  raisedAt: "2026-11-22T08:00:00Z",
  openForSeconds: 60,
  device: null,
  zone: null,
  lastValue: null,
});

const status: SiteStatus = {
  serverNow: "2026-11-22T10:00:00Z",
  site: { id: "s1", name: "Depot", timezone: "UTC" },
  truncated: false,
  devices: [
    ...[1, 2, 3].map((i) => device(i, "reporting")),
    ...[4, 5].map((i) => device(i, "silent")),
    device(6, "unknown"),
    // out of service: liveness reports it as unknown, but it is not counted as unknown
    { ...device(7, "unknown"), inService: false, livenessReason: "out_of_service" },
    { ...device(8, "reporting"), inService: false },
  ],
  alarms: [
    ...[1, 2, 3, 4].map((i) => alarm(i, "open")),
    ...[5, 6, 7, 8, 9].map((i) => alarm(i, "shelved")),
    alarm(10, "cleared"),
  ],
};

const valueOf = (label: string) => screen.getByText(label).nextElementSibling?.textContent;

test("status_summary_counts_by_liveness_and_alarm_state", () => {
  render(<StatusSummary status={status} />);
  expect(valueOf("Reporting")).toBe("3");
  expect(valueOf("Silent")).toBe("2");
  expect(valueOf("Unknown")).toBe("1");
  expect(valueOf("Out of service")).toBe("2");
  expect(valueOf("Open alarms")).toBe("4");
  expect(valueOf("Shelved")).toBe("5");
});

test("status_summary_makes_no_request", () => {
  const fetchSpy = vi.fn();
  vi.stubGlobal("fetch", fetchSpy);
  render(<StatusSummary status={status} />);
  expect(fetchSpy).not.toHaveBeenCalled();
});
