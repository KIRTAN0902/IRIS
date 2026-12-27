/**
 * Native IRIS Fitness v2 — Main Horizon -> Fitness Hub.
 *
 * Sub-tabs: Today | Runner | Routines | Analytics | History
 */

import { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Award,
  BarChart3,
  CalendarDays,
  ChevronDown,
  ChevronUp,
  Clock,
  Dumbbell,
  FileSpreadsheet,
  Flame,
  History,
  Layers,
  Play,
  RotateCcw,
  Scale,
  Sparkles,
} from "lucide-react";
import {
  MUSCLE_LABELS,
  useCreateFitnessRoutine,
  useFitnessBodyWeight,
  useFitnessExercises,
  useFitnessMuscleMap,
  useFitnessOverview,
  useFitnessRoutines,
  useFitnessSessions,
  useFitnessToday,
  useLogBodyWeight,
  useStartFitnessSession,
  type FitnessExercise,
  type FitnessRoutine,
  type FitnessSession,
} from "@/api/fitness";
import { FitnessAnalytics } from "@/features/fitness/FitnessAnalytics";
import { MuscleMapSvg } from "@/features/fitness/MuscleMapSvg";
import { QuickLogImportModal } from "@/features/fitness/QuickLogImportModal";
import {
  extractRoutineMuscles,
  RoutineBuilder,
  STARTER_TEMPLATES,
  type StarterTemplate,
} from "@/features/fitness/RoutineBuilder";
import { WorkoutRunner } from "@/features/fitness/WorkoutRunner";
import { cn } from "@/lib/format";

type FitnessTab = "today" | "runner" | "routines" | "analytics" | "history";

export function FitnessPage() {
  const [activeTab, setActiveTab] = useState<FitnessTab>("today");
  const [modalOpen, setModalOpen] = useState(false);
  const [modalInitialTab, setModalInitialTab] = useState<"quick-log" | "import-csv">("quick-log");

  // Inline quick weigh-in from Today Snapshot Strip
  const [weighInOpen, setWeighInOpen] = useState(false);
  const [quickWeight, setQuickWeight] = useState("");
  const [loadingTplId, setLoadingTplId] = useState<string | null>(null);

  const todayQ = useFitnessToday();
  const routinesQ = useFitnessRoutines(false);
  const exercisesQ = useFitnessExercises({ limit: 250 });
  const muscleMapQ = useFitnessMuscleMap(7);
  const overviewQ = useFitnessOverview(365);
  const bodyWeightQ = useFitnessBodyWeight(60);
  const sessionsQ = useFitnessSessions({ limit: 40, status: "completed" });

  const startSession = useStartFitnessSession();
  const createRoutine = useCreateFitnessRoutine();
  const logWeight = useLogBodyWeight();

  const todayData = todayQ.data;
  const routines = routinesQ.data?.items ?? [];
  const catalogExercises = exercisesQ.data?.items ?? [];
  const muscleMap = muscleMapQ.data;
  const overview = overviewQ.data;
  const bodyWeight = bodyWeightQ.data ?? overview?.body_weight;

  const catalogBySlug = useMemo(() => {
    const map = new Map<string, FitnessExercise>();
    for (const ex of catalogExercises) map.set(ex.slug, ex);
    return map;
  }, [catalogExercises]);

  const todayMuscles = useMemo(() => {
    const slugs = (todayData?.targets ?? []).map((t) => t.exercise_slug);
    return extractRoutineMuscles(slugs, catalogBySlug);
  }, [todayData?.targets, catalogBySlug]);

  const workoutsThisWeek = useMemo(() => {
    const wv = overview?.weekly_volume ?? [];
    if (wv.length === 0) return 0;
    return wv[wv.length - 1].sessions;
  }, [overview?.weekly_volume]);

  const openQuickModal = (tab: "quick-log" | "import-csv") => {
    setModalInitialTab(tab);
    setModalOpen(true);
  };

  const handleStartRoutine = (routine: FitnessRoutine) => {
    startSession.mutate(
      {
        routine_id: routine.id,
        title: routine.name,
        session_kind: routine.name.toLowerCase().includes("yoga") ? "yoga" : "strength",
      },
      {
        onSuccess: () => setActiveTab("runner"),
      },
    );
  };

  const handleLoadStarter = async (tpl: StarterTemplate) => {
    setLoadingTplId(tpl.id);
    try {
      for (const r of tpl.routines) {
        await createRoutine.mutateAsync({ ...r, sync_brain: true });
      }
    } finally {
      setLoadingTplId(null);
    }
  };

  const handleQuickWeighIn = (e: React.FormEvent) => {
    e.preventDefault();
    const val = Number(quickWeight);
    if (!Number.isFinite(val) || val <= 10 || val > 400) return;
    logWeight.mutate(
      { weight_kg: val },
      {
        onSuccess: () => {
          setQuickWeight("");
          setWeighInOpen(false);
        },
      },
    );
  };

  const activeSession = todayData?.active_session ?? null;

  return (
    <div className="mx-auto max-w-6xl space-y-5 pb-12">
      {/* Header & Sub-Navigation */}
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-ops-line/80 pb-4">
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-ops-line-bright bg-ops-raised text-ink">
            <Dumbbell size={18} />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-xl font-bold tracking-tight text-ink">Fitness</h1>
              {activeSession && (
                <button
                  type="button"
                  onClick={() => setActiveTab("runner")}
                  className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/35 bg-emerald-500/10 px-2.5 py-0.5 text-[10.5px] font-semibold text-emerald-400 hover:bg-emerald-500/20 cursor-pointer"
                >
                  <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
                  Live: {activeSession.title}
                </button>
              )}
            </div>
            <p className="text-xs text-ink-faint">
              Guided workouts, deterministic progression, 16-muscle recovery analytics &amp; body-weight tracking.
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => openQuickModal("quick-log")}
            className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line-bright bg-ops-raised px-3 py-1.5 text-xs font-medium text-ink hover:bg-ops-raised/80 transition cursor-pointer"
          >
            <Sparkles size={13} className="text-ai" />
            Quick Log
          </button>
          <button
            type="button"
            onClick={() => openQuickModal("import-csv")}
            className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line bg-ops-void px-3 py-1.5 text-xs font-medium text-ink-dim hover:text-ink transition cursor-pointer"
          >
            <FileSpreadsheet size={13} />
            Import CSV
          </button>
        </div>
      </header>

      {/* Sub-Tabs Strip */}
      <nav className="flex items-center gap-1 overflow-x-auto scrollbar-none pb-0.5">
        {(
          [
            ["today", "Today", CalendarDays],
            ["runner", "Runner", Play],
            ["routines", "Routines", Layers],
            ["analytics", "Analytics", BarChart3],
            ["history", "History", History],
          ] as const
        ).map(([key, label, Icon]) => (
          <button
            key={key}
            type="button"
            onClick={() => setActiveTab(key)}
            className={cn(
              "inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium transition whitespace-nowrap cursor-pointer",
              activeTab === key
                ? "bg-ops-raised text-ink font-semibold border border-ops-line-bright shadow-2xs"
                : "text-ink-faint hover:text-ink hover:bg-ops-raised/50 border border-transparent",
            )}
          >
            <Icon size={13} className={activeTab === key ? "text-ai" : "opacity-70"} />
            <span>{label}</span>
            {key === "runner" && activeSession && (
              <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
            )}
          </button>
        ))}
      </nav>

      {/* TAB 1: TODAY HUB */}
      {activeTab === "today" && (
        <div className="space-y-5">
          {/* Active Session Resume Banner OR Smart Next-Session Hero Card */}
          {activeSession ? (
            <section className="rounded-2xl border border-emerald-500/35 bg-ops-panel p-5 flex flex-wrap items-center justify-between gap-4">
              <div className="space-y-1">
                <span className="text-[10.5px] font-bold uppercase tracking-wider text-emerald-400">
                  Workout In Progress
                </span>
                <h2 className="text-xl font-bold text-ink">{activeSession.title}</h2>
                <p className="text-xs text-ink-dim tabular-nums">
                  {activeSession.sets.filter((s) => s.is_completed).length} sets logged ·{" "}
                  {Math.round(activeSession.total_volume_kg).toLocaleString()} kg volume
                </p>
              </div>
              <button
                type="button"
                onClick={() => setActiveTab("runner")}
                className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-600 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-500 transition cursor-pointer"
              >
                <Play size={13} className="fill-current" />
                Resume Workout
              </button>
            </section>
          ) : todayData?.routine ? (
            <section className="rounded-2xl border border-ops-line bg-ops-panel p-5 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="space-y-1.5 min-w-0 flex-1">
                  <span className="text-[10.5px] font-bold uppercase tracking-wider text-ai">
                    Today&apos;s Recommended Session
                  </span>
                  <h2 className="text-xl font-bold text-ink">{todayData.routine.name}</h2>
                  <p className="text-xs text-ink-dim">{todayData.selection_reason}</p>
                </div>

                <div className="flex items-center gap-3 shrink-0">
                  <MuscleMapSvg
                    variant="mini"
                    primaryMuscles={todayMuscles.primary}
                    secondaryMuscles={todayMuscles.secondary}
                  />
                  <button
                    type="button"
                    disabled={startSession.isPending}
                    onClick={() => handleStartRoutine(todayData.routine!)}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-ai px-4 py-2.5 text-xs font-semibold text-white hover:bg-ai/90 transition cursor-pointer disabled:opacity-50"
                  >
                    <Play size={13} className="fill-current" />
                    {startSession.isPending ? "Starting…" : "Start Workout"}
                  </button>
                </div>
              </div>

              {/* Exercise Preview List + Transparent Progression Highlights */}
              {todayData.targets.length > 0 && (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-2 pt-2 border-t border-ops-line/60">
                  {todayData.targets.map((t) => (
                    <div
                      key={t.routine_exercise_id}
                      className="rounded-xl border border-ops-line/70 bg-ops-void/70 px-3 py-2 flex items-start justify-between gap-2"
                    >
                      <div className="min-w-0">
                        <p className="text-xs font-semibold text-ink truncate">{t.exercise_name}</p>
                        <p
                          className={cn(
                            "text-[11px] mt-0.5 truncate",
                            t.deload_recommended || t.stalled ? "text-amber-300" : "text-ink-faint",
                          )}
                          title={t.reason}
                        >
                          {t.reason}
                        </p>
                      </div>
                      <span className="text-[11px] font-semibold tabular-nums text-ink-dim shrink-0">
                        {t.target_duration_s
                          ? `${t.target_sets}×${t.target_duration_s}s`
                          : `${t.target_sets}×${t.target_reps ?? t.target_reps_min ?? 10}${
                              t.target_weight_kg != null ? ` @ ${t.target_weight_kg}kg` : ""
                            }`}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </section>
          ) : (
            /* First-Time Empty State with 1-Click Starter Templates + Quick Log CTA */
            <section className="rounded-2xl border border-dashed border-ops-line-bright bg-ops-panel/70 p-6 space-y-5">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="text-base font-bold text-ink">Set Up Your Training Split</h2>
                  <p className="text-xs text-ink-dim mt-0.5">
                    Load a 1-click starter template below, quick-log today&apos;s session from text, or build your own split.
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => openQuickModal("quick-log")}
                    className="inline-flex items-center gap-1.5 rounded-xl bg-ai px-3.5 py-2 text-xs font-semibold text-white hover:bg-ai/90 cursor-pointer"
                  >
                    <Sparkles size={13} />
                    Quick Log Workout
                  </button>
                  <button
                    type="button"
                    onClick={() => setActiveTab("routines")}
                    className="rounded-xl border border-ops-line-bright bg-ops-raised px-3 py-2 text-xs font-medium text-ink hover:bg-ops-raised/80 cursor-pointer"
                  >
                    Custom Builder
                  </button>
                </div>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                {STARTER_TEMPLATES.map((tpl) => (
                  <button
                    key={tpl.id}
                    type="button"
                    disabled={loadingTplId !== null}
                    onClick={() => void handleLoadStarter(tpl)}
                    className="flex items-center justify-between gap-3 rounded-xl border border-ops-line bg-ops-void/80 p-3.5 text-left hover:border-ai/50 transition cursor-pointer disabled:opacity-50"
                  >
                    <div className="min-w-0">
                      <p className="text-xs font-bold text-ink">{tpl.label}</p>
                      <p className="text-[11px] text-ink-faint mt-0.5">{tpl.subtitle}</p>
                    </div>
                    <span className="rounded-lg border border-ops-line-bright bg-ops-raised px-2.5 py-1 text-[11px] font-semibold text-ink shrink-0">
                      {loadingTplId === tpl.id ? "Loading…" : "Use Plan"}
                    </span>
                  </button>
                ))}
              </div>
            </section>
          )}

          {/* Compact Snapshot Strip */}
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5">
            {/* Body Weight + 1-click Weigh-In */}
            <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[10.5px] font-semibold uppercase tracking-wider text-ink-faint flex items-center gap-1.5">
                  <Scale size={12} className="text-ai" /> Body Weight
                </span>
                <button
                  type="button"
                  onClick={() => setWeighInOpen((v) => !v)}
                  className="text-[11px] font-medium text-ai hover:underline cursor-pointer"
                >
                  {weighInOpen ? "Cancel" : "+ Weigh-in"}
                </button>
              </div>
              {weighInOpen ? (
                <form onSubmit={handleQuickWeighIn} className="flex items-center gap-1.5 pt-0.5">
                  <input
                    type="number"
                    step="0.1"
                    min={20}
                    max={350}
                    autoFocus
                    required
                    value={quickWeight}
                    onChange={(e) => setQuickWeight(e.target.value)}
                    placeholder="kg"
                    className="w-24 rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
                  />
                  <button
                    type="submit"
                    disabled={logWeight.isPending}
                    className="rounded-lg bg-ai px-2.5 py-1 text-xs font-semibold text-white hover:bg-ai/90 cursor-pointer"
                  >
                    Save
                  </button>
                </form>
              ) : (
                <div>
                  <p className="text-xl font-bold tabular-nums text-ink">
                    {bodyWeight?.latest_weight_kg != null ? `${bodyWeight.latest_weight_kg.toFixed(1)} kg` : "—"}
                  </p>
                  <p className="text-[11px] text-ink-faint tabular-nums">
                    {bodyWeight?.latest_weight_kg != null && bodyWeight?.target_weight_kg != null
                      ? `${bodyWeight.latest_weight_kg - bodyWeight.target_weight_kg >= 0 ? "+" : ""}${(
                          bodyWeight.latest_weight_kg - bodyWeight.target_weight_kg
                        ).toFixed(1)} kg vs ${bodyWeight.target_weight_kg} kg goal`
                      : "Tap + Weigh-in to start trend"}
                  </p>
                </div>
              )}
            </div>

            {/* Current Streak */}
            <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 space-y-1.5">
              <span className="text-[10.5px] font-semibold uppercase tracking-wider text-ink-faint flex items-center gap-1.5">
                <Flame size={12} className="text-amber-400" /> Training Streak
              </span>
              <p className="text-xl font-bold tabular-nums text-ink">{overview?.current_streak ?? 0} days</p>
              <p className="text-[11px] text-ink-faint tabular-nums">
                Longest streak: {overview?.longest_streak ?? 0}d
              </p>
            </div>

            {/* Workouts This Week */}
            <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 space-y-1.5">
              <span className="text-[10.5px] font-semibold uppercase tracking-wider text-ink-faint flex items-center gap-1.5">
                <Activity size={12} className="text-emerald-400" /> This Week
              </span>
              <p className="text-xl font-bold tabular-nums text-ink">
                {workoutsThisWeek} session{workoutsThisWeek === 1 ? "" : "s"}
              </p>
              <p className="text-[11px] text-ink-faint tabular-nums">
                {overview?.total_sessions ?? 0} completed all-time
              </p>
            </div>
          </div>

          {/* Mini Recovery Alert */}
          {muscleMap && (
            <section className="rounded-2xl border border-ops-line bg-ops-panel p-4 flex flex-wrap items-center justify-between gap-4">
              <div className="flex flex-wrap items-center gap-4 text-xs">
                <div className="flex items-center gap-2">
                  <AlertTriangle size={14} className="text-rose-400 shrink-0" />
                  <span className="text-ink-dim">Fatigued:</span>
                  <span className="font-semibold text-ink">
                    {muscleMap.summary.fatigued_muscles.length > 0
                      ? muscleMap.summary.fatigued_muscles
                          .slice(0, 3)
                          .map((m) => MUSCLE_LABELS[m])
                          .join(", ")
                      : "All muscles fresh / recovering"}
                  </span>
                </div>
                <span className="hidden sm:inline text-ops-line-bright">|</span>
                <div className="flex items-center gap-2">
                  <span className="text-ink-dim">Undertrained (7d):</span>
                  <span className="font-semibold text-ink">
                    {muscleMap.summary.undertrained_muscles.length > 0
                      ? muscleMap.summary.undertrained_muscles
                          .slice(0, 3)
                          .map((m) => MUSCLE_LABELS[m])
                          .join(", ")
                      : "Balanced across muscle groups"}
                  </span>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setActiveTab("analytics")}
                className="text-xs font-medium text-ai hover:underline cursor-pointer shrink-0"
              >
                Inspect Muscle Map →
              </button>
            </section>
          )}
        </div>
      )}

      {/* TAB 2: GUIDED RUNNER */}
      {activeTab === "runner" && (
        <WorkoutRunner
          todayData={todayData}
          catalogExercises={catalogExercises}
          onFinished={() => setActiveTab("history")}
        />
      )}

      {/* TAB 3: ROUTINES & PROGRESSION BUILDER */}
      {activeTab === "routines" && (
        <RoutineBuilder
          routines={routines}
          catalogExercises={catalogExercises}
          onStartRoutine={handleStartRoutine}
        />
      )}

      {/* TAB 4: ANALYTICS */}
      {activeTab === "analytics" && <FitnessAnalytics catalogExercises={catalogExercises} />}

      {/* TAB 5: HISTORY */}
      {activeTab === "history" && (
        <SessionHistoryList
          sessions={sessionsQ.data?.items ?? []}
          isLoading={sessionsQ.isLoading}
          catalogBySlug={catalogBySlug}
          onRepeatSession={(sess) => {
            startSession.mutate(
              {
                routine_id: sess.routine_id,
                title: sess.title,
                session_kind: sess.session_kind,
              },
              { onSuccess: () => setActiveTab("runner") },
            );
          }}
        />
      )}

      {/* Quick-Log & CSV Import Modal */}
      <QuickLogImportModal
        open={modalOpen}
        initialTab={modalInitialTab}
        onClose={() => setModalOpen(false)}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Collapsible Session History List
// ---------------------------------------------------------------------------

function SessionHistoryList({
  sessions,
  isLoading,
  catalogBySlug,
  onRepeatSession,
}: {
  sessions: FitnessSession[];
  isLoading: boolean;
  catalogBySlug: Map<string, FitnessExercise>;
  onRepeatSession: (sess: FitnessSession) => void;
}) {
  const [expandedId, setExpandedId] = useState<number | null>(null);

  if (isLoading) {
    return (
      <div className="space-y-2.5">
        {[0, 1, 2].map((i) => (
          <div key={i} className="h-16 rounded-2xl border border-ops-line bg-ops-panel animate-pulse" />
        ))}
      </div>
    );
  }

  if (sessions.length === 0) {
    return (
      <div className="rounded-2xl border border-dashed border-ops-line-bright bg-ops-panel/60 p-10 text-center space-y-1.5">
        <History size={24} className="mx-auto text-ink-faint" />
        <p className="text-sm font-semibold text-ink">No completed sessions yet</p>
        <p className="text-xs text-ink-dim">
          Finish a guided workout, quick-log text, or import a Hevy/Strong CSV to build your training log.
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-2.5">
      {sessions.map((sess) => {
        const expanded = expandedId === sess.id;
        const prCount = sess.sets.filter((s) => s.is_pr).length;
        const dateStr = (sess.ended_at ?? sess.started_at ?? "").slice(0, 10);
        const durMin = sess.duration_s ? Math.max(1, Math.round(sess.duration_s / 60)) : 0;

        // Group sets by exercise_slug for clean breakdown
        const grouped = new Map<string, typeof sess.sets>();
        for (const st of sess.sets) {
          const list = grouped.get(st.exercise_slug) ?? [];
          list.push(st);
          grouped.set(st.exercise_slug, list);
        }

        return (
          <div
            key={sess.id}
            className="rounded-2xl border border-ops-line bg-ops-panel overflow-hidden transition hover:border-ops-line-bright"
          >
            <div className="flex flex-wrap items-center justify-between gap-3 p-4">
              <button
                type="button"
                onClick={() => setExpandedId(expanded ? null : sess.id)}
                className="flex items-center gap-3 min-w-0 flex-1 text-left cursor-pointer"
              >
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-sm font-bold text-ink truncate">{sess.title}</h3>
                    <span className="rounded-md border border-ops-line bg-ops-void px-1.5 py-0.5 text-[10px] uppercase text-ink-faint">
                      {sess.session_kind}
                    </span>
                    {prCount > 0 && (
                      <span className="inline-flex items-center gap-1 rounded-full border border-amber-500/35 bg-amber-500/10 px-2 py-0.5 text-[10px] font-semibold text-amber-300">
                        <Award size={10} />
                        {prCount} PR{prCount === 1 ? "" : "s"}
                      </span>
                    )}
                  </div>
                  <p className="text-xs text-ink-faint tabular-nums mt-0.5 flex flex-wrap items-center gap-2">
                    <span>{dateStr || "Completed"}</span>
                    <span>·</span>
                    <span>{sess.sets.length} sets</span>
                    <span>·</span>
                    <span>{Math.round(sess.total_volume_kg).toLocaleString()} kg</span>
                    {durMin > 0 && (
                      <>
                        <span>·</span>
                        <span className="inline-flex items-center gap-0.5">
                          <Clock size={10} /> {durMin}m
                        </span>
                      </>
                    )}
                  </p>
                </div>
              </button>

              <div className="flex items-center gap-1.5 shrink-0">
                <button
                  type="button"
                  onClick={() => onRepeatSession(sess)}
                  className="inline-flex items-center gap-1 rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs text-ink-dim hover:text-ink cursor-pointer"
                >
                  <RotateCcw size={11} />
                  Log Again
                </button>
                <button
                  type="button"
                  onClick={() => setExpandedId(expanded ? null : sess.id)}
                  aria-label="Toggle session details"
                  className="rounded-lg p-1.5 text-ink-faint hover:text-ink cursor-pointer"
                >
                  {expanded ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
                </button>
              </div>
            </div>

            {expanded && (
              <div className="border-t border-ops-line/70 bg-ops-void/60 px-4 py-3 space-y-2.5">
                {sess.notes && <p className="text-xs text-ink-dim italic">{sess.notes}</p>}
                {Array.from(grouped.entries()).map(([slug, sets]) => {
                  const exName = catalogBySlug.get(slug)?.name ?? slug.replace(/-/g, " ");
                  return (
                    <div key={slug} className="space-y-1">
                      <p className="text-xs font-semibold text-ink">{exName}</p>
                      <div className="flex flex-wrap gap-1.5">
                        {sets.map((st) => (
                          <span
                            key={st.id}
                            className={cn(
                              "inline-flex items-center gap-1 rounded-lg border px-2 py-0.5 text-[11px] tabular-nums",
                              st.is_pr
                                ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
                                : "border-ops-line bg-ops-panel text-ink-dim",
                            )}
                          >
                            {st.set_type === "warmup" ? "W" : `#${st.set_order}`}:{" "}
                            {st.duration_s
                              ? `${st.duration_s}s`
                              : `${st.weight_kg ?? 0}kg × ${st.reps ?? 0}`}
                            {st.rpe ? ` @${st.rpe}` : ""}
                            {st.is_pr && <Award size={10} />}
                          </span>
                        ))}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
