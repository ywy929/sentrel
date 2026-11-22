import { useEffect, useState } from "react";
import { SITE_KEY } from "./api/auth";
import { api } from "./api/client";
import type { components } from "./api/schema";

type Site = components["schemas"]["SiteOut"];
type SitePage = components["schemas"]["Page_SiteOut_"];

function storedSite(): string | null {
  try {
    return sessionStorage.getItem(SITE_KEY);
  } catch {
    return null;
  }
}

async function listSites(): Promise<Site[]> {
  const sites: Site[] = [];
  let cursor: string | null = null;
  do {
    const query = new URLSearchParams({ limit: "200" });
    if (cursor) query.set("cursor", cursor);
    const page = await api<SitePage>(`/api/v1/sites?${query}`);
    sites.push(...page.items);
    cursor = page.nextCursor ?? null;
  } while (cursor);
  return sites;
}

/** Restores the stored site if still listed, auto-selects a lone site, otherwise lets the user choose. */
export function SitePicker({ value, onChange }: { value: string | null; onChange: (id: string) => void }) {
  const [sites, setSites] = useState<Site[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    listSites().then(
      (list) => {
        if (cancelled) return;
        setSites(list);
        if (value !== null) return;
        const stored = storedSite();
        const pick = list.find((s) => s.id === stored) ?? (list.length === 1 ? list[0] : undefined);
        if (pick) onChange(pick.id);
      },
      (err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "Could not load sites");
      },
    );
    return () => {
      cancelled = true;
    };
    // Runs once per mount: the rule applies to the first load only.
  }, []);

  function choose(id: string) {
    try {
      sessionStorage.setItem(SITE_KEY, id);
    } catch {
      // storage unavailable: the choice just won't survive a reload
    }
    onChange(id);
  }

  if (error)
    return (
      <p role="alert" className="site-picker site-picker-error">
        {error}
      </p>
    );
  if (sites === null) return <span className="site-picker muted">Loading sites…</span>;
  if (sites.length === 0) return <span className="site-picker muted">No sites on this account</span>;
  return (
    <label className="site-picker">
      <span className="site-picker-label">Site</span>
      <select value={value ?? ""} onChange={(e) => choose(e.target.value)}>
        {value === null && <option value="">Choose a site</option>}
        {sites.map((site) => (
          <option key={site.id} value={site.id}>
            {site.name}
          </option>
        ))}
      </select>
    </label>
  );
}
