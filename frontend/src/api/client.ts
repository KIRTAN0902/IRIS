/**
 * Typed API client — the ONLY place that talks to the backend.
 * Components never call fetch directly; they use hooks built on this layer.
 *
 * Error contract: the backend returns {"error": {"code", "message"}} on
 * failure. Non-2xx responses throw ApiError carrying that parsed envelope.
 */

import type { ErrorEnvelope } from "@/types/api";

const isCapacitor = typeof window !== "undefined" && Boolean((window as unknown as { Capacitor?: unknown }).Capacitor);
const DEFAULT_API_BASE = isCapacitor ? "https://irisai.runs-on.dev/api" : "/api";
const BASE = import.meta.env.VITE_API_URL?.replace(/\/+$/, "") || DEFAULT_API_BASE;

let cachedAuthToken: string | null = null;
let authTokenPromise: Promise<string> | null = null;
let authRequiredState = false;
let authModalOpenState = false;
const authListeners = new Set<() => void>();

function emitAuthState(): void {
  for (const fn of authListeners) {
    try {
      fn();
    } catch {
      /* ignore listener errors */
    }
  }
}

export function isDesktopShell(): boolean {
  if (typeof window === "undefined") return false;
  return Boolean((window as unknown as { irisDesktop?: { getAuthToken?: () => Promise<string> } }).irisDesktop?.getAuthToken);
}

export function isAuthRequired(): boolean {
  return authRequiredState;
}

export function isAuthModalOpen(): boolean {
  return authModalOpenState;
}

export function markAuthRequired(openModal = true): void {
  if (isDesktopShell()) return;
  const changed = !authRequiredState || (openModal && !authModalOpenState);
  authRequiredState = true;
  if (openModal) authModalOpenState = true;
  if (changed) emitAuthState();
}

export function setAuthModalOpen(open: boolean): void {
  if (authModalOpenState === open) return;
  authModalOpenState = open;
  emitAuthState();
}

export function clearAuthRequired(): void {
  const changed = authRequiredState || authModalOpenState;
  authRequiredState = false;
  authModalOpenState = false;
  if (changed) emitAuthState();
}

export function subscribeAuthState(listener: () => void): () => void {
  authListeners.add(listener);
  return () => {
    authListeners.delete(listener);
  };
}

function readSyncAuthToken(): string {
  if (cachedAuthToken) return cachedAuthToken;
  const envToken = (import.meta.env.VITE_IRIS_API_TOKEN as string | undefined)?.trim();
  if (envToken) {
    cachedAuthToken = envToken;
    return envToken;
  }
  if (typeof window !== "undefined") {
    try {
      const stored = window.sessionStorage?.getItem("iris_api_token")?.trim();
      if (stored) {
        cachedAuthToken = stored;
        return stored;
      }
    } catch {
      // storage unavailable
    }
  }
  return "";
}

export function setIrisAuthToken(token: string): void {
  const clean = (token || "").trim();
  cachedAuthToken = clean || null;
  if (typeof window !== "undefined") {
    try {
      if (clean) window.sessionStorage?.setItem("iris_api_token", clean);
      else window.sessionStorage?.removeItem("iris_api_token");
    } catch {
      // ignore
    }
  }
  if (clean) {
    clearAuthRequired();
  }
}

export async function establishBrowserSession(token: string): Promise<void> {
  const clean = (token || "").trim();
  if (!clean) {
    throw new ApiError(400, "MISSING_TOKEN", "Please paste your IRIS owner token.");
  }
  const resp = await fetch(buildUrl("/auth/session"), {
    method: "POST",
    headers: {
      Authorization: `Bearer ${clean}`,
      "Content-Type": "application/json",
    },
    credentials: "include",
    body: JSON.stringify({ token: clean }),
  });
  if (!resp.ok) {
    throw new ApiError(
      resp.status,
      "UNAUTHORIZED",
      resp.status === 401
        ? "Invalid owner token. Check backend/.iris_local_token or backend/.env."
        : "Could not establish authenticated session.",
    );
  }
  setIrisAuthToken(clean);
}

export async function resolveIrisAuthToken(): Promise<string> {
  const syncToken = readSyncAuthToken();
  if (syncToken) return syncToken;
  if (authTokenPromise) return authTokenPromise;
  const desktopBridge =
    typeof window !== "undefined"
      ? (window as unknown as { irisDesktop?: { getAuthToken?: () => Promise<string> } }).irisDesktop
      : undefined;
  if (desktopBridge?.getAuthToken) {
    authTokenPromise = desktopBridge
      .getAuthToken()
      .then((tok) => {
        const clean = (tok || "").trim();
        if (clean) cachedAuthToken = clean;
        return clean;
      })
      .catch(() => "")
      .finally(() => {
        authTokenPromise = null;
      });
    return authTokenPromise;
  }
  return "";
}

export async function getWsAuthProtocols(): Promise<string[] | undefined> {
  const token = await resolveIrisAuthToken();
  return token ? ["iris-auth", token] : undefined;
}

export function getSyncWsAuthProtocols(): string[] | undefined {
  const token = readSyncAuthToken();
  return token ? ["iris-auth", token] : undefined;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly category: string;
  readonly retryable: boolean;
  readonly recoveryAction?: string;
  readonly requestId?: string;

  constructor(
    status: number,
    code: string,
    message: string,
    options: { category?: string; retryable?: boolean; recoveryAction?: string | null; requestId?: string } = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.category = options.category ?? "request";
    this.retryable = options.retryable ?? false;
    this.recoveryAction = options.recoveryAction ?? undefined;
    this.requestId = options.requestId;
  }
}

export type QueryValue = string | number | boolean | null | undefined;

function buildUrl(path: string, query?: Record<string, QueryValue>): string {
  const url = `${BASE}${path}`;
  if (!query) return url;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== null && value !== undefined && value !== "") {
      params.set(key, String(value));
    }
  }
  const qs = params.toString();
  return qs ? `${url}?${qs}` : url;
}

async function request<T>(
  method: "GET" | "POST" | "PATCH" | "PUT" | "DELETE",
  path: string,
  opts: {
    query?: Record<string, QueryValue>;
    body?: unknown;
    /** Send this Blob as-is (e.g. recorded audio) instead of a JSON body. */
    blob?: Blob;
    /** Return the response body as a Blob (e.g. audio) instead of JSON. */
    asBlob?: boolean;
    /** Return the raw Response so its body can be read as a stream. */
    asStream?: boolean;
    /** Per-request deadline; defaults to 90 seconds for AI/provider-backed routes. */
    timeoutMs?: number;
    /** Optional custom headers. */
    headers?: Record<string, string>;
  } = {},
): Promise<T> {
  let response: Response;
  const controller = new AbortController();
  const timeoutMs = opts.timeoutMs ?? 90_000;
  const timeoutId = globalThis.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const json = opts.body !== undefined;
    const baseHeaders: Record<string, string> = {};
    const authToken = await resolveIrisAuthToken();
    if (authToken) {
      baseHeaders["Authorization"] = `Bearer ${authToken}`;
    }
    if (json) {
      baseHeaders["Content-Type"] = "application/json";
    } else if (opts.blob) {
      baseHeaders["Content-Type"] = opts.blob.type || "application/octet-stream";
    }
    const combinedHeaders = opts.headers ? { ...baseHeaders, ...opts.headers } : baseHeaders;
    response = await fetch(buildUrl(path, opts.query), {
      method,
      headers: Object.keys(combinedHeaders).length > 0 ? combinedHeaders : undefined,
      body: opts.blob ?? (json ? JSON.stringify(opts.body) : undefined),
      signal: controller.signal,
    });
  } catch {
    globalThis.clearTimeout(timeoutId);
    // Network-level failure (backend down, DNS, CORS).
    if (controller.signal.aborted) {
      throw new ApiError(0, "TIMEOUT", "The request timed out.", {
        category: "timeout",
        retryable: true,
        recoveryAction: "Check the connection and retry. If this changed data, check its status first.",
      });
    }
    throw new ApiError(0, "NETWORK_ERROR", "Cannot reach the IRIS backend.", {
      category: "network",
      retryable: true,
      recoveryAction: "Check the connection and retry.",
    });
  }

  try {
    if (response.status === 204) return undefined as T;
    if (opts.asBlob && response.ok) return (await response.blob()) as T;
    if (opts.asStream && response.ok) return response as T;

    let data: unknown = null;
    try {
      data = await response.json();
    } catch {
      if (controller.signal.aborted) throw new Error("request aborted while reading the response");
      // fallthrough: empty or non-JSON body
    }

    if (!response.ok) {
      if (response.status === 401 && path !== "/auth/session") {
        markAuthRequired(true);
      }
      const envelope = data as Partial<ErrorEnvelope> | null;
      const err = envelope?.error;
      throw new ApiError(
        response.status,
        err?.code ?? `HTTP_${response.status}`,
        err?.message ?? "The request failed.",
        {
          category: err?.category,
          retryable: err?.retryable,
          recoveryAction: err?.recovery_action,
          requestId: err?.correlation_id ?? response.headers.get("X-Request-ID") ?? undefined,
        },
      );
    }
    return data as T;
  } catch (cause) {
    if (controller.signal.aborted && !(cause instanceof ApiError)) {
      throw new ApiError(0, "TIMEOUT", "The request timed out.", {
        category: "timeout",
        retryable: true,
        recoveryAction: "Check the connection and retry. If this changed data, check its status first.",
      });
    }
    throw cause;
  } finally {
    globalThis.clearTimeout(timeoutId);
  }
}

export const api = {
  get: <T>(path: string, query?: Record<string, QueryValue>) => request<T>("GET", path, { query }),
  post: <T>(
    path: string,
    body?: unknown,
    optionsOrQuery?: Record<string, QueryValue> | { query?: Record<string, QueryValue>; headers?: Record<string, string> },
  ) => {
    if (optionsOrQuery && ("query" in optionsOrQuery || "headers" in optionsOrQuery)) {
      const opts = optionsOrQuery as { query?: Record<string, QueryValue>; headers?: Record<string, string> };
      return request<T>("POST", path, { body, query: opts.query, headers: opts.headers });
    }
    return request<T>("POST", path, { body, query: optionsOrQuery as Record<string, QueryValue> | undefined });
  },
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, { body }),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, { body }),
  delete: <T>(path: string) => request<T>("DELETE", path),
  /** POST a raw Blob (e.g. audio) and parse the JSON reply. */
  postBlob: <T>(path: string, blob: Blob) => request<T>("POST", path, { blob }),
  /** POST JSON and receive a Blob (e.g. audio). */
  postForBlob: (path: string, body: unknown) => request<Blob>("POST", path, { body, asBlob: true }),
  /** POST JSON and receive the raw Response, to read a streamed body as it arrives. */
  postForStream: (path: string, body: unknown) => request<Response>("POST", path, { body, asStream: true }),
};
