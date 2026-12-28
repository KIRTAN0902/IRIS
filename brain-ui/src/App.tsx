import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  Compass,
  GitBranch,
  Layers,
  RotateCcw,
  Search,
  SlidersHorizontal,
  Sparkles,
  X,
} from "lucide-react";
import {
  archiveNode,
  fetchGraph,
  fetchNodeDetail,
  fetchTelemetry,
  patchNode,
  searchGraph,
  type NodeLifecycleStatus,
} from "./api/brainApi";
import { CosmosCanvas, type CosmosCanvasHandle } from "./components/CosmosCanvas";
import { SynapseInspector } from "./components/SynapseInspector";
import type {
  ColorByMode,
  CommunityInfo,
  GraphEdge,
  GraphMeta,
  GraphNode,
  LayoutMode,
  NodeDetailResponse,
  PhysicsSettings,
  SearchMatch,
  TelemetryResponse,
} from "./types/brain";
import { getCommunityColor, ONTOLOGY_COLORS } from "./types/brain";

type ActivePopover = null | "search" | "filters" | "ops";
type OpsTab = "handoffs" | "checkpoints" | "cursors" | "audit";

export default function App() {
  const canvasRef = useRef<CosmosCanvasHandle | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const [online, setOnline] = useState(true);
  const [nodes, setNodes] = useState<GraphNode[]>([]);
  const [edges, setEdges] = useState<GraphEdge[]>([]);
  const [communities, setCommunities] = useState<CommunityInfo[]>([]);
  const [meta, setMeta] = useState<GraphMeta | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryResponse | null>(null);

  const [layoutMode, setLayoutMode] = useState<LayoutMode>("constellation");
  const [colorBy, setColorBy] = useState<ColorByMode>("cluster");
  const [includeExecution, setIncludeExecution] = useState(false);
  const [expandProjectExecution, setExpandProjectExecution] = useState<string | null>(null);
  const [includeSuperseded, setIncludeSuperseded] = useState(false);
  const [includeSleeping, setIncludeSleeping] = useState(true);
  const [showLabels, setShowLabels] = useState(false);
  const [showRelations, setShowRelations] = useState(false);
  const [hiddenClasses, setHiddenClasses] = useState<Set<string>>(new Set());
  const [physics, setPhysics] = useState<PhysicsSettings>({
    repelForce: -165,
    linkDistance: 72,
    centerGravity: 0.06,
  });

  const [activePopover, setActivePopover] = useState<ActivePopover>(null);
  const [opsTab, setOpsTab] = useState<OpsTab>("handoffs");

  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [nodeDetail, setNodeDetail] = useState<NodeDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [searchQuery, setSearchQuery] = useState("");
  const [searchMatches, setSearchMatches] = useState<SearchMatch[]>([]);
  const [searching, setSearching] = useState(false);
  const [highlightNodeIds, setHighlightNodeIds] = useState<Set<string>>(new Set());
  const [highlightEdgeIds, setHighlightEdgeIds] = useState<Set<string>>(new Set());

  const loadAll = useCallback(async () => {
    try {
      const [g, t] = await Promise.all([
        fetchGraph({
          includeSuperseded,
          includeExecution,
          includeSleeping,
          expandProjectExecution,
        }),
        fetchTelemetry(),
      ]);
      setNodes(g.nodes);
      setEdges(g.edges);
      setCommunities(g.communities || []);
      setMeta(g.meta);
      setTelemetry(t);
      setOnline(true);
    } catch {
      setOnline(false);
    }
  }, [includeSuperseded, includeExecution, includeSleeping, expandProjectExecution]);

  const loadAllRef = useRef(loadAll);
  loadAllRef.current = loadAll;

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  // Subscribe to authenticated `WS /api/events` for live Brain v2 / Memory updates
  useEffect(() => {
    if (typeof WebSocket === "undefined") return;

    let active = true;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let refreshTimer: ReturnType<typeof setTimeout> | null = null;
    let backoffMs = 1000;

    const resolveToken = async (): Promise<string> => {
      const envTok = (import.meta.env.VITE_IRIS_API_TOKEN as string | undefined)?.trim();
      if (envTok) return envTok;
      const desktopBridge = (
        window as unknown as { irisDesktop?: { getAuthToken?: () => Promise<string> } }
      ).irisDesktop;
      if (desktopBridge?.getAuthToken) {
        try {
          const tok = (await desktopBridge.getAuthToken())?.trim();
          if (tok) return tok;
        } catch {
          // ignore bridge errors
        }
      }
      try {
        const stored = window.localStorage?.getItem("iris_api_token")?.trim();
        if (stored) return stored;
      } catch {
        // ignore storage errors
      }
      return "";
    };

    const getEventsWsUrl = (): string => {
      const apiBase = (import.meta.env.VITE_IRIS_API_BASE as string | undefined)?.replace(/\/+$/, "");
      if (apiBase && apiBase.startsWith("http")) {
        const wsBase = apiBase.replace(/^http/, "ws");
        return wsBase.endsWith("/api") ? `${wsBase}/events` : `${wsBase}/api/events`;
      }
      if (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost") {
        return "ws://127.0.0.1:8000/api/events";
      }
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      return `${proto}//${window.location.host}/api/events`;
    };

    const scheduleRefresh = () => {
      if (refreshTimer) clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => {
        refreshTimer = null;
        if (active) void loadAllRef.current();
      }, 300);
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
      try {
        const token = await resolveToken();
        if (!active) return;
        const protocols = token ? ["iris-auth", token] : undefined;
        const url = getEventsWsUrl();
        ws = protocols ? new WebSocket(url, protocols) : new WebSocket(url);

        ws.onopen = () => {
          backoffMs = 1000;
        };

        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data)) as {
              type?: string;
              domains?: string[];
            };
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
            if (msg.type === "iris_state_changed" && Array.isArray(msg.domains)) {
              const lower = msg.domains.map((d) => String(d).toLowerCase());
              if (lower.includes("brain") || lower.includes("memory")) {
                scheduleRefresh();
              }
            }
          } catch {
            // ignore malformed frames
          }
        };

        ws.onclose = (ev) => {
          ws = null;
          if (!active) return;
          if (ev.code === 4401 || ev.code === 4403) {
            return;
          }
          scheduleReconnect();
        };

        ws.onerror = () => {
          try {
            ws?.close();
          } catch {
            // ignore close errors
          }
        };
      } catch {
        scheduleReconnect();
      }
    };

    void connect();

    return () => {
      active = false;
      if (retryTimer) clearTimeout(retryTimer);
      if (refreshTimer) clearTimeout(refreshTimer);
      try {
        ws?.close();
      } catch {
        // ignore close errors
      }
      ws = null;
    };
  }, []);

  useEffect(() => {
    if (!selectedNodeId) {
      setNodeDetail(null);
      return;
    }
    let cancelled = false;
    setDetailLoading(true);
    fetchNodeDetail(selectedNodeId)
      .then((d) => {
        if (!cancelled) setNodeDetail(d);
      })
      .catch(() => {
        if (!cancelled) setNodeDetail(null);
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedNodeId]);

  // Keyboard shortcuts: Ctrl+K or '/' (search), R (reset camera), Esc (clear)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const inInput =
        document.activeElement?.tagName === "INPUT" ||
        document.activeElement?.tagName === "TEXTAREA";
      if (((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") || (!inInput && e.key === "/")) {
        e.preventDefault();
        setActivePopover("search");
        setTimeout(() => searchInputRef.current?.focus(), 40);
      } else if (e.key === "Escape") {
        setActivePopover(null);
        setSelectedNodeId(null);
        setHighlightNodeIds(new Set());
        setHighlightEdgeIds(new Set());
      } else if (e.key.toLowerCase() === "r" && !inInput) {
        canvasRef.current?.resetCamera();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const visibleNodes = useMemo(
    () => nodes.filter((n) => !hiddenClasses.has(n.node_type)),
    [nodes, hiddenClasses]
  );

  const visibleNodeIdSet = useMemo(() => new Set(visibleNodes.map((n) => n.id)), [visibleNodes]);

  const visibleEdges = useMemo(
    () =>
      edges.filter((e) => {
        const s = typeof e.source === "string" ? e.source : e.source.id;
        const t = typeof e.target === "string" ? e.target : e.target.id;
        return visibleNodeIdSet.has(s) && visibleNodeIdSet.has(t);
      }),
    [edges, visibleNodeIdSet]
  );

  const selectedGraphNode = useMemo(
    () => nodes.find((n) => n.id === selectedNodeId) || null,
    [nodes, selectedNodeId]
  );

  const runSearch = async () => {
    const q = searchQuery.trim();
    if (!q) {
      setSearchMatches([]);
      setHighlightNodeIds(new Set());
      setHighlightEdgeIds(new Set());
      return;
    }
    setSearching(true);
    try {
      const res = await searchGraph(q, null, 12);
      setSearchMatches(res.matches);
      setHighlightNodeIds(new Set(res.highlight_node_ids));
      setHighlightEdgeIds(new Set(res.highlight_edge_ids));
      if (res.matches.length > 0) {
        canvasRef.current?.focusNode(res.matches[0].node_id);
      }
    } finally {
      setSearching(false);
    }
  };

  const handleJumpToNode = (nodeId: string) => {
    setSelectedNodeId(nodeId);
    canvasRef.current?.focusNode(nodeId);
  };

  const handleArchiveNode = async (nodeId: string) => {
    try {
      await archiveNode(nodeId);
      setSelectedNodeId(null);
      await loadAll();
    } catch {
      // ignore
    }
  };

  const handlePatchNode = async (
    nodeId: string,
    patch: { title?: string; summary?: string; status?: NodeLifecycleStatus; reason?: string }
  ) => {
    await patchNode(nodeId, patch);
    if (patch.status === "archived") {
      setSelectedNodeId(null);
      await loadAll();
      return;
    }
    const [freshDetail] = await Promise.all([fetchNodeDetail(nodeId), loadAll()]);
    setNodeDetail(freshDetail);
  };

  const classCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const n of nodes) {
      counts[n.node_type] = (counts[n.node_type] || 0) + 1;
    }
    return counts;
  }, [nodes]);

  const projectNodes = useMemo(
    () => nodes.filter((n) => n.node_type === "project"),
    [nodes]
  );

  return (
    <div className="observatory-shell">
      <CosmosCanvas
        ref={canvasRef}
        nodes={visibleNodes}
        edges={visibleEdges}
        communities={communities}
        layoutMode={layoutMode}
        colorBy={colorBy}
        showLabels={showLabels}
        showRelations={showRelations}
        physics={physics}
        selectedNodeId={selectedNodeId}
        highlightNodeIds={highlightNodeIds}
        highlightEdgeIds={highlightEdgeIds}
        onSelectNode={setSelectedNodeId}
      />

      {/* Top-Left Diegetic Caption (No Container) */}
      <div className="diegetic-caption">
        <span className="diegetic-brand">IRIS · CORTEX</span>
        <span className="diegetic-sep">|</span>
        <span className="diegetic-status">
          <span className={`status-dot ${online ? "online" : "offline"}`} />
          {online ? "LIVE" : "OFFLINE"}
        </span>
        <span className="diegetic-sep">|</span>
        <span>
          {visibleNodes.length} stars · {visibleEdges.length} links
        </span>
      </div>

      {/* Search Popover */}
      {activePopover === "search" && (
        <div className="instrument-popover instrument-surface">
          <div className="search-field">
            <Search size={13} strokeWidth={1.4} color="#8b93a3" />
            <input
              ref={searchInputRef}
              className="search-input"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") runSearch();
              }}
              placeholder="Search stars, concepts, tech, decisions..."
            />
            <button
              type="button"
              className="icon-plain-btn"
              onClick={() => {
                setSearchQuery("");
                setSearchMatches([]);
                setHighlightNodeIds(new Set());
                setHighlightEdgeIds(new Set());
                setActivePopover(null);
              }}
            >
              <X size={13} strokeWidth={1.4} />
            </button>
          </div>
          {searching && (
            <div style={{ fontSize: 11, color: "#8b93a3", padding: "8px 4px" }}>
              Querying FTS5 + sqlite-vec...
            </div>
          )}
          <div style={{ marginTop: 6 }}>
            {searchMatches.map((m) => (
              <button
                key={m.node_id}
                type="button"
                className="search-hit"
                onClick={() => {
                  setActivePopover(null);
                  handleJumpToNode(m.node_id);
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12 }}>
                  <span style={{ fontWeight: 500 }}>
                    <span style={{ color: "#8b93a3", fontFamily: "var(--mono)", fontSize: 10.5 }}>
                      [{m.node_type}]
                    </span>{" "}
                    {m.title}
                  </span>
                  <span style={{ color: "#596170", fontFamily: "var(--mono)", fontSize: 10.5 }}>
                    {(m.score * 100).toFixed(0)}%
                  </span>
                </div>
                {m.summary && (
                  <span style={{ fontSize: 11, color: "#8b93a3" }}>{m.summary.slice(0, 108)}</span>
                )}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Filters & Physics Popover */}
      {activePopover === "filters" && (
        <div className="instrument-popover instrument-surface">
          <div className="popover-block">
            <div className="section-head">Display</div>
            <div className="chip-grid">
              <button
                type="button"
                className={`tag-btn ${colorBy === "cluster" ? "active" : ""}`}
                onClick={() => setColorBy("cluster")}
              >
                Color: Cluster
              </button>
              <button
                type="button"
                className={`tag-btn ${colorBy === "type" ? "active" : ""}`}
                onClick={() => setColorBy("type")}
              >
                Color: Type
              </button>
              <button
                type="button"
                className={`tag-btn ${includeSleeping ? "active" : ""}`}
                onClick={() => setIncludeSleeping((v) => !v)}
              >
                Sleeping
              </button>
              <button
                type="button"
                className={`tag-btn ${includeSuperseded ? "active" : ""}`}
                onClick={() => setIncludeSuperseded((v) => !v)}
              >
                Superseded
              </button>
              <button
                type="button"
                className={`tag-btn ${showLabels ? "active" : ""}`}
                onClick={() => setShowLabels((v) => !v)}
              >
                All Labels
              </button>
            </div>
          </div>

          {projectNodes.length > 0 && (
            <div className="popover-block">
              <div className="section-head">Projects</div>
              <div className="chip-grid">
                {projectNodes.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    className="tag-btn"
                    onClick={() => {
                      setActivePopover(null);
                      handleJumpToNode(p.id);
                    }}
                  >
                    {p.title}
                  </button>
                ))}
              </div>
            </div>
          )}

          {communities.length > 0 && (
            <div className="popover-block">
              <div className="section-head">
                <span>Spectral Clusters</span>
                <span>{communities.length}</span>
              </div>
              <div className="chip-grid">
                {communities.map((c) => (
                  <span key={c.id} className="tag-btn" style={{ cursor: "default" }}>
                    <span className="swatch-dot" style={{ background: getCommunityColor(c.id) }} />
                    {c.label} ({c.node_count})
                  </span>
                ))}
              </div>
            </div>
          )}

          <div className="popover-block">
            <div className="section-head">
              <span>Ontology</span>
              {hiddenClasses.size > 0 && (
                <button
                  type="button"
                  className="icon-plain-btn"
                  style={{ fontSize: 10 }}
                  onClick={() => setHiddenClasses(new Set())}
                >
                  Reset
                </button>
              )}
            </div>
            <div className="chip-grid">
              {Object.entries(classCounts)
                .sort((a, b) => b[1] - a[1])
                .map(([cls, cnt]) => (
                  <button
                    key={cls}
                    type="button"
                    className={`tag-btn ${hiddenClasses.has(cls) ? "dimmed" : ""}`}
                    onClick={() =>
                      setHiddenClasses((prev) => {
                        const next = new Set(prev);
                        if (next.has(cls)) next.delete(cls);
                        else next.add(cls);
                        return next;
                      })
                    }
                  >
                    <span
                      className="swatch-dot"
                      style={{ background: ONTOLOGY_COLORS[cls] || "#d4dae3" }}
                    />
                    {cls} ({cnt})
                  </button>
                ))}
            </div>
          </div>

          <div className="popover-block">
            <div className="section-head">Physics</div>
            <div className="slider-row">
              <div className="slider-head">
                <span>Repel Force</span>
                <span>{Math.abs(physics.repelForce)}</span>
              </div>
              <input
                type="range"
                className="slider-input"
                min={40}
                max={420}
                value={Math.abs(physics.repelForce)}
                onChange={(e) =>
                  setPhysics((p) => ({ ...p, repelForce: -Number(e.target.value) }))
                }
              />
            </div>
            <div className="slider-row">
              <div className="slider-head">
                <span>Link Distance</span>
                <span>{physics.linkDistance}</span>
              </div>
              <input
                type="range"
                className="slider-input"
                min={25}
                max={160}
                value={physics.linkDistance}
                onChange={(e) =>
                  setPhysics((p) => ({ ...p, linkDistance: Number(e.target.value) }))
                }
              />
            </div>
            <div className="slider-row" style={{ marginBottom: 0 }}>
              <div className="slider-head">
                <span>Center Gravity</span>
                <span>{physics.centerGravity.toFixed(2)}</span>
              </div>
              <input
                type="range"
                className="slider-input"
                min={1}
                max={20}
                value={Math.round(physics.centerGravity * 100)}
                onChange={(e) =>
                  setPhysics((p) => ({ ...p, centerGravity: Number(e.target.value) / 100 }))
                }
              />
            </div>
          </div>
        </div>
      )}

      {/* Ops Modal */}
      {activePopover === "ops" && (
        <div className="instrument-popover wide instrument-surface">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 10 }}>
            <div className="chip-grid">
              {(
                [
                  ["handoffs", `Handoffs (${telemetry?.pending_handoffs.length ?? 0})`],
                  ["checkpoints", `Checkpoints (${telemetry?.recent_checkpoints.length ?? 0})`],
                  ["cursors", `Sync Cursors (${telemetry?.sync_cursors.length ?? 0})`],
                  ["audit", `Policy Audit (${telemetry?.recent_audit.length ?? 0})`],
                ] as Array<[OpsTab, string]>
              ).map(([t, label]) => (
                <button
                  key={t}
                  type="button"
                  className={`tag-btn ${opsTab === t ? "active" : ""}`}
                  onClick={() => setOpsTab(t)}
                >
                  {label}
                </button>
              ))}
            </div>
            <button type="button" className="icon-plain-btn" onClick={() => setActivePopover(null)}>
              <X size={13} strokeWidth={1.4} />
            </button>
          </div>

          {opsTab === "handoffs" && (
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Title</th>
                  <th>Route</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {(telemetry?.pending_handoffs || []).map((h) => (
                  <tr key={h.id}>
                    <td>{h.title}</td>
                    <td>
                      {h.source_client} → {h.target_client}
                    </td>
                    <td>{h.status}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {opsTab === "checkpoints" && (
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Milestone</th>
                  <th>Client</th>
                  <th>Tests</th>
                </tr>
              </thead>
              <tbody>
                {(telemetry?.recent_checkpoints || []).map((cp) => (
                  <tr key={cp.id}>
                    <td>{cp.title}</td>
                    <td>{cp.source_client}</td>
                    <td>{cp.tests_status}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {opsTab === "cursors" && (
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Client</th>
                  <th>Project</th>
                  <th>Last Episode</th>
                </tr>
              </thead>
              <tbody>
                {(telemetry?.sync_cursors || []).map((c) => (
                  <tr key={`${c.client_id}:${c.project_key}`}>
                    <td>{c.client_id}</td>
                    <td>{c.project_key}</td>
                    <td>#{c.last_episode_id}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {opsTab === "audit" && (
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Client</th>
                  <th>Operation</th>
                  <th>Tier</th>
                  <th>Decision</th>
                  <th>Redacted</th>
                </tr>
              </thead>
              <tbody>
                {(telemetry?.recent_audit || []).map((a) => (
                  <tr key={a.id}>
                    <td>{a.client_id}</td>
                    <td>{a.operation}</td>
                    <td>{a.tier}</td>
                    <td>{a.decision}</td>
                    <td>{a.redacted_count}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* Evidence Inspector Sheet (Right — Appears Only on Node Click) */}
      <SynapseInspector
        detail={nodeDetail}
        selectedGraphNode={selectedGraphNode}
        loading={detailLoading}
        expandedProjectKey={expandProjectExecution}
        onClose={() => setSelectedNodeId(null)}
        onJumpToNode={handleJumpToNode}
        onToggleProjectExecution={(ck) =>
          setExpandProjectExecution((prev) => (prev === ck ? null : ck))
        }
        onArchiveNode={handleArchiveNode}
        onPatchNode={handlePatchNode}
      />

      {/* Bottom-Center Precision Instrument Dock (height: 32px, fades to 0.55 when idle) */}
      <nav className={`instrument-dock instrument-surface ${activePopover ? "engaged" : ""}`}>
        <button
          type="button"
          className={`dock-seg ${activePopover === "search" ? "active" : ""}`}
          onClick={() => {
            setActivePopover((p) => (p === "search" ? null : "search"));
            setTimeout(() => searchInputRef.current?.focus(), 40);
          }}
        >
          <Search size={13} strokeWidth={1.4} />
          <span>Search</span>
          <span className="dock-kbd">/</span>
        </button>

        <button
          type="button"
          className={`dock-seg ${layoutMode === "constellation" ? "active" : ""}`}
          onClick={() => setLayoutMode("constellation")}
        >
          <Sparkles size={13} strokeWidth={1.4} />
          <span>Constellation</span>
        </button>
        <button
          type="button"
          className={`dock-seg ${layoutMode === "semantic" ? "active" : ""}`}
          onClick={() => setLayoutMode("semantic")}
        >
          <Compass size={13} strokeWidth={1.4} />
          <span>Vector XYZ</span>
        </button>

        <button
          type="button"
          className={`dock-seg ${includeExecution ? "active" : ""}`}
          onClick={() => {
            setIncludeExecution((v) => !v);
            setExpandProjectExecution(null);
          }}
        >
          <Layers size={13} strokeWidth={1.4} />
          <span>Execution</span>
          <span className={`dock-indicator ${includeExecution ? "on" : ""}`} />
        </button>

        <button
          type="button"
          className={`dock-seg ${showRelations ? "active" : ""}`}
          onClick={() => setShowRelations((v) => !v)}
        >
          <GitBranch size={13} strokeWidth={1.4} />
          <span>Relations</span>
        </button>

        <button
          type="button"
          className={`dock-seg ${activePopover === "filters" ? "active" : ""}`}
          onClick={() => setActivePopover((p) => (p === "filters" ? null : "filters"))}
        >
          <SlidersHorizontal size={13} strokeWidth={1.4} />
          <span>Filters</span>
        </button>

        <button
          type="button"
          className={`dock-seg ${activePopover === "ops" ? "active" : ""}`}
          onClick={() => setActivePopover((p) => (p === "ops" ? null : "ops"))}
        >
          <Activity size={13} strokeWidth={1.4} />
          <span>Ops</span>
        </button>

        <button
          type="button"
          className="dock-seg"
          onClick={() => {
            loadAll();
            canvasRef.current?.resetCamera();
          }}
          title="Reset Camera (R)"
        >
          <RotateCcw size={13} strokeWidth={1.4} />
          <span>Reset</span>
        </button>
      </nav>

      {!online && (
        <div className="center-overlay instrument-surface">
          <div style={{ fontSize: 13.5, fontWeight: 600, color: "#c96f6f", marginBottom: 6 }}>
            IRIS Local Backend Offline
          </div>
          <div style={{ fontSize: 12, color: "#8b93a3", lineHeight: 1.5 }}>
            Start IRIS Desktop or run the local FastAPI backend on port 8000:
          </div>
          <code className="code-chip">
            cd C:\kirtan\IRIS\backend &amp;&amp; .\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
          </code>
          <button type="button" className="action-row-btn" onClick={loadAll}>
            Retry Connection
          </button>
        </div>
      )}
    </div>
  );
}
