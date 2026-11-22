import { getToken, handleUnauthorized } from "./auth";

export class ApiError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly status: number,
    readonly details: unknown = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export type ApiInit = RequestInit & { json?: unknown; auth?: boolean };

/** Typed fetch over the API: adds the bearer, maps the error envelope, and sends any 401 to sign-in. */
export async function api<T>(path: string, init: ApiInit = {}): Promise<T> {
  const { json, auth = true, ...rest } = init;
  const headers = new Headers(rest.headers);
  if (json !== undefined) headers.set("Content-Type", "application/json");
  const token = auth ? getToken() : null;
  if (token) headers.set("Authorization", `Bearer ${token}`);

  const response = await fetch(path, {
    ...rest,
    headers,
    body: json !== undefined ? JSON.stringify(json) : rest.body,
  });
  if (response.status === 401 && auth) handleUnauthorized(token);
  if (!response.ok) throw await toApiError(response);
  return (await response.json()) as T;
}

async function toApiError(response: Response): Promise<ApiError> {
  try {
    const { error } = await response.json();
    return new ApiError(error.code, error.message, response.status, error.details ?? null);
  } catch {
    return new ApiError("unknown_error", response.statusText || "Request failed", response.status);
  }
}
