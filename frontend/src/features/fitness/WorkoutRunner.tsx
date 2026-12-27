/**
 * Guided Live Workout Runner.
 *
 * Features:
 * - Active session management with elapsed session clock & notes
 * - Transparent Pass 1 Progression Pill per exercise (target + exact `reason` + deload/stall cue)
 * - Rich set types: warmup (W), working (1..N), superset (SS grouped), dropset (D), rest_pause (RP)
 * - Kind-adaptive inputs: Strength (kg + reps), Timed/Yoga (sec + inline countdown), Cardio (sec + km/h + km)
 * - Optimistic set completion via TanStack Query + inline PR badge + auto-start rest timer
 * - Timestamp-anchored Rest Timer (`targetEndMs = Date.now() + s*1000`) with -15s/+15s/Skip & Web Audio chime
 * - Post-workout summary modal (volume, sets, duration, PRs, Brain v2 milestone sync status)
 */

import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Award,
  Check,
  Clock,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Search,
  Sparkles,
  Timer,
  Trash2,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import {
  useAddFitnessSet,
  useDeleteFitnessSet,
  useFinishFitnessSession,
  useFitnessExercises,
  useStartFitnessSession,
  useUpdateFitnessSet,
  type ExerciseKind,
  type FitnessExercise,
  type FitnessSession,
  type ProgressionTarget,
  type SetType,
  type TodayWorkoutPayload,
} from "@/api/fitness";
import { cn } from "@/lib/format";

const SET_TYPES: Array<{ value: SetType; short: string; label: string; badge: string }> = [
  { value: "working", short: "N", label: "Working", badge: "bg-ops-raised text-ink-dim border-ops-line-bright" },
  { value: "warmup", short: "W", label: "Warmup", badge: "bg-amber-500/10 text-amber-400 border-amber-500/30" },
  { value: "superset", short: "SS", label: "Superset", badge: "bg-sky-500/10 text-sky-400 border-sky-500/30" },
  { value: "dropset", short: "D", label: "Dropset", badge: "bg-purple-500/10 text-purple-300 border-purple-500/30" },
  { value: "rest_pause", short: "RP", label: "Rest-Pause", badge: "bg-teal-500/10 text-teal-300 border-teal-500/30" },
];

const RPE_OPTIONS = [6, 7, 7.5, 8, 8.5, 9, 9.5, 10];

function playSubtleChime(): void {
  try {
    const AudioCtx =
      window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(660, now);
    osc.frequency.exponentialRampToValueAtTime(880, now + 0.14);
    gain.gain.setValueAtTime(0.001, now);
    gain.gain.exponentialRampToValueAtTime(0.08, now + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.35);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + 0.36);
    setTimeout(() => {
      void ctx.close().catch(() => {});
    }, 500);
  } catch {
    // AudioContext blocked or unavailable
  }
}

function fmtClock(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (hrs > 0) {
    return `${hrs}:${String(mins).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
  }
  return `${String(mins).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
}

interface DraftRow {
  localId: string;
  setId?: number;
  set_order: number;
  set_type: SetType;
  superset_group: string | null;
  weight_kg: string;
  reps: string;
  duration_s: string;
  speed_kph: string;
  distance_km: string;
  rpe: number | null;
  is_completed: boolean;
  is_pr: boolean;
  prevHint: string;
}

interface ExerciseBlock {
  slug: string;
  name: string;
  kind: ExerciseKind;
  restSeconds: number;
  supersetGroup: string | null;
  target?: ProgressionTarget;
}

export interface WorkoutRunnerProps {
  todayData?: TodayWorkoutPayload;
  catalogExercises: FitnessExercise[];
  onFinished?: () => void;
}

export function WorkoutRunner({ todayData, catalogExercises, onFinished }: WorkoutRunnerProps) {
  const startSession = useStartFitnessSession();
  const addSet = useAddFitnessSet();
  const updateSet = useUpdateFitnessSet();
  const deleteSet = useDeleteFitnessSet();
  const finishSession = useFinishFitnessSession();

  const activeSession = todayData?.active_session ?? null;

  // Extra exercises added mid-workout before any set is logged for them
  const [addedSlugs, setAddedSlugs] = useState<string[]>([]);
  // Local editable drafts per exercise slug (merged with persisted session sets)
  const [draftRowsBySlug, setDraftRowsBySlug] = useState<Record<string, DraftRow[]>>({});
  const [notes, setNotes] = useState<string>(activeSession?.notes ?? "");
  const [elapsedS, setElapsedS] = useState<number>(0);

  // Rest timer (timestamp-anchored against Date.now())
  const [restTargetEndMs, setRestTargetEndMs] = useState<number | null>(null);
  const [restRemainingS, setRestRemainingS] = useState<number>(0);
  const [muted, setMuted] = useState<boolean>(false);
  const chimePlayedRef = useRef<boolean>(false);

  // Exercise picker modal state
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState("");
  const pickerSearch = useFitnessExercises({ q: pickerQuery, limit: 30 });

  // Post-workout summary modal
  const [finishedSummary, setFinishedSummary] = useState<FitnessSession | null>(null);

  const catalogBySlug = useMemo(() => {
    const map = new Map<string, FitnessExercise>();
    for (const ex of catalogExercises) map.set(ex.slug, ex);
    return map;
  }, [catalogExercises]);

  const targetsBySlug = useMemo(() => {
    const map = new Map<string, ProgressionTarget>();
    for (const t of todayData?.targets ?? []) map.set(t.exercise_slug, t);
    return map;
  }, [todayData?.targets]);

  // Sync session notes when switching active session
  useEffect(() => {
    setNotes(activeSession?.notes ?? "");
  }, [activeSession?.id]);

  // Elapsed session clock anchored to started_at
  useEffect(() => {
    if (!activeSession?.started_at) {
      setElapsedS(0);
      return;
    }
    const parsedMs = Date.parse(activeSession.started_at.endsWith("Z") ? activeSession.started_at : `${activeSession.started_at}Z`);
    const startMs = Number.isFinite(parsedMs) ? parsedMs : Date.now();
    const tick = () => setElapsedS(Math.max(0, Math.floor((Date.now() - startMs) / 1000)));
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [activeSession?.id, activeSession?.started_at]);

  // Timestamp-anchored Rest Timer tick (250ms against Date.now())
  useEffect(() => {
    if (restTargetEndMs === null) {
      setRestRemainingS(0);
      return;
    }
    const tick = () => {
      const rem = Math.ceil((restTargetEndMs - Date.now()) / 1000);
      if (rem <= 0) {
        setRestRemainingS(0);
        setRestTargetEndMs(null);
        if (!chimePlayedRef.current) {
          chimePlayedRef.current = true;
          if (!muted) playSubtleChime();
        }
      } else {
        setRestRemainingS(rem);
      }
    };
    tick();
    const id = window.setInterval(tick, 250);
    return () => window.clearInterval(id);
  }, [restTargetEndMs, muted]);

  const triggerRestTimer = (seconds: number) => {
    const dur = Math.max(10, Math.min(600, Math.round(seconds || 60)));
    chimePlayedRef.current = false;
    setRestTargetEndMs(Date.now() + dur * 1000);
    setRestRemainingS(dur);
  };

  const adjustRestTimer = (deltaS: number) => {
    setRestTargetEndMs((cur) => {
      const base = cur ?? Date.now();
      const next = base + deltaS * 1000;
      if (next <= Date.now()) return null;
      return next;
    });
  };

  // Ordered exercise blocks for the active session
  const exerciseBlocks: ExerciseBlock[] = useMemo(() => {
    if (!activeSession) return [];
    const seen = new Set<string>();
    const blocks: ExerciseBlock[] = [];

    const pushSlug = (slug: string) => {
      if (seen.has(slug)) return;
      seen.add(slug);
      const t = targetsBySlug.get(slug);
      const cat = catalogBySlug.get(slug);
      blocks.push({
        slug,
        name: t?.exercise_name ?? cat?.name ?? slug.replace(/-/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()),
        kind: (t?.kind ?? cat?.kind ?? "strength") as ExerciseKind,
        restSeconds: t?.rest_seconds ?? cat?.default_rest_s ?? 60,
        supersetGroup: t?.superset_group ?? null,
        target: t,
      });
    };

    // 1. If session belongs to today's routine, include routine exercises in order
    if (activeSession.routine_id && todayData?.routine?.id === activeSession.routine_id) {
      for (const t of todayData.targets) pushSlug(t.exercise_slug);
    }
    // 2. Include any exercises already present in session.sets
    for (const s of activeSession.sets) pushSlug(s.exercise_slug);
    // 3. Include exercises added via "+ Add Exercise"
    for (const slug of addedSlugs) pushSlug(slug);

    return blocks;
  }, [activeSession, todayData?.routine?.id, todayData?.targets, targetsBySlug, catalogBySlug, addedSlugs]);

  // Keep draftRowsBySlug initialized for each block
  useEffect(() => {
    if (!activeSession) {
      setDraftRowsBySlug({});
      return;
    }
    setDraftRowsBySlug((prev) => {
      const next: Record<string, DraftRow[]> = { ...prev };
      let changed = false;

      for (const block of exerciseBlocks) {
        const persisted = activeSession.sets
          .filter((s) => s.exercise_slug === block.slug)
          .sort((a, b) => a.set_order - b.set_order || a.id - b.id);

        const prevSets = block.target?.previous_sets ?? [];
        const fmtPrev = (idx: number) => {
          const ps = prevSets[idx] ?? prevSets[prevSets.length - 1];
          if (!ps) return "—";
          if (ps.duration_s) return `${ps.duration_s}s`;
          if (ps.weight_kg != null && ps.reps != null) return `${ps.weight_kg} kg × ${ps.reps}`;
          if (ps.reps != null) return `${ps.reps} reps`;
          return "—";
        };

        const existingDrafts = next[block.slug] ?? [];
        const existingPending = existingDrafts.filter((d) => !d.setId);

        // Rebuild persisted rows (preserving user's in-progress text if editing, otherwise syncing server state)
        const syncedPersisted: DraftRow[] = persisted.map((s, idx) => {
          const old = existingDrafts.find((d) => d.setId === s.id);
          return {
            localId: `set-${s.id}`,
            setId: s.id,
            set_order: s.set_order,
            set_type: s.set_type,
            superset_group: s.superset_group ?? block.supersetGroup,
            weight_kg: old && !s.is_completed ? old.weight_kg : s.weight_kg != null ? String(s.weight_kg) : "",
            reps: old && !s.is_completed ? old.reps : s.reps != null ? String(s.reps) : "",
            duration_s: old && !s.is_completed ? old.duration_s : s.duration_s != null ? String(s.duration_s) : "",
            speed_kph: old && !s.is_completed ? old.speed_kph : s.speed_kph != null ? String(s.speed_kph) : "",
            distance_km: old && !s.is_completed ? old.distance_km : s.distance_km != null ? String(s.distance_km) : "",
            rpe: s.rpe,
            is_completed: s.is_completed,
            is_pr: s.is_pr,
            prevHint: fmtPrev(idx),
          };
        });

        // If first load for this exercise and fewer rows than target_sets, seed planned rows
        let rows = [...syncedPersisted, ...existingPending];
        if (rows.length === 0) {
          const plannedCount = block.target?.target_sets ?? 3;
          const seedRows: DraftRow[] = [];
          for (let i = 0; i < plannedCount; i++) {
            seedRows.push({
              localId: `draft-${block.slug}-${i}-${Date.now()}`,
              set_order: i + 1,
              set_type: block.supersetGroup ? "superset" : "working",
              superset_group: block.supersetGroup,
              weight_kg:
                block.target?.target_weight_kg != null
                  ? String(block.target.target_weight_kg)
                  : prevSets[i]?.weight_kg != null
                    ? String(prevSets[i].weight_kg)
                    : "",
              reps:
                block.target?.target_reps != null
                  ? String(block.target.target_reps)
                  : block.target?.target_reps_min != null
                    ? String(block.target.target_reps_min)
                    : "",
              duration_s:
                block.target?.target_duration_s != null ? String(block.target.target_duration_s) : "",
              speed_kph: "",
              distance_km: "",
              rpe: null,
              is_completed: false,
              is_pr: false,
              prevHint: fmtPrev(i),
            });
          }
          rows = seedRows;
          changed = true;
        } else if (
          syncedPersisted.length !== existingDrafts.filter((d) => d.setId != null).length ||
          syncedPersisted.some((sp, idx) => {
            const prevRow = existingDrafts[idx];
            return (
              !prevRow ||
              prevRow.setId !== sp.setId ||
              prevRow.is_completed !== sp.is_completed ||
              prevRow.is_pr !== sp.is_pr
            );
          })
        ) {
          changed = true;
        }

        next[block.slug] = rows;
      }

      return changed ? next : prev;
    });
  }, [activeSession, exerciseBlocks]);

  const updateDraftField = (slug: string, localId: string, patch: Partial<DraftRow>) => {
    setDraftRowsBySlug((prev) => ({
      ...prev,
      [slug]: (prev[slug] ?? []).map((r) => (r.localId === localId ? { ...r, ...patch } : r)),
    }));
  };

  const handleAddDraftRow = (block: ExerciseBlock) => {
    setDraftRowsBySlug((prev) => {
      const list = prev[block.slug] ?? [];
      const last = list[list.length - 1];
      const nextRow: DraftRow = {
        localId: `draft-${block.slug}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        set_order: list.length + 1,
        set_type: block.supersetGroup ? "superset" : "working",
        superset_group: block.supersetGroup,
        weight_kg: last?.weight_kg ?? (block.target?.target_weight_kg != null ? String(block.target.target_weight_kg) : ""),
        reps: last?.reps ?? (block.target?.target_reps != null ? String(block.target.target_reps) : ""),
        duration_s: last?.duration_s ?? (block.target?.target_duration_s != null ? String(block.target.target_duration_s) : ""),
        speed_kph: last?.speed_kph ?? "",
        distance_km: last?.distance_km ?? "",
        rpe: null,
        is_completed: false,
        is_pr: false,
        prevHint: last?.prevHint ?? "—",
      };
      return { ...prev, [block.slug]: [...list, nextRow] };
    });
  };

  const handleToggleComplete = (block: ExerciseBlock, row: DraftRow) => {
    if (!activeSession) return;
    const nextCompleted = !row.is_completed;
    const weightNum = row.weight_kg.trim() !== "" ? Number(row.weight_kg) : null;
    const repsNum = row.reps.trim() !== "" ? Math.round(Number(row.reps)) : null;
    const durNum = row.duration_s.trim() !== "" ? Math.round(Number(row.duration_s)) : null;
    const speedNum = row.speed_kph.trim() !== "" ? Number(row.speed_kph) : null;
    const distNum = row.distance_km.trim() !== "" ? Number(row.distance_km) : null;

    if (row.setId && row.setId > 0) {
      updateDraftField(block.slug, row.localId, { is_completed: nextCompleted });
      updateSet.mutate({
        sessionId: activeSession.id,
        setId: row.setId,
        body: {
          set_type: row.set_type,
          weight_kg: Number.isFinite(weightNum) ? weightNum : null,
          reps: Number.isFinite(repsNum) ? repsNum : null,
          duration_s: Number.isFinite(durNum) ? durNum : null,
          speed_kph: Number.isFinite(speedNum) ? speedNum : null,
          distance_km: Number.isFinite(distNum) ? distNum : null,
          rpe: row.rpe,
          is_completed: nextCompleted,
        },
      });
    } else {
      // Remove draft row on commit so persisted row replaces it seamlessly
      setDraftRowsBySlug((prev) => ({
        ...prev,
        [block.slug]: (prev[block.slug] ?? []).filter((r) => r.localId !== row.localId),
      }));
      addSet.mutate({
        sessionId: activeSession.id,
        body: {
          exercise_slug: block.slug,
          set_order: row.set_order,
          set_type: row.set_type,
          superset_group: row.superset_group,
          weight_kg: Number.isFinite(weightNum) ? weightNum : null,
          reps: Number.isFinite(repsNum) ? repsNum : null,
          duration_s: Number.isFinite(durNum) ? durNum : null,
          speed_kph: Number.isFinite(speedNum) ? speedNum : null,
          distance_km: Number.isFinite(distNum) ? distNum : null,
          rpe: row.rpe,
          is_completed: true,
        },
      });
    }

    if (nextCompleted) {
      triggerRestTimer(block.restSeconds);
    }
  };

  const handleDeleteRow = (block: ExerciseBlock, row: DraftRow) => {
    if (!activeSession) return;
    if (row.setId && row.setId > 0) {
      deleteSet.mutate({ sessionId: activeSession.id, setId: row.setId });
    } else {
      setDraftRowsBySlug((prev) => ({
        ...prev,
        [block.slug]: (prev[block.slug] ?? []).filter((r) => r.localId !== row.localId),
      }));
    }
  };

  const handleFinish = () => {
    if (!activeSession) return;
    finishSession.mutate(
      {
        sessionId: activeSession.id,
        body: {
          notes: notes.trim() || null,
          duration_s: elapsedS,
          sync_brain: true,
        },
      },
      {
        onSuccess: (completed) => {
          setRestTargetEndMs(null);
          setAddedSlugs([]);
          setFinishedSummary(completed);
        },
      },
    );
  };

  // --- NO ACTIVE SESSION STATE ---
  if (!activeSession) {
    const todayRoutine = todayData?.routine ?? null;
    return (
      <div className="space-y-4">
        <div className="rounded-2xl border border-ops-line bg-ops-panel p-8 text-center space-y-4">
          <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-xl border border-ops-line-bright bg-ops-raised text-ink-dim">
            <Play size={20} />
          </div>
          <div>
            <h2 className="text-lg font-bold text-ink">No Active Workout Session</h2>
            <p className="text-xs text-ink-dim mt-1 max-w-md mx-auto">
              {todayRoutine
                ? `Ready to start "${todayRoutine.name}" with pre-filled progression targets, live PR detection, and rest timers.`
                : "Start a freestyle session or pick a routine from Today / Routines to launch the guided runner."}
            </p>
          </div>
          <div className="flex flex-wrap items-center justify-center gap-2.5">
            {todayRoutine && (
              <button
                type="button"
                disabled={startSession.isPending}
                onClick={() =>
                  startSession.mutate({
                    routine_id: todayRoutine.id,
                    title: todayRoutine.name,
                    session_kind: todayRoutine.name.toLowerCase().includes("yoga") ? "yoga" : "strength",
                  })
                }
                className="inline-flex items-center gap-1.5 rounded-xl bg-ai px-4 py-2 text-xs font-semibold text-white hover:bg-ai/90 transition cursor-pointer disabled:opacity-50"
              >
                <Play size={13} className="fill-current" />
                Start {todayRoutine.name}
              </button>
            )}
            <button
              type="button"
              disabled={startSession.isPending}
              onClick={() =>
                startSession.mutate({
                  title: "Freestyle Workout",
                  session_kind: "strength",
                })
              }
              className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line-bright bg-ops-raised px-4 py-2 text-xs font-semibold text-ink hover:bg-ops-raised/80 transition cursor-pointer disabled:opacity-50"
            >
              <Plus size={13} />
              Start Freestyle Session
            </button>
          </div>
        </div>

        {finishedSummary && (
          <PostWorkoutSummaryModal
            session={finishedSummary}
            onClose={() => {
              setFinishedSummary(null);
              onFinished?.();
            }}
          />
        )}
      </div>
    );
  }

  const completedSetsCount = activeSession.sets.filter((s) => s.is_completed).length;

  return (
    <div className="space-y-4 pb-24">
      {/* Live Session Header Bar */}
      <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-0.5 min-w-0">
          <div className="flex items-center gap-2">
            <span className="h-2 w-2 rounded-full bg-emerald-500" />
            <span className="text-[10px] font-bold uppercase tracking-wider text-emerald-400">
              Live Session
            </span>
            <span className="text-xs text-ink-faint tabular-nums inline-flex items-center gap-1">
              <Clock size={11} />
              {fmtClock(elapsedS)}
            </span>
          </div>
          <h2 className="text-lg font-bold text-ink truncate">{activeSession.title}</h2>
          <p className="text-xs text-ink-dim tabular-nums">
            {completedSetsCount} completed set{completedSetsCount === 1 ? "" : "s"} ·{" "}
            {Math.round(activeSession.total_volume_kg).toLocaleString()} kg volume
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setPickerOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line-bright bg-ops-raised px-3 py-1.5 text-xs font-medium text-ink hover:bg-ops-raised/80 transition cursor-pointer"
          >
            <Plus size={13} />
            Add Exercise
          </button>
          <button
            type="button"
            disabled={finishSession.isPending}
            onClick={handleFinish}
            className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500 transition cursor-pointer disabled:opacity-50"
          >
            <Check size={13} />
            {finishSession.isPending ? "Finishing…" : "Finish Workout"}
          </button>
        </div>
      </div>

      {/* Pinned Timestamp-Anchored Rest Timer Bar */}
      {restTargetEndMs !== null && (
        <div className="sticky top-2 z-20 rounded-2xl border border-sky-500/35 bg-ops-panel/95 backdrop-blur-xs px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 shadow-md">
          <div className="flex items-center gap-2.5">
            <Timer size={16} className="text-sky-400" />
            <span className="text-xs font-medium text-ink-dim">Rest Timer</span>
            <span className="text-lg font-bold tabular-nums text-ink">{fmtClock(restRemainingS)}</span>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => adjustRestTimer(-15)}
              className="rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs font-medium text-ink-dim hover:text-ink cursor-pointer"
            >
              -15s
            </button>
            <button
              type="button"
              onClick={() => adjustRestTimer(15)}
              className="rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs font-medium text-ink-dim hover:text-ink cursor-pointer"
            >
              +15s
            </button>
            <button
              type="button"
              onClick={() => setMuted((m) => !m)}
              aria-label={muted ? "Unmute timer chime" : "Mute timer chime"}
              className="rounded-lg border border-ops-line bg-ops-void p-1.5 text-ink-dim hover:text-ink cursor-pointer"
            >
              {muted ? <VolumeX size={13} /> : <Volume2 size={13} />}
            </button>
            <button
              type="button"
              onClick={() => setRestTargetEndMs(null)}
              className="rounded-lg border border-ops-line-bright bg-ops-raised px-2.5 py-1 text-xs font-semibold text-ink hover:bg-ops-raised/80 cursor-pointer"
            >
              Skip
            </button>
          </div>
        </div>
      )}

      {/* Exercise Cards */}
      {exerciseBlocks.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-ops-line-bright bg-ops-panel/60 p-8 text-center space-y-2">
          <p className="text-sm font-semibold text-ink">Session is empty</p>
          <p className="text-xs text-ink-dim">Add an exercise from the catalog to start logging sets.</p>
          <button
            type="button"
            onClick={() => setPickerOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-xl bg-ai px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-ai/90 cursor-pointer"
          >
            <Plus size={13} />
            Add Exercise
          </button>
        </div>
      ) : (
        <div className="space-y-3">
          {exerciseBlocks.map((block) => {
            const rows = draftRowsBySlug[block.slug] ?? [];
            const isSuperset = Boolean(block.supersetGroup);
            const target = block.target;

            return (
              <section
                key={block.slug}
                className={cn(
                  "rounded-2xl border border-ops-line bg-ops-panel p-4 space-y-3",
                  isSuperset && "border-l-4 border-l-sky-500/70",
                )}
              >
                {/* Exercise Title & Progression Pill */}
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <h3 className="text-sm font-bold text-ink">{block.name}</h3>
                      <span className="rounded-md border border-ops-line bg-ops-void px-1.5 py-0.5 text-[10px] uppercase tracking-wider text-ink-faint">
                        {block.kind}
                      </span>
                      {block.supersetGroup && (
                        <span className="rounded-md border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 text-[10px] font-semibold text-sky-400">
                          Superset {block.supersetGroup}
                        </span>
                      )}
                    </div>

                    {/* Transparent Pass 1 Progression Pill */}
                    {target?.reason && (
                      <div
                        className={cn(
                          "inline-flex flex-wrap items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px]",
                          target.deload_recommended || target.stalled
                            ? "border-amber-500/35 bg-amber-500/10 text-amber-300"
                            : "border-ops-line bg-ops-void/90 text-ink-dim",
                        )}
                      >
                        {target.deload_recommended || target.stalled ? (
                          <AlertTriangle size={12} className="shrink-0 text-amber-400" />
                        ) : (
                          <Sparkles size={12} className="shrink-0 text-ai" />
                        )}
                        <span>{target.reason}</span>
                      </div>
                    )}
                  </div>

                  <button
                    type="button"
                    onClick={() => triggerRestTimer(block.restSeconds)}
                    className="inline-flex items-center gap-1 rounded-lg border border-ops-line bg-ops-void px-2 py-1 text-[11px] text-ink-faint hover:text-ink cursor-pointer shrink-0 tabular-nums"
                  >
                    <Timer size={11} />
                    {block.restSeconds}s rest
                  </button>
                </div>

                {/* Set Rows Table */}
                <div className="overflow-x-auto">
                  <div className="min-w-[540px] space-y-1.5">
                    <div className="grid grid-cols-12 gap-2 px-2 text-[10px] font-semibold uppercase tracking-wider text-ink-faint">
                      <span className="col-span-2">Set / Type</span>
                      <span className="col-span-2">Previous</span>
                      <span className="col-span-4">
                        {block.kind === "timed" || block.kind === "mobility"
                          ? "Hold Duration (sec)"
                          : block.kind === "cardio"
                            ? "Sec · km/h · km"
                            : "Weight (kg) · Reps"}
                      </span>
                      <span className="col-span-2">RPE</span>
                      <span className="col-span-2 text-right">Done</span>
                    </div>

                    {rows.map((row, idx) => {
                      const typeInfo = SET_TYPES.find((t) => t.value === row.set_type) ?? SET_TYPES[0];
                      return (
                        <div
                          key={row.localId}
                          className={cn(
                            "grid grid-cols-12 items-center gap-2 rounded-xl border px-2 py-1.5 transition",
                            row.is_completed
                              ? "border-emerald-500/30 bg-emerald-500/5"
                              : "border-ops-line/70 bg-ops-void/70",
                          )}
                        >
                          {/* Set order + type selector */}
                          <div className="col-span-2 flex items-center gap-1.5">
                            <select
                              aria-label="Set type"
                              value={row.set_type}
                              onChange={(e) =>
                                updateDraftField(block.slug, row.localId, {
                                  set_type: e.target.value as SetType,
                                })
                              }
                              className={cn(
                                "rounded-md border px-1.5 py-0.5 text-[11px] font-semibold cursor-pointer bg-ops-panel",
                                typeInfo.badge,
                              )}
                            >
                              {SET_TYPES.map((st) => (
                                <option key={st.value} value={st.value} className="bg-ops-panel text-ink">
                                  {st.value === "working" ? `#${idx + 1}` : st.short}
                                </option>
                              ))}
                            </select>
                            {row.is_pr && (
                              <span
                                title="New Personal Record!"
                                className="inline-flex items-center gap-0.5 rounded-full border border-amber-500/40 bg-amber-500/15 px-1.5 py-0.5 text-[9.5px] font-bold text-amber-400"
                              >
                                <Award size={10} />
                                PR
                              </span>
                            )}
                          </div>

                          {/* Previous ghost reference */}
                          <span className="col-span-2 text-xs text-ink-faint tabular-nums truncate">
                            {row.prevHint}
                          </span>

                          {/* Adaptive Inputs */}
                          <div className="col-span-4 flex items-center gap-1.5">
                            {block.kind === "timed" || block.kind === "mobility" ? (
                              <TimedSetControls
                                secondsValue={row.duration_s}
                                onChangeSeconds={(val) =>
                                  updateDraftField(block.slug, row.localId, { duration_s: val })
                                }
                              />
                            ) : block.kind === "cardio" ? (
                              <>
                                <input
                                  type="number"
                                  min={0}
                                  placeholder="sec"
                                  value={row.duration_s}
                                  onChange={(e) =>
                                    updateDraftField(block.slug, row.localId, { duration_s: e.target.value })
                                  }
                                  className="w-16 rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
                                />
                                <input
                                  type="number"
                                  step="0.1"
                                  min={0}
                                  placeholder="km/h"
                                  value={row.speed_kph}
                                  onChange={(e) =>
                                    updateDraftField(block.slug, row.localId, { speed_kph: e.target.value })
                                  }
                                  className="w-16 rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
                                />
                                <input
                                  type="number"
                                  step="0.1"
                                  min={0}
                                  placeholder="km"
                                  value={row.distance_km}
                                  onChange={(e) =>
                                    updateDraftField(block.slug, row.localId, { distance_km: e.target.value })
                                  }
                                  className="w-14 rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
                                />
                              </>
                            ) : (
                              <>
                                <input
                                  type="number"
                                  step="0.5"
                                  min={0}
                                  placeholder="kg"
                                  value={row.weight_kg}
                                  onChange={(e) =>
                                    updateDraftField(block.slug, row.localId, { weight_kg: e.target.value })
                                  }
                                  className="w-20 rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
                                />
                                <span className="text-ink-faint text-xs">×</span>
                                <input
                                  type="number"
                                  min={0}
                                  placeholder="reps"
                                  value={row.reps}
                                  onChange={(e) =>
                                    updateDraftField(block.slug, row.localId, { reps: e.target.value })
                                  }
                                  className="w-16 rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
                                />
                              </>
                            )}
                          </div>

                          {/* Compact RPE selector */}
                          <div className="col-span-2">
                            <select
                              aria-label="RPE"
                              value={row.rpe ?? ""}
                              onChange={(e) =>
                                updateDraftField(block.slug, row.localId, {
                                  rpe: e.target.value ? Number(e.target.value) : null,
                                })
                              }
                              className={cn(
                                "w-16 rounded-lg border border-ops-line bg-ops-panel px-1.5 py-1 text-[11px] tabular-nums cursor-pointer",
                                row.rpe && row.rpe >= 9
                                  ? "text-rose-400 border-rose-500/30"
                                  : row.rpe && row.rpe >= 7.5
                                    ? "text-amber-400 border-amber-500/30"
                                    : "text-ink-dim",
                              )}
                            >
                              <option value="">RPE</option>
                              {RPE_OPTIONS.map((v) => (
                                <option key={v} value={v}>
                                  {v}
                                </option>
                              ))}
                            </select>
                          </div>

                          {/* Optimistic Complete Check + Delete */}
                          <div className="col-span-2 flex items-center justify-end gap-1.5">
                            <button
                              type="button"
                              onClick={() => handleToggleComplete(block, row)}
                              aria-label={row.is_completed ? "Mark set incomplete" : "Complete set"}
                              className={cn(
                                "flex h-7 w-7 items-center justify-center rounded-lg border transition cursor-pointer",
                                row.is_completed
                                  ? "border-emerald-500 bg-emerald-500 text-white"
                                  : "border-ops-line-bright bg-ops-panel text-ink-faint hover:border-emerald-500 hover:text-emerald-400",
                              )}
                            >
                              <Check size={14} />
                            </button>
                            <button
                              type="button"
                              onClick={() => handleDeleteRow(block, row)}
                              aria-label="Remove set"
                              className="rounded-lg p-1 text-ink-faint hover:text-critical hover:bg-critical/10 cursor-pointer"
                            >
                              <Trash2 size={13} />
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>

                <button
                  type="button"
                  onClick={() => handleAddDraftRow(block)}
                  className="inline-flex items-center gap-1 rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs font-medium text-ink-dim hover:text-ink hover:border-ops-line-bright transition cursor-pointer"
                >
                  <Plus size={12} />
                  Add Set
                </button>
              </section>
            );
          })}
        </div>
      )}

      {/* Session Notes */}
      <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 space-y-2">
        <label htmlFor="runner-session-notes" className="text-xs font-semibold text-ink-dim block">
          Session Notes
        </label>
        <textarea
          id="runner-session-notes"
          rows={2}
          value={notes}
          onChange={(e) => setNotes(e.target.value)}
          placeholder="How did energy, form, or joints feel today?"
          className="w-full rounded-xl border border-ops-line bg-ops-void px-3 py-2 text-xs text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
        />
      </div>

      {/* Add Exercise Fuzzy Picker Modal */}
      {pickerOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-xs">
          <div className="w-full max-w-lg rounded-2xl border border-ops-line-bright bg-ops-panel p-4 space-y-3 shadow-xl">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-bold text-ink">Add Exercise to Session</h3>
              <button
                type="button"
                onClick={() => setPickerOpen(false)}
                className="rounded-lg p-1 text-ink-faint hover:text-ink cursor-pointer"
              >
                <X size={16} />
              </button>
            </div>
            <div className="relative">
              <Search size={14} className="absolute left-3 top-2.5 text-ink-faint" />
              <input
                type="text"
                autoFocus
                value={pickerQuery}
                onChange={(e) => setPickerQuery(e.target.value)}
                placeholder="Search 180+ exercises (typo-forgiving)…"
                className="w-full rounded-xl border border-ops-line bg-ops-void pl-8 pr-3 py-2 text-xs text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
              />
            </div>
            <div className="max-h-72 overflow-y-auto space-y-1">
              {(pickerSearch.data?.items ?? catalogExercises.slice(0, 25)).map((ex) => (
                <button
                  key={ex.slug}
                  type="button"
                  onClick={() => {
                    setAddedSlugs((prev) => (prev.includes(ex.slug) ? prev : [...prev, ex.slug]));
                    setPickerOpen(false);
                    setPickerQuery("");
                  }}
                  className="w-full flex items-center justify-between rounded-xl border border-ops-line/60 bg-ops-void/80 px-3 py-2 text-left hover:border-ai/50 transition cursor-pointer"
                >
                  <div className="min-w-0">
                    <p className="text-xs font-semibold text-ink truncate">{ex.name}</p>
                    <p className="text-[10.5px] text-ink-faint truncate">
                      {ex.equipment} · {ex.kind} · {ex.primary_muscles.join(", ")}
                    </p>
                  </div>
                  <Plus size={14} className="text-ai shrink-0 ml-2" />
                </button>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* Post-Workout Summary Modal */}
      {finishedSummary && (
        <PostWorkoutSummaryModal
          session={finishedSummary}
          onClose={() => {
            setFinishedSummary(null);
            onFinished?.();
          }}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Inline Timed-Hold / Yoga Countdown Control (Date.now()-anchored)
// ---------------------------------------------------------------------------

function TimedSetControls({
  secondsValue,
  onChangeSeconds,
}: {
  secondsValue: string;
  onChangeSeconds: (val: string) => void;
}) {
  const [targetEndMs, setTargetEndMs] = useState<number | null>(null);
  const [remS, setRemS] = useState<number>(0);

  useEffect(() => {
    if (targetEndMs === null) return;
    const tick = () => {
      const left = Math.ceil((targetEndMs - Date.now()) / 1000);
      if (left <= 0) {
        setRemS(0);
        setTargetEndMs(null);
        playSubtleChime();
      } else {
        setRemS(left);
      }
    };
    tick();
    const id = window.setInterval(tick, 200);
    return () => window.clearInterval(id);
  }, [targetEndMs]);

  const baseSec = Math.max(5, Number(secondsValue) || 45);
  const running = targetEndMs !== null;

  return (
    <div className="flex items-center gap-1.5">
      <input
        type="number"
        min={1}
        placeholder="sec"
        value={secondsValue}
        onChange={(e) => onChangeSeconds(e.target.value)}
        className="w-16 rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-xs tabular-nums text-ink focus:border-ai focus:outline-hidden"
      />
      <button
        type="button"
        onClick={() => {
          if (running) {
            setTargetEndMs(null);
          } else {
            const dur = remS > 0 ? remS : baseSec;
            setTargetEndMs(Date.now() + dur * 1000);
            setRemS(dur);
          }
        }}
        className={cn(
          "inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] font-medium tabular-nums cursor-pointer",
          running
            ? "border-amber-500/40 bg-amber-500/15 text-amber-300"
            : "border-ops-line bg-ops-panel text-ink-dim hover:text-ink",
        )}
      >
        {running ? <Pause size={11} /> : <Play size={11} />}
        <span>{running ? `${remS}s` : "Hold"}</span>
      </button>
      {remS > 0 && !running && (
        <button
          type="button"
          onClick={() => setRemS(0)}
          aria-label="Reset hold timer"
          className="rounded-lg p-1 text-ink-faint hover:text-ink cursor-pointer"
        >
          <RotateCcw size={11} />
        </button>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Post-Workout Summary Modal
// ---------------------------------------------------------------------------

function PostWorkoutSummaryModal({
  session,
  onClose,
}: {
  session: FitnessSession;
  onClose: () => void;
}) {
  const prs = session.prs ?? [];
  const completedCount = session.sets.filter((s) => s.is_completed).length;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-xs">
      <div className="w-full max-w-md rounded-2xl border border-ops-line-bright bg-ops-panel p-5 space-y-4 shadow-xl">
        <div className="flex items-start justify-between">
          <div>
            <span className="text-[10px] font-bold uppercase tracking-wider text-emerald-400">
              Workout Complete
            </span>
            <h3 className="text-lg font-bold text-ink mt-0.5">{session.title}</h3>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-ink-faint hover:text-ink cursor-pointer"
          >
            <X size={16} />
          </button>
        </div>

        <div className="grid grid-cols-3 gap-2.5">
          <div className="rounded-xl border border-ops-line bg-ops-void p-3 text-center">
            <span className="text-[10px] uppercase tracking-wider text-ink-faint block">Volume</span>
            <span className="text-base font-bold tabular-nums text-ink">
              {Math.round(session.total_volume_kg).toLocaleString()} kg
            </span>
          </div>
          <div className="rounded-xl border border-ops-line bg-ops-void p-3 text-center">
            <span className="text-[10px] uppercase tracking-wider text-ink-faint block">Sets</span>
            <span className="text-base font-bold tabular-nums text-ink">{completedCount}</span>
          </div>
          <div className="rounded-xl border border-ops-line bg-ops-void p-3 text-center">
            <span className="text-[10px] uppercase tracking-wider text-ink-faint block">Duration</span>
            <span className="text-base font-bold tabular-nums text-ink">
              {fmtClock(session.duration_s ?? 0)}
            </span>
          </div>
        </div>

        {prs.length > 0 && (
          <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 space-y-1.5">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-amber-300">
              <Award size={14} />
              <span>
                {prs.length} New Personal Record{prs.length === 1 ? "" : "s"}
              </span>
            </div>
            <ul className="space-y-1 text-xs text-ink">
              {prs.slice(0, 5).map((pr) => (
                <li key={`${pr.set_id}-${pr.exercise_slug}`} className="flex items-center justify-between gap-2">
                  <span className="truncate">{pr.exercise_name}</span>
                  <span className="font-semibold tabular-nums text-amber-300 shrink-0">
                    {pr.weight_kg && pr.reps
                      ? `${pr.weight_kg} kg × ${pr.reps}`
                      : pr.duration_s
                        ? `${pr.duration_s}s`
                        : "PR"}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}

        {session.brain_synced && (
          <p className="text-[11px] text-ink-dim flex items-center gap-1.5">
            <Sparkles size={12} className="text-ai" />
            Concise PR milestone synced to IRIS Brain v2 under Health &amp; Fitness.
          </p>
        )}

        <button
          type="button"
          onClick={onClose}
          className="w-full rounded-xl bg-ai py-2 text-xs font-semibold text-white hover:bg-ai/90 transition cursor-pointer"
        >
          Done
        </button>
      </div>
    </div>
  );
}
