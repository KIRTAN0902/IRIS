import { useEffect, useState } from "react";
import { KeyRound, Lock, ShieldCheck, X } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import {
  establishBrowserSession,
  isAuthModalOpen,
  setAuthModalOpen,
  subscribeAuthState,
} from "@/api/client";

export function AuthUnlockModal() {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(() => isAuthModalOpen());
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const sync = () => setOpen(isAuthModalOpen());
    sync();
    return subscribeAuthState(sync);
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setAuthModalOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  if (!open) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const clean = token.trim();
    if (!clean || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      await establishBrowserSession(clean);
      setToken("");
      void queryClient.invalidateQueries();
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Authentication failed. Check your local owner token.",
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 backdrop-blur-xs p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="iris-auth-unlock-title"
    >
      <div className="w-full max-w-md rounded-2xl border border-ops-line-bright bg-ops-panel p-5 shadow-2xl space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-ai/30 bg-ai/10 text-ai">
              <Lock size={16} />
            </div>
            <div>
              <h2 id="iris-auth-unlock-title" className="text-sm font-semibold text-ink">
                Unlock IRIS Session
              </h2>
              <p className="text-xs text-ink-dim">
                Paste your owner token to authenticate this browser.
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="Close unlock dialog"
            onClick={() => setAuthModalOpen(false)}
            className="rounded-lg p-1 text-ink-faint hover:bg-ops-raised hover:text-ink transition cursor-pointer"
          >
            <X size={15} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-3">
          <div className="space-y-1.5">
            <label htmlFor="iris-owner-token-input" className="text-xs font-medium text-ink-dim">
              IRIS Owner Token
            </label>
            <div className="flex items-center gap-2 rounded-xl border border-ops-line-bright bg-ops-void px-3 py-2 focus-within:border-ai/60 transition">
              <KeyRound size={14} className="shrink-0 text-ink-faint" />
              <input
                id="iris-owner-token-input"
                type="password"
                autoFocus
                autoComplete="off"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder="Paste token from backend/.iris_local_token"
                className="w-full bg-transparent text-xs font-mono text-ink outline-none placeholder:text-ink-faint"
              />
            </div>
            <p className="text-[11px] text-ink-faint">
              Found in <code className="font-mono text-ink-dim">backend/.iris_local_token</code> or{" "}
              <code className="font-mono text-ink-dim">IRIS_API_TOKEN</code> in{" "}
              <code className="font-mono text-ink-dim">backend/.env</code>. Saved in this browser so you won&apos;t need to re-enter it.
            </p>
          </div>

          {error && (
            <div className="rounded-xl border border-critical/30 bg-critical/10 px-3 py-2 text-xs text-critical">
              {error}
            </div>
          )}

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setAuthModalOpen(false)}
              className="rounded-xl border border-ops-line bg-ops-raised/60 px-3 py-1.5 text-xs font-medium text-ink-dim hover:text-ink hover:bg-ops-raised transition cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!token.trim() || submitting}
              className="inline-flex items-center gap-1.5 rounded-xl bg-ai px-3.5 py-1.5 text-xs font-semibold text-white shadow-xs hover:bg-ai/90 disabled:opacity-40 transition cursor-pointer"
            >
              <ShieldCheck size={14} />
              {submitting ? "Unlocking…" : "Unlock Session"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
