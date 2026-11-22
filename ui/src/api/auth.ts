import { api } from "./client";
import type { components } from "./schema";

const TOKEN_KEY = "sentrel.token";
export const SITE_KEY = "sentrel.site";
const listeners = new Set<() => void>();

function storage(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

/** The one place the token is read. */
export function getToken(): string | null {
  return storage()?.getItem(TOKEN_KEY) ?? null;
}

export function onSignedOut(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function signOut(): void {
  storage()?.removeItem(TOKEN_KEY);
  storage()?.removeItem(SITE_KEY);
  listeners.forEach((listener) => listener());
}

/**
 * Called by the client on a 401. `usedToken` is the token the failed request carried; if the
 * session has since changed (a newer sign-in), the late 401 is ignored.
 */
export function handleUnauthorized(usedToken: string | null): void {
  if (getToken() !== usedToken) return;
  signOut();
}

export async function signIn(email: string, password: string, tenant?: string): Promise<void> {
  const body: components["schemas"]["LoginRequest"] = { email, password, tenant };
  const result = await api<components["schemas"]["LoginResponse"]>("/api/v1/auth/login", {
    method: "POST",
    json: body,
    auth: false,
  });
  storage()?.setItem(TOKEN_KEY, result.accessToken);
}
