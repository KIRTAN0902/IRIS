import { useEffect, useState } from "react";
import { Check, Clock, ShieldAlert, X } from "lucide-react";
import { api } from "@/api/client";
import { cn } from "@/lib/format";

export interface PendingApprovalItem {
  approval_id: string;
  kind: "desktop_class_cd" | "memory_plan" | "coworker" | string;
  conversation_id?: number | null;
  summary: string;
  proposed_actions?: Array<Record<string, unknown>>;
  created_at?: number;
  expires_at: number;
  source?: string;
}

interface ApprovalActionCardProps {
  approval: PendingApprovalItem;
  onResolved?: (approvalId: string, approved: boolean) => void;
}

function kindMeta(kind: string): { label: string; badgeClass: string } {
  switch (kind) {
    case "memory_plan":
      return {
        label: "MEMORY PLAN",
        badgeClass: "border-caution/30 bg-caution/10 text-caution",
      };
    case "coworker":
      return {
        label: "COWORKER",
        badgeClass: "border-ai/30 bg-ai/10 text-ai",
      };
    default:
      return {
        label: "OS ACTION",
        badgeClass: "border-critical/30 bg-critical-dim text-critical",
      };
  }
}

function formatCountdown(expiresAt: number, nowSec: number): string {
  const remaining = Math.max(0, Math.ceil(expiresAt - nowSec));
  if (remaining <= 0) return "Expired";
  const mins = Math.floor(remaining / 60);
  const secs = remaining % 60;
  return mins > 0 ? `${mins}m ${String(secs).padStart(2, "0")}s` : `${secs}s`;
}

export function ApprovalActionCard({ approval, onResolved }: ApprovalActionCardProps) {
  const [busy, setBusy] = useState(false);
  const [resolvedState, setResolvedState] = useState<"approved" | "rejected" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);

  useEffect(() => {
    if (resolvedState) return;
    const id = setInterval(() => setNowSec(Date.now() / 1000), 1000);
    return () => clearInterval(id);
  }, [resolvedState]);

  const meta = kindMeta(approval.kind);
  const expired = !resolvedState && nowSec >= approval.expires_at;
  const proposedCount = Array.isArray(approval.proposed_actions)
    ? approval.proposed_actions.length
    : 0;

  const handleResolve = async (approved: boolean) => {
    if (busy || resolvedState || expired) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/approvals/${encodeURIComponent(approval.approval_id)}/resolve`, {
        approved,
        resolved_via: "ui",
        conversation_id: approval.conversation_id ?? null,
      });
      setResolvedState(approved ? "approved" : "rejected");
      onResolved?.(approval.approval_id, approved);
    } catch {
      setError("Approval could not be resolved (it may have already been confirmed or expired).");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded-2xl border border-ops-line-bright bg-ops-panel/95 backdrop-blur-md p-3.5 text-[13px] shadow-sm">
      <div className="flex items-start justify-between gap-2.5">
        <div className="flex items-start gap-2 min-w-0">
          <ShieldAlert size={15} className="mt-0.5 shrink-0 text-caution" />
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                className={cn(
                  "rounded-full border px-2 py-0.5 font-mono text-[10px] font-semibold tracking-wide",
                  meta.badgeClass,
                )}
              >
                {meta.label}
              </span>
              {approval.source === "voice_live" && (
                <span className="rounded-full border border-ops-line bg-ops-raised px-2 py-0.5 text-[10px] font-medium text-ink-dim">
                  VOICE
                </span>
              )}
              {proposedCount > 0 && (
                <span className="text-[11px] text-ink-faint">
                  {proposedCount} item{proposedCount === 1 ? "" : "s"}
                </span>
              )}
            </div>
            <p className="mt-1.5 text-[13px] text-ink leading-snug break-words">
              {approval.summary}
            </p>
          </div>
        </div>

        <span className="shrink-0 inline-flex items-center gap-1 rounded-md border border-ops-line bg-ops-ground px-1.5 py-0.5 font-mono text-[10.5px] text-ink-faint">
          <Clock size={10} />
          {resolvedState
            ? resolvedState === "approved"
              ? "Approved"
              : "Rejected"
            : formatCountdown(approval.expires_at, nowSec)}
        </span>
      </div>

      {error && <p className="mt-2 text-[11.5px] text-critical">{error}</p>}

      {!resolvedState && (
        <div className="mt-3 flex items-center justify-between gap-2 border-t border-ops-line/80 pt-2.5">
          <span className="text-[11px] text-ink-faint">
            Click to decide or say &ldquo;approve&rdquo; / &ldquo;cancel&rdquo; in voice
          </span>
          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={busy || expired}
              onClick={() => handleResolve(false)}
              className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line bg-ops-raised/60 px-3 py-1.5 text-[12px] font-medium text-ink-dim hover:text-ink hover:bg-ops-raised disabled:opacity-40 cursor-pointer transition-colors"
            >
              <X size={13} />
              Reject
            </button>
            <button
              type="button"
              disabled={busy || expired}
              onClick={() => handleResolve(true)}
              className="inline-flex items-center gap-1.5 rounded-xl border border-go/40 bg-go-dim px-3.5 py-1.5 text-[12px] font-semibold text-go hover:bg-go/20 disabled:opacity-40 cursor-pointer transition-colors"
            >
              <Check size={13} />
              {busy ? "Working…" : "Approve"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
