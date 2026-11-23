import type { components } from "./api/schema";

type SiteStatus = components["schemas"]["SiteStatus"];
type Liveness = SiteStatus["devices"][number]["liveness"];
type AlarmState = SiteStatus["alarms"][number]["state"];

/**
 * Counts from the status already in memory, as the assistant's site_overview counts them: liveness
 * among in-service devices, out-of-service devices on their own, and alarms open and shelved.
 * Makes no request.
 */
export function StatusSummary({ status }: { status: SiteStatus }) {
  const inService = status.devices.filter((d) => d.inService);
  const devices = (liveness: Liveness) => inService.filter((d) => d.liveness === liveness).length;
  const alarms = (state: AlarmState) => status.alarms.filter((a) => a.state === state).length;
  const items = [
    { label: "Reporting", value: devices("reporting"), tone: "ok" },
    { label: "Silent", value: devices("silent"), tone: "bad" },
    { label: "Unknown", value: devices("unknown"), tone: null },
    { label: "Out of service", value: status.devices.length - inService.length, tone: null },
    { label: "Open alarms", value: alarms("open"), tone: "bad" },
    { label: "Shelved", value: alarms("shelved"), tone: null },
  ];
  return (
    <section aria-label="Summary">
      <dl className="summary">
        {items.map((item) => (
          <div key={item.label} className={item.tone && item.value > 0 ? `stat stat-${item.tone}` : "stat"}>
            <dt>{item.label}</dt>
            <dd>{item.value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
