import React, { useEffect, useState } from "react";
import { Archive, ArrowRight, Check, ChevronDown, ChevronRight, Layers, Lock, Pencil, X } from "lucide-react";
import type { NodeLifecycleStatus } from "../api/brainApi";
import type { ExecutionSummary, GraphNode, NodeDetailResponse } from "../types/brain";
import { getRoleLabel } from "../types/brain";

interface SynapseInspectorProps {
  detail: NodeDetailResponse | null;
  selectedGraphNode: GraphNode | null;
  loading: boolean;
  expandedProjectKey: string | null;
  onClose: () => void;
  onJumpToNode: (nodeId: string) => void;
  onToggleProjectExecution: (canonicalKey: string) => void;
  onArchiveNode: (nodeId: string) => void;
  onPatchNode: (
    nodeId: string,
    patch: { title?: string; summary?: string; status?: NodeLifecycleStatus; reason?: string }
  ) => Promise<void>;
}

const LIFECYCLE_OPTIONS: Array<{ value: NodeLifecycleStatus; label: string }> = [
  { value: "active", label: "Active" },
  { value: "sleeping", label: "Sleeping" },
  { value: "tentative", label: "Tentative" },
  { value: "archived", label: "Archive" },
];

export const SynapseInspector: React.FC<SynapseInspectorProps> = ({
  detail,
  selectedGraphNode,
  loading,
  expandedProjectKey,
  onClose,
  onJumpToNode,
  onToggleProjectExecution,
  onArchiveNode,
  onPatchNode,
}) => {
  const [historyOpen, setHistoryOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const [editTitle, setEditTitle] = useState("");
  const [editSummary, setEditSummary] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setEditing(false);
    setEditTitle(detail?.title || "");
    setEditSummary(detail?.summary || "");
  }, [detail?.id, detail?.title, detail?.summary]);

  if (!detail && !loading) return null;

  const handleSaveEdit = async () => {
    if (!detail || saving) return;
    const cleanTitle = editTitle.trim();
    if (!cleanTitle) return;
    setSaving(true);
    try {
      await onPatchNode(detail.id, {
        title: cleanTitle,
        summary: editSummary,
        reason: "Edited directly in Brain Observatory",
      });
      setEditing(false);
    } finally {
      setSaving(false);
    }
  };

  const handleStatusChange = async (nextStatus: NodeLifecycleStatus) => {
    if (!detail || saving || detail.status === nextStatus) return;
    if (nextStatus === "archived") {
      onArchiveNode(detail.id);
      return;
    }
    setSaving(true);
    try {
      await onPatchNode(detail.id, {
        status: nextStatus,
        reason: `Lifecycle status changed to ${nextStatus} in Brain Observatory`,
      });
    } finally {
      setSaving(false);
    }
  };

  const execSummary: ExecutionSummary | undefined = selectedGraphNode?.execution_summary;
  const totalAttachedExec = execSummary
    ? execSummary.goals + execSummary.tasks + execSummary.checkpoints + execSummary.handoffs
    : 0;
  const isExpanded = Boolean(detail && expandedProjectKey === detail.canonical_key);

  const attachedExec = detail?.evidence?.attached_execution;
  const attachedExecFlat = attachedExec
    ? [
        ...attachedExec.goals,
        ...attachedExec.tasks,
        ...attachedExec.checkpoints,
        ...attachedExec.handoffs,
        ...attachedExec.priorities,
        ...attachedExec.blockers,
      ]
    : [];

  const statements = detail?.evidence?.statements || detail?.episodes || [];
  const mergedSources = Array.from(
    new Set([
      ...(detail?.sources || []),
      ...statements.map((ep) => ep.source_client).filter(Boolean),
    ])
  ).filter(Boolean);

  return (
    <aside className="inspector-sheet instrument-surface">
      <div className="inspector-head">
        <span className="eyebrow">
          {detail ? getRoleLabel(detail.node_type, detail.layer) : "SYNAPSE"}
        </span>
        <button type="button" className="icon-plain-btn" onClick={onClose} title="Close (Esc)">
          <X size={14} strokeWidth={1.4} />
        </button>
      </div>

      <div className="inspector-scroll">
        {loading || !detail ? (
          <div style={{ fontSize: 12, color: "#8b93a3" }}>Loading telemetry...</div>
        ) : (
          <>
            {/* Header & Tabular Metadata */}
            <div>
              {selectedGraphNode?.shelf_path && selectedGraphNode.shelf_path.length > 1 && (
                <div
                  className="eyebrow"
                  style={{
                    color: "#7b8494",
                    fontSize: 9.5,
                    letterSpacing: "0.08em",
                    marginBottom: 6,
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                  }}
                  title={selectedGraphNode.shelf_path.join(" › ")}
                >
                  {selectedGraphNode.shelf_path.map((seg) => seg.toUpperCase()).join(" › ")}
                </div>
              )}
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 4 }}>
                {selectedGraphNode ? (
                  <div className="eyebrow" style={{ color: "#596170" }}>
                    {selectedGraphNode.community_label}
                    {detail.sensitivity === "secret" ? " · LOCKED" : ""}
                    {detail.status === "tentative" ? " · [TENTATIVE]" : ""}
                    {detail.status === "sleeping" ? " · SLEEPING" : ""}
                  </div>
                ) : (
                  <span />
                )}
                {detail.node_type !== "self" && detail.sensitivity !== "secret" && (
                  <button
                    type="button"
                    className="icon-plain-btn"
                    onClick={() => {
                      setEditTitle(detail.title);
                      setEditSummary(detail.summary || "");
                      setEditing((v) => !v);
                    }}
                    title="Edit title and summary inline"
                    style={{ fontSize: 10.5, gap: 4 }}
                  >
                    <Pencil size={11} strokeWidth={1.4} />
                    {editing ? "Cancel" : "Edit"}
                  </button>
                )}
              </div>

              {editing ? (
                <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 6 }}>
                  <input
                    className="search-input"
                    value={editTitle}
                    onChange={(e) => setEditTitle(e.target.value)}
                    placeholder="Node title"
                    style={{
                      background: "rgba(255,255,255,0.03)",
                      border: "1px solid rgba(255,255,255,0.12)",
                      borderRadius: 4,
                      padding: "6px 8px",
                      fontSize: 13,
                      color: "#eceef2",
                    }}
                  />
                  <textarea
                    value={editSummary}
                    onChange={(e) => setEditSummary(e.target.value)}
                    rows={4}
                    placeholder="Summary"
                    style={{
                      background: "rgba(255,255,255,0.03)",
                      border: "1px solid rgba(255,255,255,0.12)",
                      borderRadius: 4,
                      padding: "6px 8px",
                      fontSize: 12,
                      color: "#cfd4de",
                      fontFamily: "inherit",
                      resize: "vertical",
                    }}
                  />
                  <div style={{ display: "flex", justifyContent: "flex-end", gap: 6 }}>
                    <button
                      type="button"
                      className="tag-btn"
                      onClick={() => setEditing(false)}
                      disabled={saving}
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      className="tag-btn active"
                      onClick={handleSaveEdit}
                      disabled={saving || !editTitle.trim()}
                      style={{ display: "inline-flex", alignItems: "center", gap: 4 }}
                    >
                      <Check size={11} strokeWidth={1.6} />
                      {saving ? "Saving..." : "Save"}
                    </button>
                  </div>
                </div>
              ) : (
                <>
                  <div style={{ fontSize: 16, fontWeight: 600, color: "#eceef2", lineHeight: 1.3 }}>
                    {detail.sensitivity === "secret" && (
                      <Lock size={13} strokeWidth={1.4} style={{ marginRight: 6, verticalAlign: "middle" }} />
                    )}
                    {detail.title}
                  </div>
                  <div
                    style={{
                      marginTop: 4,
                      fontSize: 10.5,
                      color: "#596170",
                      fontFamily: "var(--mono)",
                    }}
                  >
                    {detail.canonical_key}
                  </div>
                </>
              )}
            </div>

            {/* Compact Matte Lifecycle Status Switcher */}
            {detail.node_type !== "self" && (
              <div>
                <div className="section-head">Lifecycle</div>
                <div className="chip-grid">
                  {LIFECYCLE_OPTIONS.map((opt) => (
                    <button
                      key={opt.value}
                      type="button"
                      className={`tag-btn ${detail.status === opt.value ? "active" : ""}`}
                      disabled={saving}
                      onClick={() => handleStatusChange(opt.value)}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>
            )}

            <div className="meta-strip">
              <div className="meta-cell">
                <span className="meta-k">Degree</span>
                <span className="meta-v">{selectedGraphNode?.degree ?? 0}</span>
              </div>
              <div className="meta-cell">
                <span className="meta-k">Betweenness</span>
                <span className="meta-v">
                  {selectedGraphNode ? selectedGraphNode.betweenness.toFixed(2) : "0.00"}
                </span>
              </div>
              <div className="meta-cell">
                <span className="meta-k">Origin</span>
                <span className="meta-v" title={detail.source_client}>
                  {detail.source_client}
                </span>
              </div>
            </div>

            {/* Progressive Execution Expansion */}
            {(detail.node_type === "project" || detail.node_type === "self") &&
              totalAttachedExec > 0 && (
                <button
                  type="button"
                  className="action-row-btn"
                  onClick={() => onToggleProjectExecution(detail.canonical_key)}
                >
                  <Layers size={13} strokeWidth={1.4} />
                  {isExpanded
                    ? "Hide Attached Execution"
                    : `Expand Attached Execution (${totalAttachedExec})`}
                </button>
              )}

            {/* Summary */}
            {!editing && detail.summary && (
              <div>
                <div className="section-head">Summary</div>
                <div style={{ fontSize: 12.5, lineHeight: 1.55, color: "#cfd4de", whiteSpace: "pre-wrap" }}>
                  {detail.summary}
                </div>
              </div>
            )}

            {/* In-Place Temporal History Accordion (Collapsed by Default) */}
            {detail.history && detail.history.length > 0 && (
              <div>
                <button
                  type="button"
                  className="icon-plain-btn"
                  style={{ width: "100%", justifyContent: "space-between", padding: "4px 0" }}
                  onClick={() => setHistoryOpen((v) => !v)}
                >
                  <span className="section-head" style={{ marginBottom: 0 }}>
                    History ({detail.history.length})
                  </span>
                  {historyOpen ? (
                    <ChevronDown size={12} strokeWidth={1.4} />
                  ) : (
                    <ChevronRight size={12} strokeWidth={1.4} />
                  )}
                </button>
                {historyOpen && (
                  <div style={{ marginTop: 4 }}>
                    {[...detail.history].reverse().map((h, i) => (
                      <div key={i} className="statement-item">
                        <div className="statement-meta">
                          PREVIOUS · {h.replaced_at ? h.replaced_at.slice(0, 10) : "archived"} ·{" "}
                          {h.replaced_by_client || "iris"}
                        </div>
                        <div style={{ color: "#eceef2", fontWeight: 500 }}>{h.previous_title}</div>
                        {h.previous_summary && h.previous_summary !== h.previous_title && (
                          <div style={{ color: "#8b93a3", marginTop: 2 }}>{h.previous_summary}</div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            {/* Temporal SUPERSEDES Lineage */}
            {(detail.supersedes_chain.newer.length > 0 ||
              detail.supersedes_chain.older.length > 0) && (
              <div>
                <div className="section-head">Temporal Lineage</div>
                {detail.supersedes_chain.newer.map((n) => (
                  <button
                    key={n.id}
                    type="button"
                    className="triple-row"
                    onClick={() => onJumpToNode(n.id)}
                  >
                    <span className="triple-rel" style={{ color: "#6ee7b7" }}>
                      REPLACED BY ──▶
                    </span>
                    <span>{n.title}</span>
                  </button>
                ))}
                {detail.supersedes_chain.older.map((o) => (
                  <button
                    key={o.id}
                    type="button"
                    className="triple-row"
                    onClick={() => onJumpToNode(o.id)}
                  >
                    <span className="triple-rel" style={{ color: "#c9a87c" }}>
                      SUPERSEDES ──▶
                    </span>
                    <span>{o.title}</span>
                  </button>
                ))}
              </div>
            )}

            {/* Readable Relation Triples */}
            <div>
              <div className="section-head">
                <span>Relations</span>
                <span>{detail.outgoing_edges.length + detail.incoming_edges.length}</span>
              </div>
              {detail.outgoing_edges.map((e) =>
                e.neighbor ? (
                  <button
                    key={e.id}
                    type="button"
                    className="triple-row"
                    onClick={() => onJumpToNode(e.neighbor!.id)}
                  >
                    <span className="triple-rel">
                      ── {e.relation_type} ──▶ {e.neighbor.node_type.toUpperCase()}
                    </span>
                    <span style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <span>{e.neighbor.title}</span>
                      <ArrowRight size={11} strokeWidth={1.4} color="#596170" />
                    </span>
                  </button>
                ) : null
              )}
              {detail.incoming_edges.map((e) =>
                e.neighbor ? (
                  <button
                    key={e.id}
                    type="button"
                    className="triple-row"
                    onClick={() => onJumpToNode(e.neighbor!.id)}
                  >
                    <span className="triple-rel">
                      {e.neighbor.node_type.toUpperCase()} ── {e.relation_type} ──▶
                    </span>
                    <span style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <span>{e.neighbor.title}</span>
                      <ArrowRight size={11} strokeWidth={1.4} color="#596170" />
                    </span>
                  </button>
                ) : null
              )}
            </div>

            {/* Attached Execution Evidence */}
            {attachedExecFlat.length > 0 && (
              <div>
                <div className="section-head">
                  <span>Attached Execution</span>
                  <span>{attachedExecFlat.length}</span>
                </div>
                {attachedExecFlat.slice(0, 8).map((item) => (
                  <div key={item.id} className="statement-item">
                    <div className="statement-meta">
                      {item.node_type.toUpperCase()} · {item.status.toUpperCase()}
                    </div>
                    <div style={{ color: "#eceef2", fontWeight: 500 }}>{item.title}</div>
                    {item.summary && item.summary !== item.title && (
                      <div style={{ color: "#8b93a3", marginTop: 2 }}>{item.summary}</div>
                    )}
                  </div>
                ))}
              </div>
            )}

            {/* Origin Statements & Multi-Source Provenance */}
            {(statements.length > 0 || mergedSources.length > 1) && (
              <div>
                <div className="section-head">
                  <span>Evidence &amp; Statements</span>
                  <span>{statements.length}</span>
                </div>
                {mergedSources.length > 1 && (
                  <div
                    style={{
                      marginBottom: 8,
                      padding: "4px 8px",
                      borderRadius: 4,
                      background: "rgba(255, 255, 255, 0.03)",
                      border: "1px solid rgba(255, 255, 255, 0.08)",
                      fontFamily: "var(--mono)",
                      fontSize: 10.5,
                      color: "#b7c4d6",
                    }}
                  >
                    SOURCES · {mergedSources.join(" + ")}
                  </div>
                )}
                {statements.map((ep) => (
                  <div key={ep.id} className="statement-item">
                    <div className="statement-meta">
                      #{ep.id} · {ep.source_type} · {ep.source_client}
                    </div>
                    <div style={{ color: "#cfd4de", lineHeight: 1.45 }}>{ep.preview}</div>
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </div>

      {detail && detail.node_type !== "self" && (
        <div className="inspector-footer">
          <span className="eyebrow" style={{ color: "#596170" }}>
            {detail.status}
          </span>
          <button
            type="button"
            className="icon-plain-btn"
            onClick={() => onArchiveNode(detail.id)}
            title="Non-destructively archive this node"
          >
            <Archive size={13} strokeWidth={1.4} />
            Archive
          </button>
        </div>
      )}
    </aside>
  );
};
