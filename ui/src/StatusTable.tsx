import { useEffect, useState } from "react";
import { api } from "./api/client";
import type { components } from "./api/schema";

type SiteStatus = components["schemas"]["SiteStatus"];

const POLL_MS = 15_000;

export function formatDuration(totalSeconds: number): string {
  const h = Math.floor(totalSeconds / 3600);
  const m = Math.floor((totalSeconds % 3600) / 60);
  const s = totalSeconds % 60;
  const parts: string[] = [];
  if (h > 0) parts.push(`${h}h`);
  if (h > 0 || m > 0) parts.push(`${m}m`);
  parts.push(`${s}s`);
  return parts.join(" ");
}

/** Polls the site status every 15 s, paused while the tab is hidden. */
export function StatusTable({ siteId }: { siteId: string }) {
  const [status, setStatus] = useState<SiteStatus | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    let seq = 0;
    let inFlight: AbortController | null = null;
    setStatus(null);
    setError(null);

    // One request at a time: a new load aborts the previous one, and only the newest applies.
    async function load() {
      inFlight?.abort();
      const controller = new AbortController();
      inFlight = controller;
      const mine = ++seq;
      try {
        const next = await api<SiteStatus>(`/api/v1/sites/${siteId}/status`, {
          signal: controller.signal,
        });
        if (cancelled || mine !== seq) return;
        setStatus(next);
        setError(null);
      } catch (err) {
        if (cancelled || mine !== seq) return;
        setError(err instanceof Error ? err.message : "Could not load status");
      }
    }

    void load();
    const timer = setInterval(() => {
      if (!document.hidden) void load();
    }, POLL_MS);
    const onVisible = () => {
      if (!document.hidden) void load();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      cancelled = true;
      inFlight?.abort();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [siteId]);

  return (
    <section>
      {error && <p role="alert">{error}</p>}
      {status === null ? (
        !error && <p>Loading…</p>
      ) : (
        <>
          <h2>Devices</h2>
          <table aria-label="Devices">
            <thead>
              <tr>
                <th>Name</th>
                <th>Zone</th>
                <th>Liveness</th>
                <th>Since report</th>
                <th>In service</th>
              </tr>
            </thead>
            <tbody>
              {status.devices.map((d) => (
                <tr key={d.id}>
                  <td>{d.name}</td>
                  <td>{d.zone?.name ?? "—"}</td>
                  <td title={d.livenessReason ?? undefined}>{d.liveness}</td>
                  <td>{d.secondsSinceLastReport === null ? "never" : `${d.secondsSinceLastReport}s`}</td>
                  <td>{d.inService ? "yes" : "no"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <h2>Alarms</h2>
          <table aria-label="Alarms">
            <thead>
              <tr>
                <th>Severity</th>
                <th>Room</th>
                <th>Device</th>
                <th>Rule</th>
                <th>State</th>
                <th>Open for</th>
              </tr>
            </thead>
            <tbody>
              {status.alarms.map((a) => (
                <tr key={a.id}>
                  <td>{a.severity}</td>
                  <td>{a.zone?.name ?? "—"}</td>
                  <td>{a.device?.name ?? "—"}</td>
                  <td>{a.ruleKey}</td>
                  <td>{a.state}</td>
                  <td>{formatDuration(a.openForSeconds)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {status.truncated && <p>The list is truncated; some rows are not shown.</p>}
        </>
      )}
    </section>
  );
}
