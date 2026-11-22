import { useState, type FormEvent } from "react";
import { ApiError } from "./api/client";
import { signIn } from "./api/auth";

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
    <form onSubmit={submit} className="signin">
      <h1>sentrel</h1>
      <label>
        Email
        <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required />
      </label>
      <label>
        Password
        <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} required />
      </label>
      {tenants && (
        <label>
          Tenant
          <select value={tenant} onChange={(e) => setTenant(e.target.value)}>
            {tenants.map((slug) => (
              <option key={slug} value={slug}>
                {slug}
              </option>
            ))}
          </select>
        </label>
      )}
      {error && <p role="alert">{error}</p>}
      <button type="submit" disabled={busy}>
        Sign in
      </button>
    </form>
  );
}
