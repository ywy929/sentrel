// Made-up data for the dev-only preview page. Nothing here reaches the production build.
import type { components } from "../api/schema";

type SiteStatus = components["schemas"]["SiteStatus"];
type Device = SiteStatus["devices"][number];
type Alarm = SiteStatus["alarms"][number];
type Site = components["schemas"]["SiteOut"];

/** Strings the build test looks for in ui/dist to prove the fixtures stayed out. */
export const FIXTURE_MARKERS = ["Kestrel Yard", "Larkfield Depot", "Blast Freezer A evaporator probe"];

const site = (id: string, name: string): Site => ({
  id,
  slug: name.toLowerCase().replace(/\s+/g, "-"),
  name,
  timezone: "UTC",
  writeLocked: false,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
});

export const SITES = [site("s1", "Kestrel Yard"), site("s2", "Larkfield Depot")];

const zone = (id: string, name: string) => ({ id, name });
const Z = {
  blast: zone("z1", "Blast Freezer A"),
  freezer: zone("z2", "Freezer 3"),
  chiller: zone("z3", "Chiller 2"),
  dock: zone("z4", "Dock ante-room"),
};

const device = (
  id: string,
  name: string,
  z: { id: string; name: string } | null,
  liveness: Device["liveness"],
  seconds: number | null,
  extra: Partial<Device> = {},
): Device => ({
  id,
  name,
  externalId: id,
  zone: z,
  type: "probe",
  inService: true,
  lastReportAt: seconds === null ? null : "2026-11-22T09:59:00Z",
  secondsSinceLastReport: seconds,
  liveness,
  livenessReason: liveness === "silent" ? "No report for longer than the silence window" : null,
  ...extra,
});

const alarm = (
  id: string,
  severity: Alarm["severity"],
  z: { id: string; name: string } | null,
  d: { id: string; name: string } | null,
  ruleKey: string,
  state: Alarm["state"],
  openForSeconds: number,
): Alarm => ({
  id,
  ruleKey,
  severity,
  state,
  raisedAt: "2026-11-22T08:00:00Z",
  openForSeconds,
  device: d,
  zone: z,
  lastValue: null,
});

const DEVICES: Device[] = [
  device("d1", "Blast Freezer A evaporator probe", Z.blast, "reporting", 12),
  device("d2", "Blast Freezer A room sensor", Z.blast, "reporting", 41),
  device("d3", "Freezer 3 air probe", Z.freezer, "reporting", 8),
  device("d4", "Freezer 3 door contact", Z.freezer, "reporting", 95),
  device("d5", "Chiller 2 air probe", Z.chiller, "silent", 2710),
  device("d6", "Chiller 2 humidity sensor", Z.chiller, "reporting", 27),
  device("d7", "Dock ante-room gateway", Z.dock, "silent", 5412),
  device("d8", "Dock door contact", Z.dock, "unknown", null),
  device("d9", "Spare probe", null, "unknown", null, { inService: false }),
];

const ref = (d: Device) => ({ id: d.id, name: d.name });

const ALARMS: Alarm[] = [
  alarm("a1", "critical", Z.blast, ref(DEVICES[0]), "air.temperature.high", "open", 1820),
  alarm("a2", "major", Z.dock, ref(DEVICES[6]), "gateway_silence", "open", 5390),
  alarm("a3", "minor", Z.freezer, ref(DEVICES[3]), "door.open", "open", 260),
  alarm("a4", "warning", Z.chiller, ref(DEVICES[5]), "air.humidity.high", "shelved", 14_420),
];

const base = { serverNow: "2026-11-22T10:00:00Z", site: { id: "s1", name: "Kestrel Yard", timezone: "UTC" } };

export const STATUS: Record<"populated" | "empty" | "truncated" | "long", SiteStatus> = {
  populated: { ...base, truncated: false, devices: DEVICES, alarms: ALARMS },
  empty: { ...base, truncated: false, devices: [], alarms: [] },
  truncated: { ...base, truncated: true, devices: DEVICES, alarms: ALARMS },
  long: {
    ...base,
    truncated: false,
    devices: [
      device("l1", "Freezer 3 probe with a very long name ".repeat(5).trim(), Z.freezer, "reporting", 9),
      device("l2", "<img src=x onerror=alert(1)> <b>not bold</b>", Z.chiller, "silent", 400),
      device("l3", "مجس غرفة التبريد ٢", zone("z9", "غرفة التبريد"), "reporting", 31),
      device("l4", "Freezer3AirProbeWithNoSpacesAtAllWhichMustStillWrapInsideItsCellWithoutPushingThePage", Z.freezer, "unknown", null),
      ...DEVICES.slice(0, 3),
    ],
    alarms: [
      alarm("l5", "critical", Z.freezer, { id: "l1", name: "Freezer 3 probe with a very long name ".repeat(5).trim() }, "air.temperature.high.sustained.over.threshold", "open", 360_125),
      ...ALARMS.slice(1),
    ],
  },
};

export const ANSWER =
  "Two devices are **silent** at Kestrel Yard:\n\n" +
  "- **Chiller 2 air probe** last reported 45 minutes ago.\n" +
  "- **Dock ante-room gateway** has been quiet for about 1h 30m, which also raised a `gateway_silence` alarm.\n\n" +
  "Blast Freezer A has one critical alarm open: air temperature high for 30 minutes.";

export const TOOL_RESULT_OVERVIEW = JSON.stringify(
  { site: "Kestrel Yard", devices: { reporting: 5, silent: 2, unknown: 2 }, openAlarms: 3, shelvedAlarms: 1 },
);

export const TOOL_RESULT_ALARMS = JSON.stringify(
  ALARMS.filter((a) => a.state === "open").map((a) => ({ severity: a.severity, rule: a.ruleKey, room: a.zone?.name })),
  null,
  2,
);

export const LONG_TOOL_RESULT = Array.from(
  { length: 40 },
  (_, i) => `{"ts":"2026-11-22T09:${String(i).padStart(2, "0")}:00Z","channel":"air.temperature","value":-18.${i % 10}}`,
).join("\n");
