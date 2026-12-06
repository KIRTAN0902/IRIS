import { useState } from "react";
import { Archive, Brain, Check, RotateCcw, X } from "lucide-react";
import { memoryCommandsApi } from "@/api/endpoints";
import { cn } from "@/lib/format";
import type { MemoryActionPayload } from "@/types/api";

interface MemoryActionCardProps {
  messageId: number;
  initialAction: MemoryActionPayload;
}

function actionBadgeStyle(action: string): string {
  const a = (action || "").toUpperCase();
  if (a === "ARCHIVED") return "border-critical/30 bg-critical-dim text-critical";
  if (a === "SLEEPING") return "border-ops-line-bright bg-ops-raised text-ink-dim";
  if (a === "TENTATIVE") return "border-caution/30 bg-caution/10 text-caution";
  if (a === "UPDATED" || a === "MERGED" || a === "ADDED" || a === "ACTIVE") {
    return "border-go/30 bg-go-dim text-go";
  }
  return "border-ops-line bg-ops-raised text-ink-dim";
}

export function MemoryActionCard({ messageId, initialAction }: MemoryActionCardProps) {
  const [action, setAction] = useState<MemoryActionPayload>(initialAction);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => {
    const initial = (initialAction.proposed_actions ?? [])
      .filter((p) => p.selected !== false)
      .map((p) => p.node_id);
    return new Set(initial);
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const toggleSelection = (nodeId: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return next;
    });
  };

  const handleConfirm = async () => {
    if (!action.plan_id || busy) return;
    setBusy(true);
    setError(null);
    try {
      const res = await memoryCommandsApi.confirm(action.plan_id, {
        selected_node_ids: Array.from(selectedIds),
        message_id: messageId,
      });
      setAction(res);
    } catch {
      setError("Could not confirm archive plan. It may have expired.");
    } finally {
      setBusy(false);
    }
  };

  const handleCancel = async () => {
    if (!action.plan_id || busy) return;
    setBusy(true);
    setError(null);
    try {
      const res = await memoryCommandsApi.cancel(action.plan_id, { message_id: messageId });
      setAction(res);
    } catch {
      setAction({ ...action, state: "cancelled", summary: "Cancelled. No memory nodes were modified." });
    } finally {
      setBusy(false);
    }
  };

  const handleUndo = async () => {
    if (!action.undo_token || busy) return;
    setBusy(true);
    setError(null);
    try {
      const res = await memoryCommandsApi.undo(action.undo_token, { message_id: messageId });
      setAction(res);
    } catch {
      setError("Undo token expired or already reverted.");
    } finally {
      setBusy(false);
    }
  };

  // --- Confirmation Required Card -----------------------------------------
  if (action.state === "confirmation_required") {
    const proposed = action.proposed_actions ?? [];
    const checkedCount = selectedIds.size;

    return (
      <div className="mt-3 rounded-2xl border border-ops-line-bright bg-ops-panel p-4 text-[13px] shadow-2xs">
        <div className="flex items-center justify-between gap-2 pb-2.5 border-b border-ops-line">
          <div className="flex items-center gap-2 font-semibold text-ink">
            <Archive size={14} className="text-caution shrink-0" />
            <span>Confirm Memory Archive · {proposed.length} matched</span>
          </div>
          <span className="rounded-full border border-caution/30 bg-caution/10 px-2 py-0.5 text-[10.5px] font-medium text-caution">
            SOFT-ARCHIVE
          </span>
        </div>

        <ul className="mt-2.5 divide-y divide-ops-line/60">
          {proposed.map((item) => {
            const checked = selectedIds.has(item.node_id);
            return (
              <li key={item.node_id} className="py-2 flex items-start gap-2.5">
                <input
                  type="checkbox"
                  checked={checked}
                  disabled={busy}
                  onChange={() => toggleSelection(item.node_id)}
                  aria-label={`Select ${item.title}`}
                  className="mt-1 h-3.5 w-3.5 rounded border-ops-line-bright accent-ai cursor-pointer"
                />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="rounded bg-ops-raised px-1.5 py-0.5 font-mono text-[10px] uppercase text-ink-dim border border-ops-line">
                      {item.node_type}
                    </span>
                    <span className="font-medium text-ink">{item.title}</span>
                  </div>
                  <p className="mt-0.5 text-[11.5px] text-ink-faint">{item.reason}</p>
                </div>
              </li>
            );
          })}
        </ul>

        {error && <p className="mt-2 text-[12px] text-critical">{error}</p>}

        <div className="mt-3 flex items-center justify-end gap-2 pt-2.5 border-t border-ops-line">
          <button
            type="button"
            disabled={busy}
            onClick={handleCancel}
            className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line bg-ops-raised/60 px-3 py-1.5 text-[12px] font-medium text-ink-dim hover:text-ink hover:bg-ops-raised disabled:opacity-50 cursor-pointer transition-colors"
          >
            <X size={13} />
            Cancel
          </button>
          <button
            type="button"
            disabled={busy || checkedCount === 0}
            onClick={handleConfirm}
            className="inline-flex items-center gap-1.5 rounded-xl border border-critical/40 bg-critical-dim px-3.5 py-1.5 text-[12px] font-semibold text-critical hover:bg-critical/20 disabled:opacity-40 cursor-pointer transition-colors"
          >
            <Check size={13} />
            {busy ? "Archiving…" : `Confirm Archive (${checkedCount})`}
          </button>
        </div>
      </div>
    );
  }

  // --- Applied / Reverted / Cancelled Receipt Card -------------------------
  const changes = action.changes ?? [];
  const isReverted = action.state === "reverted";
  const isCancelled = action.state === "cancelled";

  return (
    <div className="mt-3 rounded-2xl border border-ops-line bg-ops-panel/90 p-3.5 text-[13px] shadow-2xs">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-medium text-ink">
          <Brain size={14} className={cn("shrink-0", isReverted ? "text-ink-faint" : "text-ai")} />
          <span>{action.summary}</span>
        </div>
        {action.state === "applied" && action.undo_token && (
          <button
            type="button"
            disabled={busy}
            onClick={handleUndo}
            className="inline-flex items-center gap-1 rounded-lg border border-ops-line-bright bg-ops-raised/70 px-2.5 py-1 text-[11.5px] font-medium text-ink-dim hover:text-ink hover:bg-ops-raised disabled:opacity-50 cursor-pointer transition-colors"
            title="Revert this memory change"
          >
            <RotateCcw size={12} />
            {busy ? "Reverting…" : "Undo"}
          </button>
        )}
        {isReverted && (
          <span className="rounded-full border border-ops-line bg-ops-raised px-2 py-0.5 text-[10.5px] font-medium text-ink-faint">
            Reverted
          </span>
        )}
        {isCancelled && (
          <span className="rounded-full border border-ops-line bg-ops-raised px-2 py-0.5 text-[10.5px] font-medium text-ink-faint">
            Cancelled
          </span>
        )}
      </div>

      {changes.length > 0 && !isCancelled && (
        <ul className="mt-2.5 space-y-1.5 border-t border-ops-line/60 pt-2">
          {changes.map((c, idx) => (
            <li key={`${c.node_id}-${idx}`} className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
              <div className="min-w-0 flex-1">
                <span className="font-medium text-ink">{c.title}</span>
                {c.before && c.after && c.before !== c.after && (
                  <span className="ml-2 text-ink-faint">
                    {c.before} → <span className="text-ink-dim">{c.after}</span>
                  </span>
                )}
                {isReverted && c.restored_status && (
                  <span className="ml-2 text-ink-faint">restored ({c.restored_status})</span>
                )}
              </div>
              {!isReverted && c.action && (
                <span
                  className={cn(
                    "shrink-0 rounded-md border px-1.5 py-0.5 font-mono text-[10px] font-medium",
                    actionBadgeStyle(c.action),
                  )}
                >
                  {c.action}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}

      {error && <p className="mt-2 text-[12px] text-critical">{error}</p>}
    </div>
  );
}
