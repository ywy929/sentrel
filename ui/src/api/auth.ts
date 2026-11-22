import { api } from "./client";
import type { components } from "./schema";

const TOKEN_KEY = "sentrel.token";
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
  listeners.forEach((listener) => listener());
}

/** Called by the client on any 401: the token is gone, so go back to sign-in. */
export function handleUnauthorized(): void {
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
