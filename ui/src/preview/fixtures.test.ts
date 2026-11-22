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
