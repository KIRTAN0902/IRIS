/**
 * Quick-Log (Freeform Text) & CSV Importer Modal (Hevy / Strong / Generic).
 *
 * Calls Pass 1's:
 * - `POST /api/workouts/v2/quick-log` (`commit: false` for preview, `commit: true` for instant save)
 * - `POST /api/workouts/v2/import/csv` (file upload or pasted CSV text)
 */

import { useState } from "react";
import { CheckCircle2, FileSpreadsheet, Sparkles, Upload, X } from "lucide-react";
import {
  useImportWorkoutCsv,
  useQuickLogWorkout,
  type CsvImportResponse,
  type QuickLogResponse,
} from "@/api/fitness";
import { cn } from "@/lib/format";

export interface QuickLogImportModalProps {
  open: boolean;
  initialTab?: "quick-log" | "import-csv";
  onClose: () => void;
}

export function QuickLogImportModal({
  open,
  initialTab = "quick-log",
  onClose,
}: QuickLogImportModalProps) {
  const [tab, setTab] = useState<"quick-log" | "import-csv">(initialTab);
  const [text, setText] = useState("");
  const [title, setTitle] = useState("");
  const [preview, setPreview] = useState<QuickLogResponse | null>(null);

  const [csvText, setCsvText] = useState("");
  const [csvFormat, setCsvFormat] = useState<"auto" | "hevy" | "strong" | "generic">("auto");
  const [importResult, setImportResult] = useState<CsvImportResponse | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const quickLog = useQuickLogWorkout();
  const importCsv = useImportWorkoutCsv();

  if (!open) return null;

  const handlePreview = () => {
    if (!text.trim()) return;
    setErrorMsg(null);
    quickLog.mutate(
      { text: text.trim(), commit: false, title: title.trim() || null },
      {
        onSuccess: (res) => setPreview(res),
        onError: (err) => setErrorMsg(err.message || "Could not parse workout text."),
      },
    );
  };

  const handleCommitQuickLog = () => {
    if (!text.trim()) return;
    setErrorMsg(null);
    quickLog.mutate(
      { text: text.trim(), commit: true, title: title.trim() || null },
      {
        onSuccess: () => {
          setText("");
          setTitle("");
          setPreview(null);
          onClose();
        },
        onError: (err) => setErrorMsg(err.message || "Could not save quick-logged workout."),
      },
    );
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      setCsvText(String(reader.result ?? ""));
      setImportResult(null);
      setErrorMsg(null);
    };
    reader.readAsText(file);
  };

  const handleImportCsv = () => {
    if (!csvText.trim()) return;
    setErrorMsg(null);
    importCsv.mutate(
      { csv_text: csvText.trim(), format: csvFormat },
      {
        onSuccess: (res) => setImportResult(res),
        onError: (err) => setErrorMsg(err.message || "CSV import failed. Check header format."),
      },
    );
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-xs">
      <div className="w-full max-w-2xl rounded-2xl border border-ops-line-bright bg-ops-panel shadow-2xl overflow-hidden">
        {/* Modal Header + Tabs */}
        <div className="flex items-center justify-between border-b border-ops-line px-5 py-3.5">
          <div className="inline-flex rounded-xl border border-ops-line bg-ops-void p-0.5">
            <button
              type="button"
              onClick={() => {
                setTab("quick-log");
                setErrorMsg(null);
              }}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-lg px-3 py-1 text-xs font-medium cursor-pointer",
                tab === "quick-log" ? "bg-ops-raised text-ink" : "text-ink-faint hover:text-ink",
              )}
            >
              <Sparkles size={13} className="text-ai" />
              Quick Log (Text)
            </button>
            <button
              type="button"
              onClick={() => {
                setTab("import-csv");
                setErrorMsg(null);
              }}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-lg px-3 py-1 text-xs font-medium cursor-pointer",
                tab === "import-csv" ? "bg-ops-raised text-ink" : "text-ink-faint hover:text-ink",
              )}
            >
              <FileSpreadsheet size={13} className="text-emerald-400" />
              Import CSV
            </button>
          </div>

          <button type="button" onClick={onClose} className="rounded-lg p-1 text-ink-faint hover:text-ink cursor-pointer">
            <X size={16} />
          </button>
        </div>

        <div className="p-5 space-y-4 max-h-[75vh] overflow-y-auto">
          {errorMsg && (
            <div className="rounded-xl border border-critical/40 bg-critical/10 px-3 py-2 text-xs text-critical">
              {errorMsg}
            </div>
          )}

          {tab === "quick-log" ? (
            <>
              <div className="space-y-1.5">
                <label className="text-xs font-semibold text-ink-dim block">Session Title (optional)</label>
                <input
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="e.g. Evening Push + Core"
                  className="w-full rounded-xl border border-ops-line bg-ops-void px-3 py-2 text-xs text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
                />
              </div>

              <div className="space-y-1.5">
                <label className="text-xs font-semibold text-ink-dim block">
                  Natural Workout Text
                </label>
                <textarea
                  rows={4}
                  value={text}
                  onChange={(e) => {
                    setText(e.target.value);
                    setPreview(null);
                  }}
                  placeholder="incline db press 6kg 3x12, shoulder press 6kg 3x10, lateral raises 4kg 3x15, plank 60s"
                  className="w-full rounded-xl border border-ops-line bg-ops-void px-3 py-2.5 text-xs text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
                />
                <p className="text-[11px] text-ink-faint">
                  Supports kg/lbs, sets×reps, hold seconds/minutes, distance km/mi, and RPE/RIR.
                </p>
              </div>

              {/* Preview Parse Output */}
              {preview && (
                <div className="rounded-xl border border-ops-line bg-ops-void/80 p-3.5 space-y-2.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-semibold text-ink">
                      Parsed {preview.parsed_count} exercise{preview.parsed_count === 1 ? "" : "s"} ({preview.total_sets} sets)
                    </span>
                    <span className="rounded-md border border-ops-line bg-ops-panel px-2 py-0.5 text-[10.5px] uppercase text-ink-dim">
                      {preview.session_kind}
                    </span>
                  </div>
                  <div className="space-y-1.5">
                    {preview.items.map((item, idx) => (
                      <div
                        key={idx}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-ops-line/70 bg-ops-panel px-3 py-2 text-xs"
                      >
                        <div className="min-w-0">
                          <span className="font-semibold text-ink">{item.exercise_name}</span>
                          <span
                            className={cn(
                              "ml-2 rounded-full border px-1.5 py-0.5 text-[10px] font-medium tabular-nums",
                              item.matched
                                ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-400"
                                : "border-amber-500/30 bg-amber-500/10 text-amber-300",
                            )}
                          >
                            {item.matched ? `${Math.round(item.match_score * 100)}% match` : "New custom"}
                          </span>
                        </div>
                        <span className="text-ink-dim tabular-nums">
                          {item.sets.length}×
                          {item.sets[0]?.duration_s
                            ? `${item.sets[0].duration_s}s`
                            : `${item.sets[0]?.reps ?? "?"}${item.sets[0]?.weight_kg != null ? ` @ ${item.sets[0].weight_kg} kg` : ""}`}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-1">
                <button
                  type="button"
                  disabled={!text.trim() || quickLog.isPending}
                  onClick={handlePreview}
                  className="rounded-xl border border-ops-line-bright bg-ops-raised px-3.5 py-2 text-xs font-medium text-ink hover:bg-ops-raised/80 disabled:opacity-50 cursor-pointer"
                >
                  Preview Parse
                </button>
                <button
                  type="button"
                  disabled={!text.trim() || quickLog.isPending}
                  onClick={handleCommitQuickLog}
                  className="rounded-xl bg-ai px-4 py-2 text-xs font-semibold text-white hover:bg-ai/90 disabled:opacity-50 cursor-pointer"
                >
                  {quickLog.isPending ? "Saving…" : "Save Session"}
                </button>
              </div>
            </>
          ) : (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line-bright bg-ops-raised px-3 py-1.5 text-xs font-medium text-ink hover:bg-ops-raised/80 cursor-pointer">
                  <Upload size={13} />
                  <span>Upload .csv File</span>
                  <input type="file" accept=".csv,text/csv" onChange={handleFileChange} className="hidden" />
                </label>

                <div className="flex items-center gap-2 text-xs text-ink-dim">
                  <span>Format:</span>
                  <select
                    value={csvFormat}
                    onChange={(e) => setCsvFormat(e.target.value as "auto" | "hevy" | "strong" | "generic")}
                    className="rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs text-ink"
                  >
                    <option value="auto">Auto-Detect</option>
                    <option value="hevy">Hevy</option>
                    <option value="strong">Strong</option>
                    <option value="generic">Generic</option>
                  </select>
                </div>
              </div>

              <textarea
                rows={6}
                value={csvText}
                onChange={(e) => {
                  setCsvText(e.target.value);
                  setImportResult(null);
                }}
                placeholder={"Date,Workout Name,Exercise Name,Set Order,Weight,Reps,Seconds,RPE\n2026-12-22 08:30:00,Push Day,Incline Dumbbell Press,1,8,12,0,8"}
                className="w-full rounded-xl border border-ops-line bg-ops-void px-3 py-2.5 font-mono text-[11px] text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
              />

              {importResult && (
                <div className="rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-3 flex items-start gap-2.5 text-xs text-emerald-300">
                  <CheckCircle2 size={16} className="shrink-0 mt-0.5" />
                  <div className="space-y-0.5">
                    <p className="font-semibold">
                      Imported {importResult.sessions_imported} session{importResult.sessions_imported === 1 ? "" : "s"} ({importResult.sets_imported} sets)
                    </p>
                    <p className="text-[11px] text-emerald-200/80">
                      Format detected: {importResult.detected_format} · {importResult.rows_parsed} rows parsed ·{" "}
                      {importResult.exercises_created} custom exercise{importResult.exercises_created === 1 ? "" : "s"} created.
                    </p>
                  </div>
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-1">
                <button
                  type="button"
                  onClick={onClose}
                  className="rounded-xl border border-ops-line px-3.5 py-2 text-xs font-medium text-ink-dim hover:text-ink cursor-pointer"
                >
                  Close
                </button>
                <button
                  type="button"
                  disabled={!csvText.trim() || importCsv.isPending}
                  onClick={handleImportCsv}
                  className="rounded-xl bg-ai px-4 py-2 text-xs font-semibold text-white hover:bg-ai/90 disabled:opacity-50 cursor-pointer"
                >
                  {importCsv.isPending ? "Importing…" : "Import Workouts"}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
