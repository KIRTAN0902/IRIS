import type {
  GraphResponse,
  GraphSearchResponse,
  NodeDetailResponse,
  TelemetryResponse,
} from "../types/brain";

const API_BASE = import.meta.env.VITE_IRIS_API_BASE || "";

let cachedBrainToken: string | null = null;

async function resolveBrainAuthToken(): Promise<string> {
  if (cachedBrainToken) return cachedBrainToken;
  const envToken = (import.meta.env.VITE_IRIS_API_TOKEN as string | undefined)?.trim();
  if (envToken) {
    cachedBrainToken = envToken;
    return envToken;
  }
  if (typeof window !== "undefined") {
    const desktopBridge = (window as unknown as { irisDesktop?: { getAuthToken?: () => Promise<string> } }).irisDesktop;
    if (desktopBridge?.getAuthToken) {
      try {
        const tok = (await desktopBridge.getAuthToken())?.trim();
        if (tok) {
          cachedBrainToken = tok;
          return tok;
        }
      } catch {
        // ignore bridge errors
      }
    }
    try {
      const stored = window.sessionStorage?.getItem("iris_api_token")?.trim();
      if (stored) {
        cachedBrainToken = stored;
        return stored;
      }
    } catch {
      // ignore storage errors
    }
  }
  return "";
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const token = await resolveBrainAuthToken();
  const authHeaders: Record<string, string> = token ? { Authorization: `Bearer ${token}` } : {};
  const resp = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { Accept: "application/json", ...authHeaders, ...(init?.headers || {}) },
  });
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status} for ${path}`);
  }
  return (await resp.json()) as T;
}

export function fetchGraph(params: {
  includeSuperseded: boolean;
  includeExecution: boolean;
  includeSleeping?: boolean;
  expandProjectExecution?: string | null;
  project?: string | null;
  nodeTypes?: string[];
  limit?: number;
}): Promise<GraphResponse> {
  const qs = new URLSearchParams();
  qs.set("include_superseded", String(params.includeSuperseded));
  qs.set("include_execution", String(params.includeExecution));
  if (params.includeSleeping !== undefined) {
    qs.set("include_sleeping", String(params.includeSleeping));
  }
  if (params.expandProjectExecution) {
    qs.set("expand_project_execution", params.expandProjectExecution);
  }
  if (params.project) qs.set("project", params.project);
  if (params.nodeTypes && params.nodeTypes.length > 0) {
    qs.set("node_types", params.nodeTypes.join(","));
  }
  if (params.limit) qs.set("limit", String(params.limit));
  return requestJson<GraphResponse>(`/api/brain/graph?${qs.toString()}`);
}

export function fetchNodeDetail(nodeId: string): Promise<NodeDetailResponse> {
  return requestJson<NodeDetailResponse>(`/api/brain/graph/node/${encodeURIComponent(nodeId)}`);
}

export function archiveNode(nodeId: string): Promise<{ ok: boolean; id: string; status: string }> {
  return requestJson<{ ok: boolean; id: string; status: string }>(
    `/api/brain/graph/node/${encodeURIComponent(nodeId)}/archive`,
    { method: "POST" }
  );
}

export type NodeLifecycleStatus = "active" | "sleeping" | "tentative" | "archived";

export function patchNode(
  nodeId: string,
  body: {
    title?: string;
    summary?: string;
    status?: NodeLifecycleStatus;
    reason?: string;
  }
): Promise<{ ok: boolean; action: string; node: Record<string, unknown> }> {
  return requestJson<{ ok: boolean; action: string; node: Record<string, unknown> }>(
    `/api/brain/graph/node/${encodeURIComponent(nodeId)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }
  );
}

export function searchGraph(
  q: string,
  project?: string | null,
  limit = 12
): Promise<GraphSearchResponse> {
  const qs = new URLSearchParams({ q, limit: String(limit) });
  if (project) qs.set("project", project);
  return requestJson<GraphSearchResponse>(`/api/brain/graph/search?${qs.toString()}`);
}

export function fetchTelemetry(): Promise<TelemetryResponse> {
  return requestJson<TelemetryResponse>("/api/brain/graph/telemetry");
}
