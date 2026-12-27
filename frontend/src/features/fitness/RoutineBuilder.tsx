/**
 * Routine & Progression Builder.
 *
 * Features:
 * - Routine grid with schedule badges (Weekday / Rotation A->B->C), progression rule pills,
 *   and `MuscleMapSvg variant="mini"` thumbnails
 * - 1-Click Starter Plan templates using verified catalog slugs
 * - Create/Edit modal with weekday/rotation toggle, progression rule config + per-exercise override,
 *   debounced fuzzy exercise picker (muscle/kind/equipment filters), inline custom exercise creator,
 *   and up/down exercise reordering
 */

import { useEffect, useMemo, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  Layers,
  Pencil,
  Play,
  Plus,
  Search,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import {
  CANONICAL_MUSCLES,
  MUSCLE_LABELS,
  useCreateFitnessExercise,
  useCreateFitnessRoutine,
  useDeleteFitnessRoutine,
  useFitnessExercises,
  useUpdateFitnessRoutine,
  type CanonicalMuscle,
  type ExerciseKind,
  type FitnessExercise,
  type FitnessRoutine,
  type ProgressionRuleConfig,
  type ProgressionRuleName,
  type RoutineCreatePayload,
  type ScheduleMode,
} from "@/api/fitness";
import { MuscleMapSvg } from "@/features/fitness/MuscleMapSvg";
import { cn } from "@/lib/format";

const WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] as const;
const ROTATION_LETTERS = ["A", "B", "C", "D", "E", "F", "G"] as const;

const RULE_LABELS: Record<ProgressionRuleName, string> = {
  double_progression: "Double Progression",
  linear: "Linear",
  greyskull_lp: "Greyskull LP",
  added_time: "Added Time",
};

// Verified Starter Plan Templates (all slugs exist in backend/app/data/exercise_catalog.json)
export interface StarterTemplate {
  id: string;
  label: string;
  subtitle: string;
  routines: RoutineCreatePayload[];
}

export const STARTER_TEMPLATES: StarterTemplate[] = [
  {
    id: "upper-lower",
    label: "Upper / Lower (Rotation)",
    subtitle: "2-day alternating A → B split with double progression",
    routines: [
      {
        name: "Upper A",
        description: "Balanced upper body push & pull compound session",
        schedule_mode: "rotation",
        rotation_order: 0,
        progression_rule: { rule: "double_progression", increment_kg: 2.0, stall_sessions: 3 },
        exercises: [
          { exercise_slug: "incline-dumbbell-press", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "lat-pulldown", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "seated-dumbbell-shoulder-press", target_sets: 3, target_reps_min: 8, target_reps_max: 10, rest_seconds: 90 },
          { exercise_slug: "seated-cable-row", target_sets: 3, target_reps_min: 10, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "dumbbell-lateral-raises", target_sets: 3, target_reps_min: 12, target_reps_max: 15, rest_seconds: 60 },
          { exercise_slug: "tricep-rope-pushdown", target_sets: 3, target_reps_min: 10, target_reps_max: 14, rest_seconds: 60, superset_group: "A" },
          { exercise_slug: "dumbbell-bicep-curl", target_sets: 3, target_reps_min: 10, target_reps_max: 14, rest_seconds: 60, superset_group: "A" },
        ],
      },
      {
        name: "Lower B",
        description: "Quads, posterior chain, calves, and core stability",
        schedule_mode: "rotation",
        rotation_order: 1,
        progression_rule: { rule: "double_progression", increment_kg: 2.5, stall_sessions: 3 },
        exercises: [
          { exercise_slug: "barbell-back-squat", target_sets: 3, target_reps_min: 6, target_reps_max: 8, rest_seconds: 150 },
          { exercise_slug: "romanian-deadlift", target_sets: 3, target_reps_min: 8, target_reps_max: 10, rest_seconds: 120 },
          { exercise_slug: "leg-press", target_sets: 3, target_reps_min: 10, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "lying-leg-curl", target_sets: 3, target_reps_min: 10, target_reps_max: 14, rest_seconds: 60 },
          { exercise_slug: "standing-calf-raise", target_sets: 3, target_reps_min: 12, target_reps_max: 15, rest_seconds: 60 },
          { exercise_slug: "hanging-leg-raises", target_sets: 3, target_reps_min: 10, target_reps_max: 15, rest_seconds: 60 },
        ],
      },
    ],
  },
  {
    id: "ppl",
    label: "Push / Pull / Legs (Rotation)",
    subtitle: "3-day A → B → C split that never breaks when skipping a day",
    routines: [
      {
        name: "Push A",
        description: "Chest, front/side delts, and triceps",
        schedule_mode: "rotation",
        rotation_order: 0,
        progression_rule: { rule: "double_progression", increment_kg: 2.0, stall_sessions: 3 },
        exercises: [
          { exercise_slug: "flat-barbell-bench-press", target_sets: 4, target_reps_min: 6, target_reps_max: 8, rest_seconds: 120 },
          { exercise_slug: "incline-dumbbell-press", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "seated-dumbbell-shoulder-press", target_sets: 3, target_reps_min: 8, target_reps_max: 10, rest_seconds: 90 },
          { exercise_slug: "dumbbell-lateral-raises", target_sets: 3, target_reps_min: 12, target_reps_max: 15, rest_seconds: 60 },
          { exercise_slug: "skull-crushers", target_sets: 3, target_reps_min: 10, target_reps_max: 12, rest_seconds: 75 },
        ],
      },
      {
        name: "Pull B",
        description: "Lats, upper back, rear delts, biceps, and grip",
        schedule_mode: "rotation",
        rotation_order: 1,
        progression_rule: { rule: "double_progression", increment_kg: 2.0, stall_sessions: 3 },
        exercises: [
          { exercise_slug: "pull-ups", target_sets: 3, target_reps_min: 6, target_reps_max: 10, rest_seconds: 120 },
          { exercise_slug: "one-arm-dumbbell-row", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "cable-face-pulls", target_sets: 3, target_reps_min: 15, target_reps_max: 20, rest_seconds: 60 },
          { exercise_slug: "hammer-curls", target_sets: 3, target_reps_min: 10, target_reps_max: 14, rest_seconds: 60 },
          { exercise_slug: "barbell-bicep-curl", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 60 },
        ],
      },
      {
        name: "Legs C",
        description: "Quads, hamstrings, glutes, calves, and obliques",
        schedule_mode: "rotation",
        rotation_order: 2,
        progression_rule: { rule: "double_progression", increment_kg: 2.5, stall_sessions: 3 },
        exercises: [
          { exercise_slug: "barbell-back-squat", target_sets: 4, target_reps_min: 5, target_reps_max: 8, rest_seconds: 150 },
          { exercise_slug: "dumbbell-romanian-deadlift", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "bulgarian-split-squat", target_sets: 3, target_reps_min: 8, target_reps_max: 12, rest_seconds: 90 },
          { exercise_slug: "standing-calf-raise", target_sets: 3, target_reps_min: 12, target_reps_max: 15, rest_seconds: 60 },
          { exercise_slug: "cable-woodchopper", target_sets: 3, target_reps_min: 12, target_reps_max: 15, rest_seconds: 60 },
        ],
      },
    ],
  },
  {
    id: "full-body-3x",
    label: "Full Body 3×",
    subtitle: "Mon · Wed · Fri full-body strength with Greyskull LP",
    routines: [
      {
        name: "Full Body 3x",
        description: "Three weekly full-body strength sessions",
        schedule_mode: "weekday",
        weekdays: [0, 2, 4],
        progression_rule: { rule: "greyskull_lp", increment_kg: 2.5, amrap_reps: 8 },
        exercises: [
          { exercise_slug: "barbell-back-squat", target_sets: 3, target_reps_min: 5, target_reps_max: 8, rest_seconds: 150 },
          { exercise_slug: "flat-barbell-bench-press", target_sets: 3, target_reps_min: 5, target_reps_max: 8, rest_seconds: 120 },
          { exercise_slug: "barbell-bent-over-row", target_sets: 3, target_reps_min: 6, target_reps_max: 10, rest_seconds: 120 },
          { exercise_slug: "barbell-overhead-press", target_sets: 3, target_reps_min: 5, target_reps_max: 8, rest_seconds: 120 },
          { exercise_slug: "plank", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 60, rest_seconds: 60, progression_override: { rule: "added_time", increment_s: 10 } },
        ],
      },
    ],
  },
  {
    id: "morning-yoga",
    label: "Morning Yoga & Core Mobility",
    subtitle: "Daily timed poses, spinal mobility, core holds, and pranayama",
    routines: [
      {
        name: "Morning Yoga & Core Mobility",
        description: "Breath-linked yoga mobility flow + core isometric stability",
        schedule_mode: "weekday",
        weekdays: [0, 1, 2, 3, 4, 5, 6],
        progression_rule: { rule: "added_time", increment_s: 10, stall_sessions: 3 },
        exercises: [
          { exercise_slug: "surya-namaskar", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 120, rest_seconds: 30 },
          { exercise_slug: "marjari-bitilasana", target_sets: 1, target_reps_min: null, target_reps_max: null, target_duration_s: 60, rest_seconds: 20 },
          { exercise_slug: "adho-mukha-svanasana", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 60, rest_seconds: 20 },
          { exercise_slug: "anjaneyasana", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 45, rest_seconds: 20 },
          { exercise_slug: "setu-bandhasana", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 45, rest_seconds: 20 },
          { exercise_slug: "plank", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 60, rest_seconds: 45 },
          { exercise_slug: "supta-matsyendrasana", target_sets: 2, target_reps_min: null, target_reps_max: null, target_duration_s: 45, rest_seconds: 15 },
          { exercise_slug: "bhramari-pranayama", target_sets: 1, target_reps_min: null, target_reps_max: null, target_duration_s: 120, rest_seconds: 15 },
          { exercise_slug: "shavasana", target_sets: 1, target_reps_min: null, target_reps_max: null, target_duration_s: 180, rest_seconds: 15 },
        ],
      },
    ],
  },
];

export function extractRoutineMuscles(
  slugs: string[],
  catalogBySlug: Map<string, FitnessExercise>,
): { primary: CanonicalMuscle[]; secondary: CanonicalMuscle[] } {
  const prim = new Set<CanonicalMuscle>();
  const sec = new Set<CanonicalMuscle>();
  for (const slug of slugs) {
    const ex = catalogBySlug.get(slug);
    if (!ex) continue;
    for (const m of ex.primary_muscles) prim.add(m);
    for (const m of ex.secondary_muscles) sec.add(m);
  }
  for (const m of prim) sec.delete(m);
  return { primary: Array.from(prim), secondary: Array.from(sec) };
}

interface EditableSlot {
  localId: string;
  exercise_slug: string;
  exercise_name: string;
  kind: ExerciseKind;
  target_sets: number;
  target_reps_min: number | null;
  target_reps_max: number | null;
  target_duration_s: number | null;
  rest_seconds: number;
  superset_group: string;
  override_rule: "" | ProgressionRuleName;
}

export interface RoutineBuilderProps {
  routines: FitnessRoutine[];
  catalogExercises: FitnessExercise[];
  onStartRoutine: (routine: FitnessRoutine) => void;
}

export function RoutineBuilder({ routines, catalogExercises, onStartRoutine }: RoutineBuilderProps) {
  const createRoutine = useCreateFitnessRoutine();
  const updateRoutine = useUpdateFitnessRoutine();
  const deleteRoutine = useDeleteFitnessRoutine();

  const [editorOpen, setEditorOpen] = useState(false);
  const [editingRoutine, setEditingRoutine] = useState<FitnessRoutine | null>(null);
  const [templateMenuOpen, setTemplateMenuOpen] = useState(false);
  const [loadingTemplateId, setLoadingTemplateId] = useState<string | null>(null);

  const catalogBySlug = useMemo(() => {
    const map = new Map<string, FitnessExercise>();
    for (const ex of catalogExercises) map.set(ex.slug, ex);
    return map;
  }, [catalogExercises]);

  const handleLoadTemplate = async (tpl: StarterTemplate) => {
    setLoadingTemplateId(tpl.id);
    try {
      for (const routinePayload of tpl.routines) {
        await createRoutine.mutateAsync({ ...routinePayload, sync_brain: true });
      }
      setTemplateMenuOpen(false);
    } finally {
      setLoadingTemplateId(null);
    }
  };

  const openCreate = () => {
    setEditingRoutine(null);
    setEditorOpen(true);
  };

  const openEdit = (r: FitnessRoutine) => {
    setEditingRoutine(r);
    setEditorOpen(true);
  };

  return (
    <div className="space-y-5">
      {/* Header Row */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-bold text-ink">Routines &amp; Splits</h2>
          <p className="text-xs text-ink-faint">
            Configure weekday schedules or skip-proof A → B → C rotations with deterministic progression rules.
          </p>
        </div>

        <div className="flex items-center gap-2 relative">
          <button
            type="button"
            onClick={() => setTemplateMenuOpen((o) => !o)}
            className="inline-flex items-center gap-1.5 rounded-xl border border-ops-line-bright bg-ops-raised px-3 py-1.5 text-xs font-medium text-ink hover:bg-ops-raised/80 transition cursor-pointer"
          >
            <Sparkles size={13} className="text-ai" />
            Load Template
          </button>
          <button
            type="button"
            onClick={openCreate}
            className="inline-flex items-center gap-1.5 rounded-xl bg-ai px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-ai/90 transition cursor-pointer"
          >
            <Plus size={13} />
            New Routine
          </button>

          {templateMenuOpen && (
            <div className="absolute right-0 top-10 z-30 w-80 rounded-2xl border border-ops-line-bright bg-ops-panel p-2.5 shadow-xl space-y-1.5">
              <div className="flex items-center justify-between px-2 py-1">
                <span className="text-[10.5px] font-bold uppercase tracking-wider text-ink-faint">
                  1-Click Starter Plans
                </span>
                <button
                  type="button"
                  onClick={() => setTemplateMenuOpen(false)}
                  className="text-ink-faint hover:text-ink cursor-pointer"
                >
                  <X size={13} />
                </button>
              </div>
              {STARTER_TEMPLATES.map((tpl) => (
                <button
                  key={tpl.id}
                  type="button"
                  disabled={loadingTemplateId !== null}
                  onClick={() => void handleLoadTemplate(tpl)}
                  className="w-full rounded-xl border border-ops-line/70 bg-ops-void/80 p-2.5 text-left hover:border-ai/50 transition cursor-pointer disabled:opacity-50"
                >
                  <p className="text-xs font-semibold text-ink">
                    {loadingTemplateId === tpl.id ? "Loading…" : tpl.label}
                  </p>
                  <p className="text-[11px] text-ink-faint mt-0.5">{tpl.subtitle}</p>
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Empty State with 1-Click Starter Plan Cards */}
      {routines.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-ops-line-bright bg-ops-panel/60 p-6 space-y-5">
          <div className="text-center space-y-1">
            <Layers size={24} className="mx-auto text-ink-faint" />
            <h3 className="text-sm font-semibold text-ink">No routines yet — start in 1 click</h3>
            <p className="text-xs text-ink-dim">
              Pick a proven editable template below or build a custom split from scratch.
            </p>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {STARTER_TEMPLATES.map((tpl) => (
              <button
                key={tpl.id}
                type="button"
                disabled={loadingTemplateId !== null}
                onClick={() => void handleLoadTemplate(tpl)}
                className="flex items-center justify-between gap-3 rounded-xl border border-ops-line bg-ops-void/80 p-3.5 text-left hover:border-ai/50 transition cursor-pointer disabled:opacity-50"
              >
                <div className="min-w-0">
                  <p className="text-xs font-bold text-ink">{tpl.label}</p>
                  <p className="text-[11px] text-ink-faint mt-0.5">{tpl.subtitle}</p>
                </div>
                <span className="rounded-lg border border-ops-line-bright bg-ops-raised px-2.5 py-1 text-[11px] font-semibold text-ink shrink-0">
                  {loadingTemplateId === tpl.id ? "Adding…" : "Add"}
                </span>
              </button>
            ))}
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {routines.map((routine) => {
            const muscles = extractRoutineMuscles(
              routine.exercises.map((e) => e.exercise_slug),
              catalogBySlug,
            );
            const scheduleBadge =
              routine.schedule_mode === "weekday"
                ? routine.weekdays.length > 0
                  ? routine.weekdays.map((d) => WEEKDAY_LABELS[d]).join(" · ")
                  : "Unassigned"
                : `Rotation #${routine.rotation_order + 1} / ${ROTATION_LETTERS[routine.rotation_order] ?? routine.rotation_order + 1}`;
            const ruleName = routine.progression_rule?.rule ?? "double_progression";

            return (
              <div
                key={routine.id}
                className="rounded-2xl border border-ops-line bg-ops-panel p-4 flex flex-col justify-between gap-3 hover:border-ops-line-bright transition"
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="rounded-md border border-ops-line-bright bg-ops-raised px-2 py-0.5 text-[10.5px] font-semibold text-ink">
                        {scheduleBadge}
                      </span>
                      <span className="rounded-md border border-ops-line bg-ops-void px-2 py-0.5 text-[10.5px] font-medium text-ink-dim">
                        {RULE_LABELS[ruleName] ?? ruleName}
                      </span>
                      {!routine.is_active && (
                        <span className="rounded-md border border-ops-line bg-ops-void px-2 py-0.5 text-[10px] text-ink-faint">
                          Paused
                        </span>
                      )}
                    </div>
                    <h3 className="text-base font-bold text-ink truncate">{routine.name}</h3>
                    {routine.description && (
                      <p className="text-xs text-ink-faint line-clamp-2">{routine.description}</p>
                    )}
                    <p className="text-[11px] text-ink-dim tabular-nums">
                      {routine.exercises.length} exercise{routine.exercises.length === 1 ? "" : "s"}
                      {routine.exercises.length > 0 &&
                        ` · ${routine.exercises
                          .slice(0, 3)
                          .map((e) => e.exercise_name ?? e.exercise_slug)
                          .join(", ")}${routine.exercises.length > 3 ? "…" : ""}`}
                    </p>
                  </div>

                  {/* Mini Front+Back Muscle Map Thumbnail */}
                  <MuscleMapSvg
                    variant="mini"
                    primaryMuscles={muscles.primary}
                    secondaryMuscles={muscles.secondary}
                  />
                </div>

                <div className="flex items-center justify-between border-t border-ops-line/60 pt-2.5">
                  <button
                    type="button"
                    onClick={() => onStartRoutine(routine)}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-ai px-3 py-1.5 text-xs font-semibold text-white hover:bg-ai/90 transition cursor-pointer"
                  >
                    <Play size={12} className="fill-current" />
                    Start
                  </button>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      onClick={() => openEdit(routine)}
                      className="inline-flex items-center gap-1 rounded-lg border border-ops-line bg-ops-void px-2.5 py-1 text-xs text-ink-dim hover:text-ink cursor-pointer"
                    >
                      <Pencil size={12} />
                      Edit
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        if (window.confirm(`Delete routine "${routine.name}"?`)) {
                          deleteRoutine.mutate(routine.id);
                        }
                      }}
                      aria-label={`Delete ${routine.name}`}
                      className="rounded-lg p-1.5 text-ink-faint hover:bg-critical/10 hover:text-critical cursor-pointer"
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Create / Edit Routine Modal */}
      {editorOpen && (
        <RoutineEditorModal
          initial={editingRoutine}
          catalogExercises={catalogExercises}
          isSaving={createRoutine.isPending || updateRoutine.isPending}
          onClose={() => setEditorOpen(false)}
          onSave={async (payload) => {
            if (editingRoutine) {
              await updateRoutine.mutateAsync({ routineId: editingRoutine.id, body: payload });
            } else {
              await createRoutine.mutateAsync(payload);
            }
            setEditorOpen(false);
          }}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Create / Edit Routine Modal + Exercise Picker + Inline Custom Exercise Creator
// ---------------------------------------------------------------------------

function RoutineEditorModal({
  initial,
  catalogExercises,
  isSaving,
  onClose,
  onSave,
}: {
  initial: FitnessRoutine | null;
  catalogExercises: FitnessExercise[];
  isSaving: boolean;
  onClose: () => void;
  onSave: (payload: RoutineCreatePayload) => Promise<void>;
}) {
  const createExercise = useCreateFitnessExercise();

  const [name, setName] = useState(initial?.name ?? "");
  const [description, setDescription] = useState(initial?.description ?? "");
  const [scheduleMode, setScheduleMode] = useState<ScheduleMode>(initial?.schedule_mode ?? "rotation");
  const [weekdays, setWeekdays] = useState<number[]>(initial?.weekdays ?? [0, 2, 4]);
  const [rotationOrder, setRotationOrder] = useState<number>(initial?.rotation_order ?? 0);
  const [rule, setRule] = useState<ProgressionRuleName>(initial?.progression_rule?.rule ?? "double_progression");
  const [incrementKg, setIncrementKg] = useState<string>(
    String(initial?.progression_rule?.increment_kg ?? 2.0),
  );
  const [incrementS, setIncrementS] = useState<string>(
    String(initial?.progression_rule?.increment_s ?? 10),
  );
  const [stallSessions, setStallSessions] = useState<string>(
    String(initial?.progression_rule?.stall_sessions ?? 3),
  );

  const [slots, setSlots] = useState<EditableSlot[]>(() =>
    (initial?.exercises ?? []).map((e, i) => ({
      localId: `slot-${i}-${e.exercise_slug}`,
      exercise_slug: e.exercise_slug,
      exercise_name: e.exercise_name ?? e.exercise_slug,
      kind: (e.kind ?? "strength") as ExerciseKind,
      target_sets: e.target_sets,
      target_reps_min: e.target_reps_min,
      target_reps_max: e.target_reps_max,
      target_duration_s: e.target_duration_s,
      rest_seconds: e.rest_seconds,
      superset_group: e.superset_group ?? "",
      override_rule: (e.progression_override?.rule ?? "") as "" | ProgressionRuleName,
    })),
  );

  // Exercise picker filters (debounced search)
  const [rawSearch, setRawSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [filterMuscle, setFilterMuscle] = useState<string>("");
  const [filterKind, setFilterKind] = useState<string>("");
  const [filterEquipment, setFilterEquipment] = useState<string>("");
  const [customFormOpen, setCustomFormOpen] = useState(false);

  // Inline custom exercise form
  const [customName, setCustomName] = useState("");
  const [customKind, setCustomKind] = useState<ExerciseKind>("strength");
  const [customEquipment, setCustomEquipment] = useState("dumbbell");
  const [customPrimary, setCustomPrimary] = useState<CanonicalMuscle[]>(["chest"]);

  useEffect(() => {
    const id = window.setTimeout(() => setDebouncedSearch(rawSearch), 180);
    return () => window.clearTimeout(id);
  }, [rawSearch]);

  const pickerQuery = useFitnessExercises({
    q: debouncedSearch,
    muscle: filterMuscle || undefined,
    kind: filterKind || undefined,
    equipment: filterEquipment || undefined,
    limit: 30,
  });

  const pickerResults = pickerQuery.data?.items ?? catalogExercises.slice(0, 20);

  const addExerciseSlot = (ex: FitnessExercise) => {
    const isTimed = ex.kind === "timed" || ex.kind === "mobility";
    setSlots((prev) => [
      ...prev,
      {
        localId: `slot-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        exercise_slug: ex.slug,
        exercise_name: ex.name,
        kind: ex.kind,
        target_sets: isTimed ? 2 : 3,
        target_reps_min: isTimed ? null : 8,
        target_reps_max: isTimed ? null : 12,
        target_duration_s: isTimed ? 60 : null,
        rest_seconds: ex.default_rest_s || 60,
        superset_group: "",
        override_rule: "",
      },
    ]);
  };

  const moveSlot = (idx: number, dir: -1 | 1) => {
    setSlots((prev) => {
      const target = idx + dir;
      if (target < 0 || target >= prev.length) return prev;
      const copy = [...prev];
      const [item] = copy.splice(idx, 1);
      copy.splice(target, 0, item);
      return copy;
    });
  };

  const handleCreateCustomExercise = async () => {
    if (!customName.trim()) return;
    const created = await createExercise.mutateAsync({
      name: customName.trim(),
      kind: customKind,
      equipment: customEquipment,
      primary_muscles: customPrimary,
      default_rest_s: 60,
    });
    addExerciseSlot(created);
    setCustomName("");
    setCustomFormOpen(false);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    const progRule: ProgressionRuleConfig = {
      rule,
      increment_kg: Number(incrementKg) || 2.0,
      increment_s: Number(incrementS) || 10,
      stall_sessions: Math.max(2, Number(stallSessions) || 3),
    };
    await onSave({
      name: name.trim(),
      description: description.trim() || null,
      schedule_mode: scheduleMode,
      weekdays: scheduleMode === "weekday" ? weekdays : [],
      rotation_order: scheduleMode === "rotation" ? rotationOrder : 0,
      progression_rule: progRule,
      is_active: true,
      sync_brain: true,
      exercises: slots.map((s, idx) => ({
        exercise_slug: s.exercise_slug,
        position: idx,
        target_sets: Math.max(1, s.target_sets),
        target_reps_min: s.target_reps_min,
        target_reps_max: s.target_reps_max,
        target_duration_s: s.target_duration_s,
        rest_seconds: Math.max(10, s.rest_seconds),
        superset_group: s.superset_group.trim() || null,
        progression_override: s.override_rule ? { rule: s.override_rule } : null,
      })),
    });
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-3 md:p-6 backdrop-blur-xs">
      <form
        onSubmit={(e) => void handleSubmit(e)}
        className="w-full max-w-5xl max-h-[90vh] flex flex-col rounded-2xl border border-ops-line-bright bg-ops-panel shadow-2xl overflow-hidden"
      >
        {/* Modal Header */}
        <div className="flex items-center justify-between border-b border-ops-line px-5 py-3.5 shrink-0">
          <h3 className="text-base font-bold text-ink">
            {initial ? `Edit Routine · ${initial.name}` : "Create Fitness Routine"}
          </h3>
          <button type="button" onClick={onClose} className="rounded-lg p-1 text-ink-faint hover:text-ink cursor-pointer">
            <X size={16} />
          </button>
        </div>

        {/* Scrollable Two-Column Body */}
        <div className="flex-1 overflow-y-auto p-5 grid grid-cols-1 lg:grid-cols-12 gap-5">
          {/* Left: Routine Settings + Ordered Exercises */}
          <div className="lg:col-span-7 space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="space-y-1">
                <label className="text-[11px] font-semibold text-ink-dim block">Routine Name</label>
                <input
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Push A, Upper Body, Morning Yoga"
                  className="w-full rounded-xl border border-ops-line bg-ops-void px-3 py-2 text-xs text-ink focus:border-ai focus:outline-hidden"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[11px] font-semibold text-ink-dim block">Description</label>
                <input
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional focus or notes"
                  className="w-full rounded-xl border border-ops-line bg-ops-void px-3 py-2 text-xs text-ink focus:border-ai focus:outline-hidden"
                />
              </div>
            </div>

            {/* Schedule Mode Toggle */}
            <div className="rounded-xl border border-ops-line bg-ops-void/70 p-3 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[11px] font-semibold text-ink-dim">Schedule Mode</span>
                <div className="inline-flex rounded-lg border border-ops-line bg-ops-panel p-0.5">
                  {(["rotation", "weekday"] as const).map((m) => (
                    <button
                      key={m}
                      type="button"
                      onClick={() => setScheduleMode(m)}
                      className={cn(
                        "rounded-md px-2.5 py-1 text-[11px] font-medium capitalize cursor-pointer",
                        scheduleMode === m ? "bg-ops-raised text-ink" : "text-ink-faint hover:text-ink",
                      )}
                    >
                      {m === "rotation" ? "Rotation (A → B → C)" : "Weekday"}
                    </button>
                  ))}
                </div>
              </div>

              {scheduleMode === "weekday" ? (
                <div className="flex flex-wrap gap-1.5">
                  {WEEKDAY_LABELS.map((day, idx) => {
                    const active = weekdays.includes(idx);
                    return (
                      <button
                        key={day}
                        type="button"
                        onClick={() =>
                          setWeekdays((prev) =>
                            prev.includes(idx) ? prev.filter((d) => d !== idx) : [...prev, idx].sort(),
                          )
                        }
                        className={cn(
                          "rounded-lg border px-2.5 py-1 text-xs font-medium cursor-pointer transition",
                          active
                            ? "border-ai bg-ai/15 text-ink"
                            : "border-ops-line bg-ops-panel text-ink-faint hover:text-ink",
                        )}
                      >
                        {day}
                      </button>
                    );
                  })}
                </div>
              ) : (
                <div className="flex items-center gap-2 text-xs text-ink-dim">
                  <span>Rotation Slot:</span>
                  <select
                    value={rotationOrder}
                    onChange={(e) => setRotationOrder(Number(e.target.value))}
                    className="rounded-lg border border-ops-line bg-ops-panel px-2.5 py-1 text-xs text-ink"
                  >
                    {ROTATION_LETTERS.map((letter, idx) => (
                      <option key={letter} value={idx}>
                        #{idx + 1} ({letter})
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>

            {/* Progression Rule Config */}
            <div className="rounded-xl border border-ops-line bg-ops-void/70 p-3 grid grid-cols-2 sm:grid-cols-4 gap-2.5">
              <div className="col-span-2 space-y-1">
                <label className="text-[10.5px] font-semibold text-ink-dim block">Default Progression Rule</label>
                <select
                  value={rule}
                  onChange={(e) => setRule(e.target.value as ProgressionRuleName)}
                  className="w-full rounded-lg border border-ops-line bg-ops-panel px-2.5 py-1.5 text-xs text-ink"
                >
                  <option value="double_progression">Double Progression (Reps → Weight)</option>
                  <option value="linear">Linear (+kg when target hit)</option>
                  <option value="greyskull_lp">Greyskull LP (AMRAP + 2-fail deload)</option>
                  <option value="added_time">Added Time (Timed holds / Yoga)</option>
                </select>
              </div>
              <div className="space-y-1">
                <label className="text-[10.5px] font-semibold text-ink-dim block">
                  {rule === "added_time" ? "Increment (s)" : "Increment (kg)"}
                </label>
                {rule === "added_time" ? (
                  <input
                    type="number"
                    min={5}
                    value={incrementS}
                    onChange={(e) => setIncrementS(e.target.value)}
                    className="w-full rounded-lg border border-ops-line bg-ops-panel px-2.5 py-1.5 text-xs tabular-nums text-ink"
                  />
                ) : (
                  <input
                    type="number"
                    step="0.5"
                    min={0.5}
                    value={incrementKg}
                    onChange={(e) => setIncrementKg(e.target.value)}
                    className="w-full rounded-lg border border-ops-line bg-ops-panel px-2.5 py-1.5 text-xs tabular-nums text-ink"
                  />
                )}
              </div>
              <div className="space-y-1">
                <label className="text-[10.5px] font-semibold text-ink-dim block">Stall Deload</label>
                <input
                  type="number"
                  min={2}
                  max={10}
                  value={stallSessions}
                  onChange={(e) => setStallSessions(e.target.value)}
                  className="w-full rounded-lg border border-ops-line bg-ops-panel px-2.5 py-1.5 text-xs tabular-nums text-ink"
                />
              </div>
            </div>

            {/* Selected Exercises List */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold text-ink">
                  Exercises ({slots.length})
                </span>
                <span className="text-[11px] text-ink-faint">Add from catalog picker →</span>
              </div>
              {slots.length === 0 ? (
                <div className="rounded-xl border border-dashed border-ops-line p-6 text-center text-xs text-ink-faint">
                  No exercises added yet. Select exercises from the catalog on the right.
                </div>
              ) : (
                <div className="space-y-2">
                  {slots.map((slot, idx) => {
                    const isTimed = slot.kind === "timed" || slot.kind === "mobility";
                    return (
                      <div
                        key={slot.localId}
                        className="rounded-xl border border-ops-line bg-ops-void/80 p-2.5 space-y-2"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-xs font-semibold text-ink truncate">
                            {idx + 1}. {slot.exercise_name}
                          </span>
                          <div className="flex items-center gap-1 shrink-0">
                            <button
                              type="button"
                              onClick={() => moveSlot(idx, -1)}
                              disabled={idx === 0}
                              className="rounded p-1 text-ink-faint hover:text-ink disabled:opacity-30 cursor-pointer"
                            >
                              <ArrowUp size={12} />
                            </button>
                            <button
                              type="button"
                              onClick={() => moveSlot(idx, 1)}
                              disabled={idx === slots.length - 1}
                              className="rounded p-1 text-ink-faint hover:text-ink disabled:opacity-30 cursor-pointer"
                            >
                              <ArrowDown size={12} />
                            </button>
                            <button
                              type="button"
                              onClick={() => setSlots((prev) => prev.filter((s) => s.localId !== slot.localId))}
                              className="rounded p-1 text-ink-faint hover:text-critical cursor-pointer"
                            >
                              <Trash2 size={12} />
                            </button>
                          </div>
                        </div>

                        <div className="grid grid-cols-2 sm:grid-cols-5 gap-1.5 text-[11px]">
                          <label className="space-y-0.5">
                            <span className="text-ink-faint block">Sets</span>
                            <input
                              type="number"
                              min={1}
                              max={20}
                              value={slot.target_sets}
                              onChange={(e) =>
                                setSlots((prev) =>
                                  prev.map((s) =>
                                    s.localId === slot.localId ? { ...s, target_sets: Number(e.target.value) || 1 } : s,
                                  ),
                                )
                              }
                              className="w-full rounded-lg border border-ops-line bg-ops-panel px-2 py-1 tabular-nums text-ink"
                            />
                          </label>
                          {isTimed ? (
                            <label className="col-span-2 space-y-0.5">
                              <span className="text-ink-faint block">Target Hold (sec)</span>
                              <input
                                type="number"
                                min={5}
                                value={slot.target_duration_s ?? 60}
                                onChange={(e) =>
                                  setSlots((prev) =>
                                    prev.map((s) =>
                                      s.localId === slot.localId
                                        ? { ...s, target_duration_s: Number(e.target.value) || 30 }
                                        : s,
                                    ),
                                  )
                                }
                                className="w-full rounded-lg border border-ops-line bg-ops-panel px-2 py-1 tabular-nums text-ink"
                              />
                            </label>
                          ) : (
                            <>
                              <label className="space-y-0.5">
                                <span className="text-ink-faint block">Min Reps</span>
                                <input
                                  type="number"
                                  min={1}
                                  value={slot.target_reps_min ?? 8}
                                  onChange={(e) =>
                                    setSlots((prev) =>
                                      prev.map((s) =>
                                        s.localId === slot.localId
                                          ? { ...s, target_reps_min: Number(e.target.value) || 1 }
                                          : s,
                                      ),
                                    )
                                  }
                                  className="w-full rounded-lg border border-ops-line bg-ops-panel px-2 py-1 tabular-nums text-ink"
                                />
                              </label>
                              <label className="space-y-0.5">
                                <span className="text-ink-faint block">Max Reps</span>
                                <input
                                  type="number"
                                  min={1}
                                  value={slot.target_reps_max ?? 12}
                                  onChange={(e) =>
                                    setSlots((prev) =>
                                      prev.map((s) =>
                                        s.localId === slot.localId
                                          ? { ...s, target_reps_max: Number(e.target.value) || 1 }
                                          : s,
                                      ),
                                    )
                                  }
                                  className="w-full rounded-lg border border-ops-line bg-ops-panel px-2 py-1 tabular-nums text-ink"
                                />
                              </label>
                            </>
                          )}
                          <label className="space-y-0.5">
                            <span className="text-ink-faint block">Rest (s)</span>
                            <input
                              type="number"
                              min={10}
                              value={slot.rest_seconds}
                              onChange={(e) =>
                                setSlots((prev) =>
                                  prev.map((s) =>
                                    s.localId === slot.localId
                                      ? { ...s, rest_seconds: Number(e.target.value) || 60 }
                                      : s,
                                  ),
                                )
                              }
                              className="w-full rounded-lg border border-ops-line bg-ops-panel px-2 py-1 tabular-nums text-ink"
                            />
                          </label>
                          <label className="space-y-0.5">
                            <span className="text-ink-faint block">Superset</span>
                            <input
                              maxLength={6}
                              placeholder="e.g. A"
                              value={slot.superset_group}
                              onChange={(e) =>
                                setSlots((prev) =>
                                  prev.map((s) =>
                                    s.localId === slot.localId ? { ...s, superset_group: e.target.value } : s,
                                  ),
                                )
                              }
                              className="w-full rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-ink"
                            />
                          </label>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>

          {/* Right: Typo-Forgiving Exercise Picker + Inline Custom Exercise Creator */}
          <div className="lg:col-span-5 rounded-xl border border-ops-line bg-ops-void/70 p-3.5 flex flex-col gap-2.5 max-h-[62vh]">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-bold text-ink">Exercise Catalog</span>
              <button
                type="button"
                onClick={() => setCustomFormOpen((v) => !v)}
                className="text-[11px] font-semibold text-ai hover:underline cursor-pointer"
              >
                {customFormOpen ? "Back to Search" : "+ Create Custom Exercise"}
              </button>
            </div>

            {customFormOpen ? (
              <div className="space-y-2.5 rounded-xl border border-ops-line bg-ops-panel p-3">
                <input
                  value={customName}
                  onChange={(e) => setCustomName(e.target.value)}
                  placeholder="Exercise name (e.g. Cable Reverse Fly)"
                  className="w-full rounded-lg border border-ops-line bg-ops-void px-2.5 py-1.5 text-xs text-ink"
                />
                <div className="grid grid-cols-2 gap-2">
                  <select
                    value={customKind}
                    onChange={(e) => setCustomKind(e.target.value as ExerciseKind)}
                    className="rounded-lg border border-ops-line bg-ops-void px-2 py-1.5 text-xs text-ink"
                  >
                    <option value="strength">Strength</option>
                    <option value="timed">Timed Hold</option>
                    <option value="mobility">Yoga / Mobility</option>
                    <option value="cardio">Cardio</option>
                  </select>
                  <select
                    value={customEquipment}
                    onChange={(e) => setCustomEquipment(e.target.value)}
                    className="rounded-lg border border-ops-line bg-ops-void px-2 py-1.5 text-xs text-ink"
                  >
                    <option value="dumbbell">Dumbbell</option>
                    <option value="barbell">Barbell</option>
                    <option value="cable">Cable</option>
                    <option value="machine">Machine</option>
                    <option value="bodyweight">Bodyweight</option>
                    <option value="kettlebell">Kettlebell</option>
                    <option value="band">Band</option>
                    <option value="other">Other</option>
                  </select>
                </div>
                <div className="space-y-1">
                  <span className="text-[10.5px] text-ink-faint block">Primary Muscles</span>
                  <div className="flex flex-wrap gap-1 max-h-28 overflow-y-auto">
                    {CANONICAL_MUSCLES.map((m) => {
                      const picked = customPrimary.includes(m);
                      return (
                        <button
                          key={m}
                          type="button"
                          onClick={() =>
                            setCustomPrimary((prev) =>
                              prev.includes(m) ? prev.filter((x) => x !== m) : [...prev, m],
                            )
                          }
                          className={cn(
                            "rounded-md border px-2 py-0.5 text-[10.5px] cursor-pointer",
                            picked
                              ? "border-ai bg-ai/15 text-ink"
                              : "border-ops-line bg-ops-void text-ink-faint",
                          )}
                        >
                          {MUSCLE_LABELS[m]}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <button
                  type="button"
                  disabled={!customName.trim() || createExercise.isPending}
                  onClick={() => void handleCreateCustomExercise()}
                  className="w-full rounded-lg bg-ai py-1.5 text-xs font-semibold text-white hover:bg-ai/90 disabled:opacity-50 cursor-pointer"
                >
                  {createExercise.isPending ? "Saving…" : "Save & Add to Routine"}
                </button>
              </div>
            ) : (
              <>
                <div className="relative">
                  <Search size={13} className="absolute left-2.5 top-2.5 text-ink-faint" />
                  <input
                    value={rawSearch}
                    onChange={(e) => setRawSearch(e.target.value)}
                    placeholder="Search (e.g. inclne db pres, plank, surya)…"
                    className="w-full rounded-xl border border-ops-line bg-ops-panel pl-8 pr-3 py-1.5 text-xs text-ink placeholder:text-ink-faint focus:border-ai focus:outline-hidden"
                  />
                </div>

                {/* Filter Pills */}
                <div className="grid grid-cols-3 gap-1.5">
                  <select
                    value={filterMuscle}
                    onChange={(e) => setFilterMuscle(e.target.value)}
                    className="rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-[11px] text-ink-dim"
                  >
                    <option value="">All Muscles</option>
                    {CANONICAL_MUSCLES.map((m) => (
                      <option key={m} value={m}>
                        {MUSCLE_LABELS[m]}
                      </option>
                    ))}
                  </select>
                  <select
                    value={filterKind}
                    onChange={(e) => setFilterKind(e.target.value)}
                    className="rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-[11px] text-ink-dim"
                  >
                    <option value="">All Kinds</option>
                    <option value="strength">Strength</option>
                    <option value="timed">Timed</option>
                    <option value="mobility">Yoga / Mobility</option>
                    <option value="cardio">Cardio</option>
                  </select>
                  <select
                    value={filterEquipment}
                    onChange={(e) => setFilterEquipment(e.target.value)}
                    className="rounded-lg border border-ops-line bg-ops-panel px-2 py-1 text-[11px] text-ink-dim"
                  >
                    <option value="">All Equip.</option>
                    <option value="barbell">Barbell</option>
                    <option value="dumbbell">Dumbbell</option>
                    <option value="cable">Cable</option>
                    <option value="machine">Machine</option>
                    <option value="bodyweight">Bodyweight</option>
                  </select>
                </div>

                <div className="flex-1 overflow-y-auto space-y-1 pr-0.5">
                  {pickerResults.map((ex) => (
                    <button
                      key={ex.slug}
                      type="button"
                      onClick={() => addExerciseSlot(ex)}
                      className="w-full flex items-center justify-between gap-2 rounded-lg border border-ops-line/60 bg-ops-panel px-2.5 py-1.5 text-left hover:border-ai/50 transition cursor-pointer"
                    >
                      <div className="min-w-0">
                        <p className="text-xs font-medium text-ink truncate">{ex.name}</p>
                        <p className="text-[10px] text-ink-faint truncate">
                          {ex.equipment} · {ex.primary_muscles.map((m) => MUSCLE_LABELS[m]).join(", ")}
                        </p>
                      </div>
                      <Plus size={13} className="text-ai shrink-0" />
                    </button>
                  ))}
                </div>
              </>
            )}
          </div>
        </div>

        {/* Modal Footer */}
        <div className="flex items-center justify-end gap-2 border-t border-ops-line px-5 py-3 shrink-0 bg-ops-panel">
          <button
            type="button"
            onClick={onClose}
            className="rounded-xl border border-ops-line px-3.5 py-1.5 text-xs font-medium text-ink-dim hover:text-ink cursor-pointer"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!name.trim() || isSaving}
            className="rounded-xl bg-ai px-4 py-1.5 text-xs font-semibold text-white hover:bg-ai/90 disabled:opacity-50 cursor-pointer"
          >
            {isSaving ? "Saving…" : initial ? "Save Routine" : "Create Routine"}
          </button>
        </div>
      </form>
    </div>
  );
}
