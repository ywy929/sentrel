import { useEffect, useId, useState } from "react";
import { api } from "./api/client";
import type { components } from "./api/schema";
import { StatusSummary } from "./StatusSummary";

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
  const ids = useId();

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
    <section className="status" aria-label="Site status">
      {error && (
        <p role="alert" className="banner banner-bad">
          {error}
        </p>
      )}
      {status === null ? (
        !error && <p className="placeholder">Loading the site's devices and alarms…</p>
      ) : (
        <>
          {status.truncated && <p className="banner banner-warn">The list is truncated; some rows are not shown.</p>}
          <StatusSummary status={status} />
          <div className="panel">
            <h2 className="panel-title" id={`${ids}-devices`}>
              Devices
            </h2>
            {/* focusable so the keyboard can scroll it */}
            <div className="table-wrap" tabIndex={0} role="region" aria-labelledby={`${ids}-devices`}>
              <table aria-label="Devices">
                <thead>
                  <tr>
                    <th scope="col">Name</th>
                    <th scope="col">Liveness</th>
                    <th scope="col" className="num">
                      Since last report
                    </th>
                    <th scope="col">Zone</th>
                    <th scope="col">In service</th>
                  </tr>
                </thead>
                <tbody>
                  {status.devices.length === 0 && (
                    <tr>
                      <td colSpan={5} className="empty">
                        No devices are registered at this site yet.
                      </td>
                    </tr>
                  )}
                  {status.devices.map((d) => (
                    <tr key={d.id}>
                      <td className="name">{d.name}</td>
                      <td className="liveness" title={d.livenessReason ?? undefined}>
                        <span className={`badge badge-${d.liveness}`}>{d.liveness}</span>
                        {d.livenessReason && (
                          <span className="reason">
                            <span className="reason-dot" aria-hidden="true">
                              ·{" "}
                            </span>
                            {d.livenessReason.replace(/_/g, " ")}
                          </span>
                        )}
                      </td>
                      <td className="num">
                        {d.secondsSinceLastReport === null ? "never" : formatDuration(d.secondsSinceLastReport)}
                      </td>
                      <td className="name">{d.zone?.name ?? "—"}</td>
                      <td className={d.inService ? undefined : "muted"}>{d.inService ? "yes" : "no"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
          <div className="panel">
            <h2 className="panel-title" id={`${ids}-alarms`}>
              Alarms
            </h2>
            <div className="table-wrap" tabIndex={0} role="region" aria-labelledby={`${ids}-alarms`}>
              <table aria-label="Alarms">
                <thead>
                  <tr>
                    <th scope="col">Severity</th>
                    <th scope="col">Room</th>
                    <th scope="col" className="num">
                      Open for
                    </th>
                    <th scope="col">State</th>
                    <th scope="col">Device</th>
                    <th scope="col">Rule</th>
                  </tr>
                </thead>
                <tbody>
                  {status.alarms.length === 0 && (
                    <tr>
                      <td colSpan={6} className="empty">
                        No alarms at this site right now.
                      </td>
                    </tr>
                  )}
                  {status.alarms.map((a) => (
                    <tr key={a.id}>
                      <td>
                        <span className={`badge badge-${a.severity}`}>{a.severity}</span>
                      </td>
                      <td className="name">{a.zone?.name ?? "—"}</td>
                      <td className="num">{formatDuration(a.openForSeconds)}</td>
                      <td className={a.state === "open" ? undefined : "muted"}>{a.state}</td>
                      <td className="name">{a.device?.name ?? "—"}</td>
                      <td className="mono">{a.ruleKey}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}
    </section>
  );
}
