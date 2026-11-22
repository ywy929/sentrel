import { useState, type FormEvent } from "react";
import { ApiError } from "./api/client";
import { signIn } from "./api/auth";
import { Mark } from "./Mark";

export function SignIn({ onSignedIn }: { onSignedIn: () => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [tenants, setTenants] = useState<string[] | null>(null);
  const [tenant, setTenant] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await signIn(email, password, tenants ? tenant : undefined);
      onSignedIn();
    } catch (err) {
      if (err instanceof ApiError && err.code === "tenant_required") {
        const slugs = (err.details as { tenants?: string[] } | null)?.tenants ?? [];
        setTenants(slugs);
        setTenant(slugs[0] ?? "");
      } else {
        setError(err instanceof Error ? err.message : "Sign-in failed");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="signin-page" id="main">
      <form onSubmit={submit} className="signin">
        <div className="signin-head">
          <Mark />
          <h1>sentrel</h1>
        </div>
        <p className="signin-lede">Sign in to see your sites, devices and alarms.</p>
        <label className="field">
          Email
          <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required />
        </label>
        <label className="field">
          Password
          <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} required />
        </label>
        {tenants && (
          <>
            <p className="hint">Choose one of this account's tenants.</p>
            <label className="field">
              Tenant
              <select value={tenant} onChange={(e) => setTenant(e.target.value)}>
                {tenants.map((slug) => (
                  <option key={slug} value={slug}>
                    {slug}
                  </option>
                ))}
              </select>
            </label>
          </>
        )}
        {error && (
          <p role="alert" className="banner banner-bad">
            {error}
          </p>
        )}
        <button type="submit" className="button-primary" disabled={busy}>
          Sign in
        </button>
      </form>
    </main>
  );
}
