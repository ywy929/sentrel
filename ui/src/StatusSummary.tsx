import type { components } from "./api/schema";

type SiteStatus = components["schemas"]["SiteStatus"];

/** Counts from the status already in memory: devices by liveness, alarms open and shelved. Makes no request. */
export function StatusSummary({ status }: { status: SiteStatus }) {
  const devices = (liveness: string) => status.devices.filter((d) => d.liveness === liveness).length;
  const alarms = (state: string) => status.alarms.filter((a) => a.state === state).length;
  const items = [
    { label: "Reporting", value: devices("reporting"), tone: "ok" },
    { label: "Silent", value: devices("silent"), tone: "bad" },
    { label: "Unknown", value: devices("unknown"), tone: "neutral" },
    { label: "Open alarms", value: alarms("open"), tone: "bad" },
    { label: "Shelved", value: alarms("shelved"), tone: "neutral" },
  ];
  return (
    <dl className="summary" aria-label="Summary">
      {items.map((item) => (
        <div key={item.label} className={`stat${item.value > 0 ? ` stat-${item.tone}` : ""}`}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}
