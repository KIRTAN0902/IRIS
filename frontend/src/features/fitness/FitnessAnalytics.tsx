/**
 * Fitness Analytics Dashboard:
 * - Full 3-Mode 16-Muscle Interactive Map (Balance, Fatigue, Strength) + skipped-muscle summary
 * - Inline SVG Body-Weight Trend Chart with 7-day moving average & dashed Goal Weight line + quick weigh-in
 * - 365-Day Training Heatmap (52 weeks x 7 days), Streaks, Total Volume & Top PR Leaderboard
 */

import { useMemo, useState } from "react";
import { Award, Flame, Scale, TrendingUp } from "lucide-react";
import {
  MUSCLE_LABELS,
  useFitnessBodyWeight,
  useFitnessMuscleMap,
  useFitnessOverview,
  useLogBodyWeight,
  type BodyWeightEntry,
  type FitnessExercise,
  type HeatmapDay,
  type MuscleMapMode,
} from "@/api/fitness";
import { MuscleMapSvg } from "@/features/fitness/MuscleMapSvg";
import { cn } from "@/lib/format";

export interface FitnessAnalyticsProps {
  catalogExercises: FitnessExercise[];
}

export function FitnessAnalytics({ catalogExercises }: FitnessAnalyticsProps) {
  const [windowDays, setWindowDays] = useState<number>(7);
  const [mapMode, setMapMode] = useState<MuscleMapMode>("balance");
  const [showMovingAvg, setShowMovingAvg] = useState<boolean>(true);
  const [hoveredDay, setHoveredDay] = useState<HeatmapDay | null>(null);

  // Quick weigh-in bar state
  const [weightInput, setWeightInput] = useState<string>("");
  const [goalInput, setGoalInput] = useState<string>("");

  const muscleMapQ = useFitnessMuscleMap(windowDays);
  const overviewQ = useFitnessOverview(365);
  const bodyWeightQ = useFitnessBodyWeight(180);
  const logWeight = useLogBodyWeight();

  const muscleMap = muscleMapQ.data;
  const overview = overviewQ.data;
  const bw = bodyWeightQ.data ?? overview?.body_weight;

  const totalVolume365 = useMemo(() => {
    if (!overview) return 0;
    return overview.heatmap.reduce((acc, d) => acc + d.total_volume_kg, 0);
  }, [overview]);

  // Organize 365 heatmap days into columns (weeks) of 7 rows (Mon..Sun)
  const heatmapWeeks = useMemo(() => {
    const days = overview?.heatmap ?? [];
    if (days.length === 0) return [];
    const weeks: Array<Array<HeatmapDay | null>> = [];
    let currentWeek: Array<HeatmapDay | null> = [];

    // Pad first week so rows align to weekday
    const firstDate = new Date(`${days[0].date}T00:00:00`);
    const firstPad = (firstDate.getDay() + 6) % 7; // Mon=0..Sun=6
    for (let i = 0; i < firstPad; i++) currentWeek.push(null);

    for (const day of days) {
      currentWeek.push(day);
      if (currentWeek.length === 7) {
        weeks.push(currentWeek);
        currentWeek = [];
      }
    }
    if (currentWeek.length > 0) {
      while (currentWeek.length < 7) currentWeek.push(null);
      weeks.push(currentWeek);
    }
    return weeks;
  }, [overview?.heatmap]);

  const handleLogWeight = (e: React.FormEvent) => {
    e.preventDefault();
    const w = Number(weightInput);
    if (!Number.isFinite(w) || w <= 10 || w > 400) return;
    const g = goalInput.trim() ? Number(goalInput) : undefined;
    logWeight.mutate(
      {
        weight_kg: w,
        target_weight_kg: g && Number.isFinite(g) && g > 10 ? g : undefined,
      },
      {
        onSuccess: () => {
          setWeightInput("");
        },
      },
    );
  };

  return (
    <div className="space-y-6 pb-8">
      {/* 1. 3-Mode Muscle Map Explorer */}
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs text-ink-dim">
            <span>Lookback Window:</span>
            {[7, 14, 30].map((d) => (
              <button
                key={d}
                type="button"
                onClick={() => setWindowDays(d)}
                className={cn(
                  "rounded-lg border px-2 py-0.5 text-xs font-medium cursor-pointer tabular-nums",
                  windowDays === d
                    ? "border-ops-line-bright bg-ops-raised text-ink"
                    : "border-ops-line bg-ops-void text-ink-faint hover:text-ink",
                )}
              >
                {d}d
              </button>
            ))}
          </div>

          {muscleMap && (
            <div className="flex flex-wrap items-center gap-2 text-[11px]">
              {muscleMap.summary.fatigued_muscles.length > 0 && (
                <span className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-2 py-0.5 text-rose-300">
                  Fatigued: {muscleMap.summary.fatigued_muscles.slice(0, 3).map((m) => MUSCLE_LABELS[m]).join(", ")}
                </span>
              )}
              {muscleMap.summary.undertrained_muscles.length > 0 && (
                <span className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-amber-300">
                  Undertrained ({muscleMap.summary.undertrained_muscles.length}):{" "}
                  {muscleMap.summary.undertrained_muscles.slice(0, 3).map((m) => MUSCLE_LABELS[m]).join(", ")}
                </span>
              )}
            </div>
          )}
        </div>

        <MuscleMapSvg
          variant="full"
          data={muscleMap}
          mode={mapMode}
          onModeChange={setMapMode}
          catalogExercises={catalogExercises}
        />
      </div>

      {/* 2. KPI Strip + Body-Weight Trend Card */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        {/* Body-Weight Trend SVG Chart */}
        <section className="lg:col-span-8 rounded-2xl border border-ops-line bg-ops-panel p-4 md:p-5 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Scale size={16} className="text-ai" />
              <div>
                <h3 className="text-sm font-bold text-ink">Body-Weight Trend</h3>
                <p className="text-[11px] text-ink-faint tabular-nums">
                  {bw?.latest_weight_kg != null
                    ? `Current: ${bw.latest_weight_kg.toFixed(1)} kg${
                        bw.target_weight_kg != null
                          ? ` · Goal: ${bw.target_weight_kg.toFixed(1)} kg (${(bw.latest_weight_kg - bw.target_weight_kg) >= 0 ? "+" : ""}${(bw.latest_weight_kg - bw.target_weight_kg).toFixed(1)} kg)`
                          : ""
                      }`
                    : "Log your first weigh-in to plot your trend line"}
                </p>
              </div>
            </div>
            <label className="inline-flex items-center gap-1.5 text-[11px] text-ink-dim cursor-pointer select-none">
              <input
                type="checkbox"
                checked={showMovingAvg}
                onChange={(e) => setShowMovingAvg(e.target.checked)}
                className="rounded border-ops-line bg-ops-void"
              />
              7d moving avg
            </label>
          </div>

          <BodyWeightSvgChart
            entries={bw?.entries ?? []}
            targetWeightKg={bw?.target_weight_kg ?? null}
            showMovingAvg={showMovingAvg}
          />

          {/* Compact Inline Weigh-In Bar */}
          <form
            onSubmit={handleLogWeight}
            className="flex flex-wrap items-center gap-2 border-t border-ops-line/60 pt-3"
          >
            <input
              type="number"
              step="0.1"
              min={20}
              max={350}
              required
              value={weightInput}
              onChange={(e) => setWeightInput(e.target.value)}
              placeholder="Today's weight (kg)"
              className="w-40 rounded-xl border border-ops-line bg-ops-void px-3 py-1.5 text-xs tabular-nums text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
            />
            <input
              type="number"
              step="0.1"
              min={20}
              max={350}
              value={goalInput}
              onChange={(e) => setGoalInput(e.target.value)}
              placeholder={bw?.target_weight_kg ? `Goal (${bw.target_weight_kg} kg)` : "Goal kg (optional)"}
              className="w-40 rounded-xl border border-ops-line bg-ops-void px-3 py-1.5 text-xs tabular-nums text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
            />
            <button
              type="submit"
              disabled={logWeight.isPending || !weightInput.trim()}
              className="rounded-xl bg-ai px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-ai/90 disabled:opacity-50 cursor-pointer"
            >
              {logWeight.isPending ? "Saving…" : "Log Weigh-In"}
            </button>
          </form>
        </section>

        {/* Streaks & Top PRs */}
        <section className="lg:col-span-4 rounded-2xl border border-ops-line bg-ops-panel p-4 md:p-5 flex flex-col justify-between gap-4">
          <div className="grid grid-cols-2 gap-2.5">
            <div className="rounded-xl border border-ops-line bg-ops-void p-3">
              <span className="text-[10px] uppercase tracking-wider text-ink-faint flex items-center gap-1">
                <Flame size={11} className="text-amber-400" /> Current Streak
              </span>
              <span className="text-xl font-bold tabular-nums text-ink mt-0.5 block">
                {overview?.current_streak ?? 0}d
              </span>
            </div>
            <div className="rounded-xl border border-ops-line bg-ops-void p-3">
              <span className="text-[10px] uppercase tracking-wider text-ink-faint flex items-center gap-1">
                <TrendingUp size={11} className="text-emerald-400" /> Best Streak
              </span>
              <span className="text-xl font-bold tabular-nums text-ink mt-0.5 block">
                {overview?.longest_streak ?? 0}d
              </span>
            </div>
            <div className="col-span-2 rounded-xl border border-ops-line bg-ops-void p-3 flex items-center justify-between">
              <div>
                <span className="text-[10px] uppercase tracking-wider text-ink-faint block">
                  365d Volume
                </span>
                <span className="text-base font-bold tabular-nums text-ink">
                  {Math.round(totalVolume365).toLocaleString()} kg
                </span>
              </div>
              <div className="text-right">
                <span className="text-[10px] uppercase tracking-wider text-ink-faint block">
                  Sessions
                </span>
                <span className="text-base font-bold tabular-nums text-ink">
                  {overview?.total_sessions ?? 0}
                </span>
              </div>
            </div>
          </div>

          {/* Top PR Leaderboard */}
          <div className="space-y-2">
            <div className="flex items-center gap-1.5 text-xs font-bold text-ink">
              <Award size={14} className="text-amber-400" />
              <span>Top Personal Records</span>
            </div>
            {(overview?.pr_leaderboard ?? []).length === 0 ? (
              <p className="text-xs text-ink-faint py-3">
                Complete a session to populate your e1RM &amp; hold PR leaderboard.
              </p>
            ) : (
              <div className="space-y-1.5 max-h-48 overflow-y-auto pr-0.5">
                {(overview?.pr_leaderboard ?? []).slice(0, 6).map((pr) => (
                  <div
                    key={pr.exercise_slug}
                    className="flex items-center justify-between gap-2 rounded-lg border border-ops-line/70 bg-ops-void/80 px-2.5 py-1.5 text-xs"
                  >
                    <span className="text-ink truncate">{pr.exercise_name}</span>
                    <span className="font-semibold tabular-nums text-ink-dim shrink-0">
                      {pr.best_e1rm > 0
                        ? `${pr.best_e1rm} kg e1RM`
                        : pr.best_duration_s > 0
                          ? `${pr.best_duration_s}s`
                          : "—"}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </section>
      </div>

      {/* 3. 365-Day Training Heatmap */}
      <section className="rounded-2xl border border-ops-line bg-ops-panel p-4 md:p-5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-bold text-ink">365-Day Training Consistency</h3>
            <p className="text-[11px] text-ink-faint tabular-nums">
              {hoveredDay
                ? `${hoveredDay.date}: ${hoveredDay.sessions} session${hoveredDay.sessions === 1 ? "" : "s"} · ${Math.round(hoveredDay.total_volume_kg).toLocaleString()} kg · ${Math.round(hoveredDay.duration_s / 60)}m`
                : "Hover any cell to inspect daily sessions, volume, and duration"}
            </p>
          </div>
          <div className="flex items-center gap-1.5 text-[10.5px] text-ink-faint">
            <span>Less</span>
            {["bg-ops-void border-ops-line", "bg-emerald-950/80 border-emerald-900", "bg-emerald-800/75 border-emerald-700", "bg-emerald-600/80 border-emerald-500", "bg-emerald-400/90 border-emerald-300"].map(
              (cls, idx) => (
                <span key={idx} className={cn("h-2.5 w-2.5 rounded-[2px] border", cls)} />
              ),
            )}
            <span>More</span>
          </div>
        </div>

        <div className="overflow-x-auto pb-1">
          <div className="inline-flex gap-[3px] min-w-max">
            {heatmapWeeks.map((week, wIdx) => (
              <div key={wIdx} className="flex flex-col gap-[3px]">
                {week.map((day, dIdx) => {
                  if (!day) {
                    return <div key={dIdx} className="h-3 w-3 rounded-[2px]" />;
                  }
                  const tone =
                    day.intensity_level === 0
                      ? "bg-ops-void border-ops-line/70"
                      : day.intensity_level === 1
                        ? "bg-emerald-950/90 border-emerald-900/80"
                        : day.intensity_level === 2
                          ? "bg-emerald-800/80 border-emerald-700/80"
                          : day.intensity_level === 3
                            ? "bg-emerald-600/85 border-emerald-500/80"
                            : "bg-emerald-400/90 border-emerald-300/80";
                  return (
                    <button
                      key={day.date}
                      type="button"
                      onMouseEnter={() => setHoveredDay(day)}
                      onFocus={() => setHoveredDay(day)}
                      onMouseLeave={() => setHoveredDay(null)}
                      aria-label={`${day.date}: ${day.sessions} sessions`}
                      className={cn(
                        "h-3 w-3 rounded-[2px] border transition-colors cursor-default",
                        tone,
                        hoveredDay?.date === day.date && "ring-1 ring-ink",
                      )}
                    />
                  );
                })}
              </div>
            ))}
          </div>
        </div>
      </section>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Responsive Inline SVG Body-Weight Trend Chart
// ---------------------------------------------------------------------------

function BodyWeightSvgChart({
  entries,
  targetWeightKg,
  showMovingAvg,
}: {
  entries: BodyWeightEntry[];
  targetWeightKg: number | null;
  showMovingAvg: boolean;
}) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);

  if (entries.length === 0) {
    return (
      <div className="h-44 rounded-xl border border-dashed border-ops-line bg-ops-void/50 flex items-center justify-center text-xs text-ink-faint">
        No weigh-ins recorded yet.
      </div>
    );
  }

  const W = 600;
  const H = 190;
  const PAD_L = 42;
  const PAD_R = 16;
  const PAD_T = 16;
  const PAD_B = 26;

  const weights = entries.map((e) => e.weight_kg);
  const allVals = targetWeightKg != null ? [...weights, targetWeightKg] : weights;
  const rawMin = Math.min(...allVals);
  const rawMax = Math.max(...allVals);
  const span = Math.max(2, rawMax - rawMin);
  const minY = rawMin - span * 0.15;
  const maxY = rawMax + span * 0.15;

  const xFor = (idx: number) =>
    entries.length === 1
      ? PAD_L + (W - PAD_L - PAD_R) / 2
      : PAD_L + (idx / (entries.length - 1)) * (W - PAD_L - PAD_R);

  const yFor = (val: number) =>
    PAD_T + (1 - (val - minY) / Math.max(0.001, maxY - minY)) * (H - PAD_T - PAD_B);

  const linePoints = entries.map((e, i) => `${xFor(i).toFixed(1)},${yFor(e.weight_kg).toFixed(1)}`).join(" ");

  // 7-point trailing moving average
  const maPoints = entries
    .map((_, i) => {
      const start = Math.max(0, i - 6);
      const slice = entries.slice(start, i + 1);
      const avg = slice.reduce((acc, item) => acc + item.weight_kg, 0) / slice.length;
      return `${xFor(i).toFixed(1)},${yFor(avg).toFixed(1)}`;
    })
    .join(" ");

  const yTicks = [minY, (minY + maxY) / 2, maxY];
  const hovered = hoveredIdx != null ? entries[hoveredIdx] : null;

  return (
    <div className="relative">
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-44 select-none" role="img" aria-label="Body weight trend chart">
        {/* Horizontal gridlines */}
        {yTicks.map((t, idx) => {
          const y = yFor(t);
          return (
            <g key={idx}>
              <line x1={PAD_L} x2={W - PAD_R} y1={y} y2={y} stroke="#262f3d" strokeWidth="1" />
              <text x={PAD_L - 6} y={y + 3.5} textAnchor="end" fontSize="10" fill="#7c8798">
                {t.toFixed(1)}
              </text>
            </g>
          );
        })}

        {/* Dashed Goal Weight Line */}
        {targetWeightKg != null && (
          <g>
            <line
              x1={PAD_L}
              x2={W - PAD_R}
              y1={yFor(targetWeightKg)}
              y2={yFor(targetWeightKg)}
              stroke="#34a87d"
              strokeWidth="1.2"
              strokeDasharray="4 4"
            />
            <text
              x={W - PAD_R - 2}
              y={yFor(targetWeightKg) - 4}
              textAnchor="end"
              fontSize="9.5"
              fill="#34a87d"
            >
              Goal {targetWeightKg} kg
            </text>
          </g>
        )}

        {/* 7d Moving Average */}
        {showMovingAvg && entries.length >= 2 && (
          <polyline
            fill="none"
            stroke="#94a3b8"
            strokeWidth="1.5"
            strokeDasharray="3 3"
            points={maPoints}
          />
        )}

        {/* Actual Weigh-in Line */}
        {entries.length >= 2 && (
          <polyline
            fill="none"
            stroke="#569cd6"
            strokeWidth="2"
            strokeLinejoin="round"
            strokeLinecap="round"
            points={linePoints}
          />
        )}

        {/* Data Points */}
        {entries.map((entry, idx) => {
          const cx = xFor(idx);
          const cy = yFor(entry.weight_kg);
          const active = hoveredIdx === idx;
          return (
            <g
              key={entry.id}
              onMouseEnter={() => setHoveredIdx(idx)}
              onMouseLeave={() => setHoveredIdx(null)}
              className="cursor-pointer"
            >
              <circle cx={cx} cy={cy} r={active ? 5 : 3} fill={active ? "#e2e8f0" : "#569cd6"} stroke="#0f141c" strokeWidth="1.2" />
              <circle cx={cx} cy={cy} r={10} fill="transparent" />
            </g>
          );
        })}

        {/* X-axis first & last date labels */}
        <text x={PAD_L} y={H - 6} fontSize="10" fill="#7c8798">
          {entries[0].recorded_date}
        </text>
        {entries.length > 1 && (
          <text x={W - PAD_R} y={H - 6} textAnchor="end" fontSize="10" fill="#7c8798">
            {entries[entries.length - 1].recorded_date}
          </text>
        )}
      </svg>

      {hovered && (
        <div className="absolute right-3 top-2 rounded-lg border border-ops-line-bright bg-ops-void/95 px-2.5 py-1 text-[11px] tabular-nums text-ink shadow-md">
          <span className="font-semibold">{hovered.weight_kg.toFixed(1)} kg</span>
          <span className="text-ink-faint"> · {hovered.recorded_date}</span>
          {hovered.body_fat_pct != null && (
            <span className="text-ink-faint"> · {hovered.body_fat_pct}% BF</span>
          )}
        </div>
      )}
    </div>
  );
}
