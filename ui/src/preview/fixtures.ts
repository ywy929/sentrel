// Made-up data for the dev-only preview page, in the shapes the API and the MCP tools produce.
// Nothing here reaches the production build.
import type { components } from "../api/schema";

type SiteStatus = components["schemas"]["SiteStatus"];
type Device = SiteStatus["devices"][number];
type Alarm = SiteStatus["alarms"][number];
type Site = components["schemas"]["SiteOut"];
type Ref = { id: string; name: string };

/** Strings the build test looks for in ui/dist to prove the fixtures stayed out. */
export const FIXTURE_MARKERS = ["Kestrel Yard", "Larkfield Depot", "kestrel-yard-1-rs"];

export const NOW = "2026-11-22T10:00:00Z";
const NOW_MS = Date.parse(NOW);
/** A time as the API and the tools write it: UTC, whole seconds, Z. */
const stamp = (msAgo: number) => new Date(NOW_MS - msAgo).toISOString().replace(".000Z", "Z");

const SITE_SLUG = "kestrel-yard";
const SITE_NAME = "Kestrel Yard";
export const SITE_ID = "3fe12837-f55c-4559-af63-602065d6a398";

const site = (id: string, slug: string, name: string): Site => ({
  id,
  slug,
  name,
  timezone: "UTC",
  writeLocked: false,
  plan: null,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-01T00:00:00Z",
});

export const SITES = [
  site(SITE_ID, SITE_SLUG, SITE_NAME),
  site("5885ffb8-2938-46c8-a1f5-18d343e65868", "larkfield-depot", "Larkfield Depot"),
];

// Zones numbered as the seed numbers them; devices are listed by zone name, then device name.
const Z = {
  blast: { id: "bff1163d-12da-45ce-a3a1-c81f2d23a94e", name: "Blast Freezer A", n: 1 },
  freezer: { id: "b9bc7ce6-b1cb-446f-b9fe-361be6a2c2be", name: "Freezer 3", n: 2 },
  chiller: { id: "3d9b4e66-536f-47cf-85b6-8b1f53a0b23b", name: "Chiller 2", n: 3 },
  dock: { id: "a15547a7-77d0-443d-9523-2dcc56593541", name: "Dock ante-room", n: 4 },
  bay: { id: "2114971f-e007-48f2-a2b4-63fe41bb267f", name: "Loading bay", n: 5 },
};
type Zone = (typeof Z)[keyof typeof Z];
const zoneRef = (z: Zone): Ref => ({ id: z.id, name: z.name });

const device = (
  id: string,
  z: Zone,
  kind: "rs" | "rc" | "cam",
  liveness: Device["liveness"],
  seconds: number | null,
  livenessReason: Device["livenessReason"] = null,
  inService = true,
): Device => ({
  id,
  name: kind === "cam" ? `${SITE_NAME} door camera` : `${z.name} ${kind === "rs" ? "room sensor" : "controller"}`,
  externalId: kind === "cam" ? `${SITE_SLUG}-cam` : `${SITE_SLUG}-${z.n}-${kind}`,
  zone: zoneRef(z),
  type: kind === "rs" ? "Room sensor" : kind === "rc" ? "Refrigeration controller" : "Door camera",
  inService,
  lastReportAt: seconds === null ? null : stamp(seconds * 1000),
  secondsSinceLastReport: seconds,
  liveness,
  livenessReason,
  typeId: `${SITE_SLUG}-type-${kind}`,
  plan: null,
  flags: [],
  intervalSeconds: kind === "cam" ? null : 60,
  thresholdSeconds: kind === "cam" ? null : 180,
  thresholdFrom: kind === "cam" ? null : "interval",
  consecutivePullFailures: null,
});

// The site's physical gateway went quiet about 1h 35m ago. The room sensors behind it are
// therefore unknown (gateway_silent), not silent: the sweep suppresses their silence and raises
// one gateway_silence alarm instead (devices/liveness.py, rule 4). The controllers and the camera
// report for themselves: one controller is genuinely silent and has its own silence alarm, the
// camera reports but has no expected interval, and the loading bay's room sensor is out of service.
const D = {
  blastRc: device("4543fc0b-3123-4c3d-b5d2-a024ca04fdfc", Z.blast, "rc", "reporting", 12),
  blastRs: device("21fbe64d-7dee-4649-9b7e-937d2070414d", Z.blast, "rs", "unknown", 5712, "gateway_silent"),
  // the camera reports, but its type sets no interval, so liveness cannot judge it (rule 1)
  camera: device("b78c2c2a-7d05-4fb2-8c88-2dc95508ca35", Z.blast, "cam", "unknown", 64, "no_expected_interval"),
  chillerRc: device("e72770b7-5130-4c7b-a7f3-681ea65baf3f", Z.chiller, "rc", "reporting", 41),
  chillerRs: device("b8ee8a67-7872-4d43-9e81-b89467a7ded1", Z.chiller, "rs", "unknown", 5698, "gateway_silent"),
  dockRc: device("0df5172d-2af6-4e30-a9af-e2bdf6051fc9", Z.dock, "rc", "silent", 2710),
  dockRs: device("9f98d4c6-cca7-413a-8145-f885fe88f8ec", Z.dock, "rs", "unknown", 5705, "gateway_silent"),
  freezerRc: device("bdb162fd-4534-48b4-8312-4a201569f8b6", Z.freezer, "rc", "reporting", 8),
  freezerRs: device("eb3979d2-9311-4ef0-850f-52a273ba8010", Z.freezer, "rs", "unknown", 5720, "gateway_silent"),
  bayRc: device("74cd6dd1-2709-4798-9030-79757a4fc989", Z.bay, "rc", "reporting", 27),
  bayRs: device("290dbe43-4faa-4e41-be59-3e13070669f8", Z.bay, "rs", "unknown", 93_610, "out_of_service", false),
};
const DEVICES: Device[] = [
  D.blastRc,
  D.blastRs,
  D.camera,
  D.chillerRc,
  D.chillerRs,
  D.dockRc,
  D.dockRs,
  D.freezerRc,
  D.freezerRs,
  D.bayRc,
  D.bayRs,
];

const GATEWAY = { id: "477260ed-b4ff-4d91-bf61-a5ddebc958a2", name: `${SITE_NAME} gateway` };

type AlarmFixture = Alarm & { kind: "threshold" | "silence" | "gateway_silence"; target: Ref };

const alarm = (
  id: string,
  kind: AlarmFixture["kind"],
  ruleKey: string,
  severity: Alarm["severity"],
  state: Alarm["state"],
  openForSeconds: number,
  on: Device | null,
  lastValue: unknown,
): AlarmFixture => ({
  id,
  kind,
  // a threshold alarm's stored key carries the kind as a prefix (alarms/models.py: THRESHOLD_PREFIX)
  ruleKey: kind === "threshold" ? `threshold:${ruleKey}` : ruleKey,
  severity,
  state,
  raisedAt: stamp(openForSeconds * 1000),
  openForSeconds,
  // a gateway alarm has no device, and its row carries no room
  device: on && { id: on.id, name: on.name },
  zone: on?.zone ?? null,
  lastValue,
  target: on ? { id: on.id, name: on.name } : GATEWAY,
});

// System alarms carry their kind as the rule key (alarms/silence.py: SILENCE, GATEWAY_SILENCE),
// all major. temp_high was raised before the gateway went quiet and stays open.
const ALARM_LIST: AlarmFixture[] = [
  alarm("7679fb05-a7ce-4df5-a6a5-0ecbb774bde6", "threshold", "temp_low", "minor", "shelved", 14_420, D.chillerRs, -0.6),
  alarm("6fb55c89-43fa-49ac-ad62-ced5e4298fc1", "threshold", "temp_high", "major", "open", 6_210, D.blastRs, 9.4),
  alarm("477c1d92-e513-4355-a05e-9a59ced1aa6c", "gateway_silence", "gateway_silence", "major", "open", 5_390, null, null),
  alarm("d3114dee-e177-4e59-b5ac-3cbbd1792d43", "silence", "silence", "major", "open", 2_410, D.dockRc, null),
  alarm("cca0e439-7c69-4b07-b865-a2f14ba53da6", "threshold", "evaporator_warm", "major", "open", 1_820, D.freezerRc, -3.1),
];
const ALARMS: Alarm[] = ALARM_LIST.map(({ kind: _kind, target: _target, ...rest }) => rest);

const base = { serverNow: NOW, site: { id: SITE_ID, name: SITE_NAME, timezone: "UTC" } };

const LONG_NAME = "Freezer 3 room sensor on the north wall above the second rack ".repeat(4).trim();
const longDevice = (id: string, name: string, z: Zone, liveness: Device["liveness"], seconds: number | null): Device => ({
  ...device(id, z, "rs", liveness, seconds, seconds === null ? "never_reported" : null),
  name,
});

export const STATUS: Record<"populated" | "empty" | "truncated" | "long", SiteStatus> = {
  populated: { ...base, truncated: false, devices: DEVICES, alarms: ALARMS },
  empty: { ...base, truncated: false, devices: [], alarms: [] },
  truncated: { ...base, truncated: true, devices: DEVICES, alarms: ALARMS },
  // Another possible site: its gateway is fine, so its room sensors are judged on their own; the
  // silent one carries its own silence alarm.
  long: {
    ...base,
    truncated: false,
    devices: [
      longDevice("6fda25d5-3005-4598-9ef2-aba4b3d989a3", LONG_NAME, Z.freezer, "reporting", 9),
      longDevice("579a719f-842a-4dd1-b5bb-9e2267e8bb47", "<img src=x onerror=alert(1)> <b>not bold</b>", Z.chiller, "silent", 400),
      longDevice("384a7ab7-df8a-4cb9-abee-8576ff5e6080", "مجس غرفة التبريد ٢", Z.dock, "reporting", 31),
      longDevice("0eb839aa-9eb4-40d4-9c79-088ec8133dc1", "Freezer3RoomSensorWithNoSpacesWhichMustStillWrapInsideItsCell", Z.freezer, "unknown", null),
      D.blastRc,
      D.chillerRc,
      D.freezerRc,
    ],
    alarms: [
      {
        ...ALARMS[1],
        id: "b59eac16-2684-4a00-bae0-dd3187b1506d",
        ruleKey: "threshold:temp_high_sustained_over_the_threshold_for_a_long_time",
        severity: "critical",
        openForSeconds: 360_125,
        device: { id: "6fda25d5-3005-4598-9ef2-aba4b3d989a3", name: LONG_NAME },
        zone: zoneRef(Z.freezer),
      },
      {
        ...ALARMS[3],
        id: "7c92d944-a966-4776-be99-49b42f27f412",
        openForSeconds: 120,
        device: { id: "579a719f-842a-4dd1-b5bb-9e2267e8bb47", name: "<img src=x onerror=alert(1)> <b>not bold</b>" },
        zone: zoneRef(Z.chiller),
      },
      ALARMS[4],
    ],
  },
};

// Tool results, as the MCP tools write their text blocks (see src/sentrel/mcp/tools).

const stateWords = (d: Device) =>
  `${d.liveness}${d.livenessReason ? ` (${d.livenessReason.replace(/_/g, " ")})` : ""}, ` +
  (d.secondsSinceLastReport === null ? "never reported" : `last report ${d.secondsSinceLastReport}s ago`);

const deviceLine = (d: Device, siteName = SITE_NAME) =>
  `- ${d.name} [${d.externalId}] id ${d.id}: ${stateWords(d)}; type ${d.type}, zone ${d.zone?.name}, site ${siteName}` +
  (d.inService ? "" : ", out of service");

const RANK = ["silent", "unknown", "reporting"];
const inService = DEVICES.filter((d) => d.inService);
const count = (state: Device["liveness"]) => inService.filter((d) => d.liveness === state).length;
const worst = [...inService].sort(
  (a, b) =>
    RANK.indexOf(a.liveness) - RANK.indexOf(b.liveness) ||
    (b.secondsSinceLastReport ?? -1) - (a.secondsSinceLastReport ?? -1),
);

export const TOOL_RESULT_OVERVIEW = [
  `Site ${SITE_NAME} [${SITE_SLUG}] id ${SITE_ID}, as of ${NOW}.`,
  `${DEVICES.length} devices: ${inService.length} in service, ${DEVICES.length - inService.length} out of service. ` +
    `Of those in service: ${count("reporting")} reporting, ${count("silent")} silent, ${count("unknown")} unknown.`,
  `${ALARMS.filter((a) => a.state === "open").length} open alarms at this site, ${ALARMS.filter((a) => a.state === "shelved").length} shelved.`,
  `Worst ${worst.length} devices in service, silent first:`,
  ...worst.map((d) => deviceLine(d)),
].join("\n");

const alarmLine = (a: AlarmFixture) =>
  `- ${a.severity} ${a.kind} [${a.ruleKey}] id ${a.id}, ${a.state}: ` +
  `${a.device ? "device" : "gateway"} ${a.target.name}${a.zone ? ` (room ${a.zone.name})` : ""}, ` +
  `raised ${a.raisedAt}, open for ${a.openForSeconds}s` +
  (a.lastValue === null ? "" : `; last value ${JSON.stringify(a.lastValue)}`);

const openAlarms = ALARM_LIST.filter((a) => a.state === "open");
export const TOOL_RESULT_ALARMS = [
  `${openAlarms.length} of ${openAlarms.length} open alarms, as of ${NOW}. ` +
    `In this scope, whatever the state: ${openAlarms.length} open, ${ALARM_LIST.length - openAlarms.length} shelved, 0 cleared.`,
  ...openAlarms.map(alarmLine),
].join("\n");

export const ANSWER =
  "The Kestrel Yard gateway has been quiet for about 1h 30m, so the four **room sensors** behind it " +
  "read *unknown (gateway silent)* rather than silent: one `gateway_silence` alarm stands for all of them.\n\n" +
  "- The **Dock ante-room controller** reports for itself and is **silent**: last report 45 minutes ago, " +
  "with its own `silence` alarm.\n" +
  "- The **Kestrel Yard door camera** reports, but its type sets no interval, so its liveness is unknown; " +
  "the **Loading bay room sensor** is out of service.\n\n" +
  "`threshold:evaporator_warm` is open on the Freezer 3 controller, and `threshold:temp_high` in Blast Freezer A has been open " +
  "since before the gateway went quiet. `threshold:temp_low` in Chiller 2 is shelved.";

export const HISTORY_ARGUMENTS = {
  deviceId: D.blastRs.id,
  keys: ["air.temperature", "<b>not markup</b>"],
  from: "2026-11-21T10:00:00Z",
  to: NOW,
};

export const HISTORY_RESULT = [
  `History of device ${D.blastRs.id} from 2026-11-21T10:00:00Z to ${NOW}, as of ${NOW}. ` +
    "The samples are in the structured content; summary per key:",
  "- air.temperature: 1000 samples, first 2026-11-21T10:00:41Z, last 2026-11-22T02:39:41Z, min -21.4, max 9.4",
  "- <b>not markup</b>: 0 samples",
  "Cut at 1000 samples: air.temperature. The samples shown are the OLDEST 1000; shorten the window " +
    "(an earlier to, or a later from) to see the rest.",
].join("\n");

/** A find_devices result well over 2,000 characters: twenty devices at a second site. */
export const LONG_TOOL_RESULT = (() => {
  const devices = Array.from({ length: 10 }, (_, i) => {
    const z = { id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, name: `Freezer ${i + 1}`, n: i + 1 };
    return (["rs", "rc"] as const).map((kind, k) => ({
      ...device(`10000000-0000-4000-8000-${String(i * 2 + k + 1).padStart(12, "0")}`, z, kind, "reporting", 20 + i),
      externalId: `larkfield-depot-${i + 1}-${kind}`,
    }));
  }).flat();
  return [`20 of 20 devices, as of ${NOW}.`, ...devices.map((d) => deviceLine(d, "Larkfield Depot"))].join("\n");
})();

export const NOT_FOUND = "No site/zone/device with that id; call list_sites / find_devices to get one.";
