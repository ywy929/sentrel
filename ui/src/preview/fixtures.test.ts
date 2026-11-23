import { STATUS } from "./fixtures";

// The (liveness, livenessReason, inService) combinations src/sentrel/devices/liveness.py `_judge`
// can return, in its rule order: 1 no interval → unknown/no_expected_interval (in service or not);
// 2 out of service → unknown/out_of_service; 3 vendor feed down → unknown/feed_down; 4 silent
// physical gateway → unknown/gateway_silent; 5 otherwise silent or reporting with no reason, or
// unknown/never_reported. Anything else is a state the API never returns.
const ALLOWED = new Set([
  "unknown/no_expected_interval/true",
  "unknown/no_expected_interval/false",
  "unknown/out_of_service/false",
  "unknown/feed_down/true",
  "unknown/gateway_silent/true",
  "unknown/never_reported/true",
  "silent/null/true",
  "reporting/null/true",
]);

test("fixture_devices_use_only_states_the_api_can_return", () => {
  for (const [state, status] of Object.entries(STATUS)) {
    for (const d of status.devices) {
      expect(ALLOWED, `${state}: ${d.name}`).toContain(`${d.liveness}/${d.livenessReason}/${d.inService}`);
      expect(d.zone, `${state}: ${d.name} has a zone`).not.toBeNull();
    }
  }
});

test("fixture_sites_are_consistent_with_their_alarms_and_gateway", () => {
  for (const [state, status] of Object.entries(STATUS)) {
    const byId = new Map(status.devices.map((d) => [d.id, d]));
    for (const a of status.alarms) {
      // the stored key is the kind for a system alarm and `threshold:<rule>` for a rule's alarm
      expect(a.ruleKey, `${state}: rule key`).toMatch(/^(silence|gateway_silence|threshold:.+)$/);
      // a gateway alarm names no device and, in the status route, no room
      if (a.ruleKey === "gateway_silence") {
        expect(a.device, `${state}: gateway_silence device`).toBeNull();
        expect(a.zone, `${state}: gateway_silence zone`).toBeNull();
      }
      // the sweep raises a device's own silence alarm only when that device is silent
      if (a.ruleKey === "silence") {
        expect(a.device, `${state}: silence alarm has a device`).not.toBeNull();
        expect(byId.get(a.device!.id)?.liveness, `${state}: silence alarm's device`).toBe("silent");
      }
    }
    // a site's room sensors share its one physical gateway (seed.py): if it is silent, all of them
    // read gateway_silent (liveness.py rule 4), so none can be reporting or silent
    if (status.devices.some((d) => d.livenessReason === "gateway_silent")) {
      for (const d of status.devices.filter((d) => d.type === "Room sensor")) {
        expect(["reporting", "silent"], `${state}: ${d.name}`).not.toContain(d.liveness);
      }
    }
  }
});
