import { useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import {
  getWsAuthProtocols,
  isAuthRequired,
  isDesktopShell,
  markAuthRequired,
  subscribeAuthState,
} from "@/api/client";
import { useLensStore, type IrisLens } from "@/stores/lensStore";

interface IrisDesktopNavBridge {
  focusWindow?: () => Promise<boolean> | void;
  openBrainObservatory?: (focus?: string) => Promise<boolean> | void;
  openAgyDrawer?: () => Promise<boolean> | void;
}

const VALID_LENSES = new Set<IrisLens>(["home", "studio", "horizon", "fleet", "vault"]);
const VALID_HORIZON_TABS = new Set([
  "overview",
  "priorities",
  "schedule",
  "routines",
  "projects",
  "finance",
  "fitness",
  "diary",
]);
const VALID_VAULT_TABS = new Set(["graph", "vault", "memories", "mesh"]);

function getDesktopBridge(): IrisDesktopNavBridge | undefined {
  if (typeof window === "undefined") return undefined;
  return (window as unknown as { irisDesktop?: IrisDesktopNavBridge }).irisDesktop;
}

export interface IrisStateChangedEvent {
  type: "iris_state_changed";
  domains?: string[];
  conversation_id?: number | null;
  summary?: string;
  source?: string;
  ts?: number;
}

export interface IrisNavigateEvent {
  type: "iris_navigate";
  target?: string;
  lens?: string;
  tab?: string;
  route?: string;
  params?: Record<string, string | number>;
  source?: string;
}

export interface IrisApprovalEvent {
  type: "approval_requested" | "approval_resolved";
  approval_id?: string;
  kind?: string;
  conversation_id?: number | null;
  summary?: string;
  approved?: boolean;
}

type IrisBusEvent =
  | IrisStateChangedEvent
  | IrisNavigateEvent
  | IrisApprovalEvent
  | { type: "events_ready" | "ping" | "pong"; ts?: number };

function isLocalhostHost(): boolean {
  if (typeof window === "undefined") return false;
  const h = window.location.hostname;
  return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]";
}

function getIrisEventsWsUrl(): string {
  const base = import.meta.env.VITE_API_URL?.replace(/\/+$/, "");
  if (base && base.startsWith("http")) {
    const wsBase = base.replace(/^http/, "ws");
    return wsBase.endsWith("/api") ? `${wsBase}/events` : `${wsBase}/api/events`;
  }
  if (
    typeof window !== "undefined" &&
    (window.location.protocol.startsWith("iris") ||
      window.location.protocol === "file:" ||
      !window.location.host ||
      window.location.host === "app")
  ) {
    return "ws://127.0.0.1:8000/api/events";
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const apiPath = base ? (base.endsWith("/api") ? base : `${base}/api`) : "/api";
  return `${proto}//${window.location.host}${apiPath}/events`;
}

function queryKeysForDomain(domain: string, conversationId?: number | null): QueryKey[] {
  switch (domain.toLowerCase()) {
    case "chat":
      return conversationId && conversationId > 0
        ? [["chat-conversations"], ["chat-conversation", conversationId]]
        : [["chat-conversations"], ["chat-conversation"]];
    case "tasks":
      return [
        ["tasks"],
        ["priorities"],
        ["intelligence-today"],
        ["intelligence-attention"],
        ["ai-recommendation"],
        ["assistant"],
        ["analytics-productivity"],
        ["analytics-time"],
      ];
    case "goals":
      return [["goals"], ["intelligence-today"], ["assistant"]];
    case "projects":
      return [["projects"], ["coding-projects"], ["intelligence-today"]];
    case "schedule":
      return [
        ["time-blocks"],
        ["calendar-events"],
        ["availability"],
        ["intelligence-recurring-schedules"],
        ["intelligence-today"],
        ["assistant"],
        ["ai-recommendation"],
      ];
    case "reminders":
      return [
        ["intelligence-today"],
        ["intelligence-attention"],
        ["assistant"],
        ["assistant-briefing"],
        ["time-blocks"],
      ];
    case "focus":
      return [["focus"], ["assistant"], ["analytics-time"], ["analytics-productivity"]];
    case "reviews":
      return [["reviews"], ["assistant"]];
    case "startup":
      return [
        ["startup"],
        ["leads"],
        ["outreach"],
        ["experiments"],
        ["analytics-startup"],
        ["startup-trends"],
        ["intelligence-today"],
      ];
    case "finance":
      return [["finance"], ["assistant"]];
    case "diary":
      return [["diary-entries"], ["diary-summary"]];
    case "habits":
      return [["habits"], ["assistant"], ["intelligence-today"]];
    case "workouts":
    case "fitness":
      return [
        ["fitness"],
        ["fitness", "today"],
        ["fitness", "routines"],
        ["fitness", "muscle-map"],
        ["fitness", "overview"],
        ["fitness", "body-weight"],
        ["fitness", "sessions"],
        ["workouts"],
        ["habits"],
        ["assistant"],
      ];
    case "brain":
    case "memory":
      return [
        ["memories"],
        ["knowledge-overview"],
        ["knowledge-nodes"],
        ["knowledge-node"],
        ["knowledge-graph"],
        ["knowledge-claims"],
        ["knowledge-notes"],
        ["knowledge-note"],
        ["knowledge-history"],
        ["knowledge-insights"],
        ["knowledge-health"],
        ["assistant"],
      ];
    case "nudges":
    case "briefings":
      return [
        ["assistant-briefing"],
        ["assistant"],
        ["intelligence-today"],
        ["intelligence-attention"],
        ["intelligence-signals"],
      ];
    case "coworkers":
      return [["coworkers"], ["coworker-approvals"], ["assistant"]];
    case "computer":
      return [["computer-status"], ["assistant"]];
    default:
      return [];
  }
}

/**
 * Subscribe once at AppShell level to `WS /api/events` (authenticated via
 * Security Pass 1 subprotocol `["iris-auth", token]`) and invalidate affected
 * TanStack Query caches in real time across every open lens/page.
 */
export function useIrisEvents(): void {
  const queryClient = useQueryClient();
  const navigate = useNavigate();

  useEffect(() => {
    if (typeof WebSocket === "undefined") return;

    let active = true;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let backoffMs = 1000;
    const pendingTimers = new Map<string, ReturnType<typeof setTimeout>>();

    const scheduleInvalidate = (queryKey: QueryKey) => {
      const sig = JSON.stringify(queryKey);
      if (pendingTimers.has(sig)) return;
      const timer = setTimeout(() => {
        pendingTimers.delete(sig);
        if (!active) return;
        void queryClient.invalidateQueries({ queryKey });
      }, 120);
      pendingTimers.set(sig, timer);
    };

    const scheduleReconnect = (delayMs?: number) => {
      if (!active) return;
      if (retryTimer) clearTimeout(retryTimer);
      const wait = delayMs ?? backoffMs;
      backoffMs = Math.min(15_000, Math.round(backoffMs * 1.8));
      retryTimer = setTimeout(() => {
        void connect();
      }, wait);
    };

    const connect = async () => {
      if (!active) return;
      if (isAuthRequired() && !isDesktopShell()) return;
      try {
        const authProtocols = await getWsAuthProtocols();
        if (!active) return;
        // On remote/non-loopback browser origins without a token, wait until owner unlocks via AuthUnlockModal.
        // On localhost or desktop shell, connect directly so trusted-loopback + Origin guard can authenticate.
        if (!authProtocols && !isDesktopShell() && !isLocalhostHost()) {
          markAuthRequired(false);
          return;
        }
        const url = getIrisEventsWsUrl();
        ws = authProtocols ? new WebSocket(url, authProtocols) : new WebSocket(url);

        ws.onopen = () => {
          backoffMs = 1000;
        };

        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data)) as IrisBusEvent;
            if (!msg || typeof msg !== "object") return;

            if (msg.type === "events_ready") {
              backoffMs = 1000;
              return;
            }
            if (msg.type === "ping") {
              if (ws && ws.readyState === WebSocket.OPEN) {
                ws.send(JSON.stringify({ type: "pong" }));
              }
              return;
            }
            if (msg.type === "iris_state_changed") {
              const domains = Array.isArray(msg.domains) ? msg.domains : [];
              for (const dom of domains) {
                for (const qk of queryKeysForDomain(dom, msg.conversation_id)) {
                  scheduleInvalidate(qk);
                }
              }
              return;
            }
            if (msg.type === "iris_navigate") {
              const desktop = getDesktopBridge();
              const target = (msg.target || "").toLowerCase();
              const store = useLensStore.getState();

              if (target === "brain_observatory") {
                const focusRaw = msg.params?.focus;
                const focus = typeof focusRaw === "string" && focusRaw.trim() ? focusRaw.trim() : undefined;
                if (desktop?.openBrainObservatory) {
                  void desktop.openBrainObservatory(focus);
                } else if (typeof window !== "undefined") {
                  const obsUrl = focus
                    ? `http://127.0.0.1:5179?focus=${encodeURIComponent(focus)}`
                    : "http://127.0.0.1:5179";
                  window.open(obsUrl, "_blank", "noopener,noreferrer");
                }
                return;
              }

              if (target === "drawer") {
                const drawer = String(msg.params?.drawer ?? msg.tab ?? "").toLowerCase();
                if (drawer === "settings_overlay") {
                  store.setSettingsOpen(true);
                } else if (drawer === "history_drawer") {
                  store.setHistoryDrawerOpen(true);
                } else if (drawer === "studio_inspector") {
                  store.setStudioInspectorOpen(true);
                } else if (drawer === "agy_drawer") {
                  if (desktop?.openAgyDrawer) {
                    void desktop.openAgyDrawer();
                  } else {
                    navigate("/agy");
                  }
                }
                void desktop?.focusWindow?.();
                return;
              }

              if (target === "lens" || target === "route") {
                const lens = (msg.lens || "").toLowerCase() as IrisLens;
                if (VALID_LENSES.has(lens)) {
                  store.setActiveLens(lens);
                  const tab = (msg.tab || "").toLowerCase();
                  if (lens === "horizon" && VALID_HORIZON_TABS.has(tab)) {
                    store.setHorizonTab(
                      tab as "overview" | "priorities" | "schedule" | "routines" | "projects" | "finance" | "fitness" | "diary",
                    );
                  } else if (lens === "vault" && VALID_VAULT_TABS.has(tab)) {
                    store.setVaultTab(tab as "graph" | "vault" | "memories" | "mesh");
                  }
                }
                if (typeof msg.route === "string" && msg.route.startsWith("/")) {
                  navigate(msg.route);
                }
                void desktop?.focusWindow?.();
                return;
              }
              return;
            }
            if (msg.type === "approval_requested" || msg.type === "approval_resolved") {
              scheduleInvalidate(["approvals", "pending"]);
              scheduleInvalidate(["coworker-approvals"]);
              if (msg.conversation_id && msg.conversation_id > 0) {
                scheduleInvalidate(["chat-conversation", msg.conversation_id]);
              }
              if (msg.type === "approval_resolved" && msg.kind === "memory_plan") {
                for (const qk of queryKeysForDomain("memory", msg.conversation_id)) {
                  scheduleInvalidate(qk);
                }
              }
              return;
            }
          } catch {
            // Ignore malformed event frames
          }
        };

        ws.onclose = (ev) => {
          ws = null;
          if (!active) return;
          if (ev.code === 4401) {
            markAuthRequired(true);
            return;
          }
          if (ev.code === 4403) {
            return;
          }
          scheduleReconnect();
        };

        ws.onerror = () => {
          try {
            ws?.close();
          } catch {
            // Ignore close errors
          }
        };
      } catch {
        scheduleReconnect();
      }
    };

    void connect();

    // Automatically reconnect as soon as the user unlocks a browser session
    const unsubscribeAuth = subscribeAuthState(() => {
      if (!active) return;
      if (!isAuthRequired() && !ws) {
        backoffMs = 1000;
        if (retryTimer) {
          clearTimeout(retryTimer);
          retryTimer = null;
        }
        void connect();
      }
    });

    return () => {
      active = false;
      unsubscribeAuth();
      if (retryTimer) clearTimeout(retryTimer);
      for (const t of pendingTimers.values()) clearTimeout(t);
      pendingTimers.clear();
      try {
        ws?.close();
      } catch {
        // Ignore close errors
      }
      ws = null;
    };
  }, [navigate, queryClient]);
}
