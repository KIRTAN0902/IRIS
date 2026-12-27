/**
 * Native IRIS Fitness v2 API client & TanStack Query v5 hooks.
 * Strictly aligned 1:1 with backend `/api/workouts/v2/*` routes and Pydantic models.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { qk } from "@/api/queryKeys";

// ---------------------------------------------------------------------------
// Canonical Muscle Taxonomy (16 groups matching backend `CANONICAL_MUSCLES`)
// ---------------------------------------------------------------------------

export const CANONICAL_MUSCLES = [
  "chest",
  "front_delts",
  "side_delts",
  "rear_delts",
  "upper_back",
  "lats",
  "lower_back",
  "biceps",
  "triceps",
  "forearms",
  "abs",
  "obliques",
  "glutes",
  "quads",
  "hamstrings",
  "calves",
] as const;

export type CanonicalMuscle = (typeof CANONICAL_MUSCLES)[number];

export const MUSCLE_LABELS: Record<CanonicalMuscle, string> = {
  chest: "Chest",
  front_delts: "Front Delts",
  side_delts: "Side Delts",
  rear_delts: "Rear Delts",
  upper_back: "Upper Back",
  lats: "Lats",
  lower_back: "Lower Back",
  biceps: "Biceps",
  triceps: "Triceps",
  forearms: "Forearms",
  abs: "Abs",
  obliques: "Obliques",
  glutes: "Glutes",
  quads: "Quads",
  hamstrings: "Hamstrings",
  calves: "Calves",
};

export type ExerciseKind = "strength" | "timed" | "cardio" | "mobility";
export type SetType = "warmup" | "working" | "superset" | "dropset" | "rest_pause";
export type ScheduleMode = "weekday" | "rotation";
export type SessionKind = "strength" | "yoga" | "cardio" | "mixed";
export type ProgressionRuleName = "double_progression" | "linear" | "greyskull_lp" | "added_time";
export type MuscleMapMode = "balance" | "fatigue" | "strength";

// ---------------------------------------------------------------------------
// Response & Request Interfaces (matching Pass 1 backend contracts)
// ---------------------------------------------------------------------------

export interface FitnessExercise {
  id: number;
  slug: string;
  name: string;
  aliases: string[];
  kind: ExerciseKind;
  equipment: string;
  primary_muscles: CanonicalMuscle[];
  secondary_muscles: CanonicalMuscle[];
  default_rest_s: number;
  instructions_short: string | null;
  is_custom: boolean;
  match_score?: number;
}

export interface ExerciseSearchResponse {
  count: number;
  items: FitnessExercise[];
}

export interface CustomExerciseCreate {
  name: string;
  slug?: string | null;
  aliases?: string[];
  kind?: ExerciseKind;
  equipment?: string;
  primary_muscles?: CanonicalMuscle[];
  secondary_muscles?: CanonicalMuscle[];
  default_rest_s?: number;
  instructions_short?: string | null;
}

export interface ProgressionRuleConfig {
  rule: ProgressionRuleName;
  increment_kg?: number;
  increment_s?: number;
  stall_sessions?: number;
  deload_pct?: number;
  amrap_reps?: number;
  fail_sessions_for_deload?: number;
}

export interface RoutineExerciseSlot {
  id?: number;
  exercise_slug: string;
  exercise_name?: string;
  kind?: ExerciseKind;
  equipment?: string;
  position: number;
  target_sets: number;
  target_reps_min: number | null;
  target_reps_max: number | null;
  target_duration_s: number | null;
  rest_seconds: number;
  superset_group: string | null;
  progression_override: ProgressionRuleConfig | null;
}

export interface FitnessRoutine {
  id: number;
  name: string;
  description: string | null;
  schedule_mode: ScheduleMode;
  weekdays: number[];
  rotation_order: number;
  progression_rule: ProgressionRuleConfig;
  is_active: boolean;
  exercises: RoutineExerciseSlot[];
  created_at: string | null;
  updated_at: string | null;
}

export interface RoutineListResponse {
  count: number;
  items: FitnessRoutine[];
}

export interface RoutineCreatePayload {
  name: string;
  description?: string | null;
  schedule_mode: ScheduleMode;
  weekdays?: number[];
  rotation_order?: number;
  progression_rule?: ProgressionRuleConfig;
  is_active?: boolean;
  exercises: Array<{
    exercise_slug: string;
    position?: number | null;
    target_sets: number;
    target_reps_min?: number | null;
    target_reps_max?: number | null;
    target_duration_s?: number | null;
    rest_seconds: number;
    superset_group?: string | null;
    progression_override?: ProgressionRuleConfig | null;
  }>;
  sync_brain?: boolean;
}

export type RoutinePatchPayload = Partial<RoutineCreatePayload>;

export interface FitnessSet {
  id: number;
  session_id: number;
  exercise_slug: string;
  set_order: number;
  set_type: SetType;
  superset_group: string | null;
  weight_kg: number | null;
  reps: number | null;
  duration_s: number | null;
  distance_km: number | null;
  speed_kph: number | null;
  rpe: number | null;
  rir: number | null;
  is_completed: boolean;
  is_pr: boolean;
  e1rm: number;
  completed_at: string | null;
  pr_types?: string[];
}

export interface SessionPrEvent {
  set_id: number;
  exercise_slug: string;
  exercise_name: string;
  pr_types: string[];
  weight_kg: number | null;
  reps: number | null;
  duration_s: number | null;
  e1rm: number;
}

export interface FitnessSession {
  id: number;
  routine_id: number | null;
  title: string;
  session_kind: SessionKind;
  started_at: string | null;
  ended_at: string | null;
  duration_s: number | null;
  total_volume_kg: number;
  notes: string | null;
  status: "in_progress" | "completed" | "cancelled";
  sets: FitnessSet[];
  prs?: SessionPrEvent[];
  brain_synced?: boolean;
}

export interface SessionListResponse {
  total: number;
  limit: number;
  offset: number;
  items: FitnessSession[];
}

export interface PreviousSetRef {
  set_order: number;
  set_type: SetType;
  weight_kg: number | null;
  reps: number | null;
  duration_s: number | null;
  rpe: number | null;
  rir: number | null;
}

export interface ProgressionTarget {
  routine_exercise_id: number;
  exercise_slug: string;
  exercise_name: string;
  kind: ExerciseKind;
  equipment: string;
  rule: ProgressionRuleName;
  target_sets: number;
  target_reps_min: number | null;
  target_reps_max: number | null;
  target_weight_kg: number | null;
  target_reps: number | null;
  target_duration_s: number | null;
  rest_seconds: number;
  superset_group: string | null;
  stalled: boolean;
  deload_recommended: boolean;
  reason: string;
  previous_sets: PreviousSetRef[];
}

export interface TodayWorkoutPayload {
  date: string;
  weekday: number;
  selection_reason: string;
  active_session: FitnessSession | null;
  routine: FitnessRoutine | null;
  targets: ProgressionTarget[];
}

export interface MuscleBalanceMetric {
  score: number;
  effective_sets: number;
  target_sets: number;
  status: "undertrained" | "balanced" | "high_volume";
  undertrained: boolean;
}

export interface MuscleFatigueMetric {
  score: number;
  status: "fresh" | "recovering" | "fatigued";
  half_life_h: number;
  hours_since_last: number | null;
}

export interface MuscleStrengthMetric {
  score: number;
  trend: "improving" | "maintaining" | "overdue";
  days_since_last_trained: number | null;
  best_e1rm: number;
  recent_volume_kg: number;
  previous_volume_kg: number;
}

export interface MuscleEntry {
  muscle: CanonicalMuscle;
  balance: MuscleBalanceMetric;
  fatigue: MuscleFatigueMetric;
  strength: MuscleStrengthMetric;
}

export interface MuscleMapResponse {
  window_days: number;
  generated_at: string;
  muscles: MuscleEntry[];
  modes: {
    balance: Record<CanonicalMuscle, MuscleBalanceMetric>;
    fatigue: Record<CanonicalMuscle, MuscleFatigueMetric>;
    strength: Record<CanonicalMuscle, MuscleStrengthMetric>;
  };
  summary: {
    undertrained_muscles: CanonicalMuscle[];
    fatigued_muscles: CanonicalMuscle[];
  };
}

export interface BodyWeightEntry {
  id: number;
  recorded_date: string;
  weight_kg: number;
  target_weight_kg: number | null;
  body_fat_pct: number | null;
  notes: string | null;
  brain_synced?: boolean;
}

export interface BodyWeightResponse {
  latest_weight_kg: number | null;
  target_weight_kg: number | null;
  entries: BodyWeightEntry[];
}

export interface HeatmapDay {
  date: string;
  sessions: number;
  total_volume_kg: number;
  duration_s: number;
  intensity_level: 0 | 1 | 2 | 3 | 4;
}

export interface WeeklyVolumePoint {
  week_start: string;
  week_end: string;
  sessions: number;
  total_volume_kg: number;
}

export interface PrLeaderboardEntry {
  exercise_slug: string;
  exercise_name: string;
  max_weight_kg: number;
  best_e1rm: number;
  best_duration_s: number;
  achieved_on: string;
}

export interface FitnessOverviewStats {
  days: number;
  total_sessions: number;
  current_streak: number;
  longest_streak: number;
  heatmap: HeatmapDay[];
  weekly_volume: WeeklyVolumePoint[];
  pr_leaderboard: PrLeaderboardEntry[];
  body_weight: BodyWeightResponse;
}

export interface QuickLogParsedItem {
  raw_clause: string;
  parsed_name: string;
  exercise_slug: string;
  exercise_name: string;
  kind: ExerciseKind;
  matched: boolean;
  match_score: number;
  sets: Array<{
    set_order: number;
    set_type: SetType;
    weight_kg: number | null;
    reps: number | null;
    duration_s: number | null;
    distance_km: number | null;
    rpe: number | null;
    rir: number | null;
  }>;
}

export interface QuickLogResponse {
  committed: boolean;
  parsed_count: number;
  total_sets: number;
  session_kind: SessionKind;
  items: QuickLogParsedItem[];
  session: FitnessSession | null;
}

export interface CsvImportResponse {
  detected_format: string;
  rows_parsed: number;
  sessions_imported: number;
  sets_imported: number;
  exercises_created: number;
  session_ids: number[];
}

// ---------------------------------------------------------------------------
// Authenticated REST Wrappers (via `@/api/client`)
// ---------------------------------------------------------------------------

export const fitnessApi = {
  searchExercises: (params?: {
    q?: string;
    muscle?: string;
    kind?: string;
    equipment?: string;
    limit?: number;
  }) => api.get<ExerciseSearchResponse>("/workouts/v2/exercises", params),

  createExercise: (body: CustomExerciseCreate) =>
    api.post<FitnessExercise>("/workouts/v2/exercises", body),

  listRoutines: (activeOnly = false) =>
    api.get<RoutineListResponse>("/workouts/v2/routines", activeOnly ? { active_only: true } : undefined),

  createRoutine: (body: RoutineCreatePayload) =>
    api.post<FitnessRoutine>("/workouts/v2/routines", body),

  updateRoutine: (routineId: number, body: RoutinePatchPayload) =>
    api.patch<FitnessRoutine>(`/workouts/v2/routines/${routineId}`, body),

  deleteRoutine: (routineId: number) =>
    api.delete<void>(`/workouts/v2/routines/${routineId}`),

  getTodayWorkout: () => api.get<TodayWorkoutPayload>("/workouts/v2/today"),

  startSession: (body?: {
    routine_id?: number | null;
    title?: string | null;
    session_kind?: SessionKind;
    notes?: string | null;
  }) => api.post<FitnessSession>("/workouts/v2/sessions/start", body ?? {}),

  addSet: (
    sessionId: number,
    body: {
      exercise_slug: string;
      set_order?: number | null;
      set_type?: SetType;
      superset_group?: string | null;
      weight_kg?: number | null;
      reps?: number | null;
      duration_s?: number | null;
      distance_km?: number | null;
      speed_kph?: number | null;
      rpe?: number | null;
      rir?: number | null;
      is_completed?: boolean;
    },
  ) => api.post<FitnessSet>(`/workouts/v2/sessions/${sessionId}/sets`, body),

  updateSet: (
    sessionId: number,
    setId: number,
    body: {
      exercise_slug?: string;
      set_order?: number;
      set_type?: SetType;
      superset_group?: string | null;
      weight_kg?: number | null;
      reps?: number | null;
      duration_s?: number | null;
      distance_km?: number | null;
      speed_kph?: number | null;
      rpe?: number | null;
      rir?: number | null;
      is_completed?: boolean;
    },
  ) => api.patch<FitnessSet>(`/workouts/v2/sessions/${sessionId}/sets/${setId}`, body),

  deleteSet: (sessionId: number, setId: number) =>
    api.delete<void>(`/workouts/v2/sessions/${sessionId}/sets/${setId}`),

  finishSession: (
    sessionId: number,
    body?: { notes?: string | null; duration_s?: number | null; sync_brain?: boolean },
  ) => api.post<FitnessSession>(`/workouts/v2/sessions/${sessionId}/finish`, body ?? {}),

  listSessions: (params?: { limit?: number; offset?: number; status?: string }) =>
    api.get<SessionListResponse>("/workouts/v2/sessions", params),

  getMuscleMap: (windowDays = 7) =>
    api.get<MuscleMapResponse>("/workouts/v2/analytics/muscle-map", { window_days: windowDays }),

  getFitnessOverview: (days = 365) =>
    api.get<FitnessOverviewStats>("/workouts/v2/analytics/overview", { days }),

  listBodyWeight: (limit = 180) =>
    api.get<BodyWeightResponse>("/workouts/v2/body-weight", { limit }),

  logBodyWeight: (body: {
    weight_kg: number;
    recorded_date?: string | null;
    target_weight_kg?: number | null;
    body_fat_pct?: number | null;
    notes?: string | null;
  }) => api.post<BodyWeightEntry>("/workouts/v2/body-weight", body),

  quickLogWorkout: (body: {
    text: string;
    commit?: boolean;
    title?: string | null;
    session_kind?: SessionKind | null;
  }) => api.post<QuickLogResponse>("/workouts/v2/quick-log", body),

  importWorkoutCsv: (body: { csv_text: string; format?: "auto" | "hevy" | "strong" | "generic" }) =>
    api.post<CsvImportResponse>("/workouts/v2/import/csv", body),
};

// ---------------------------------------------------------------------------
// TanStack Query v5 Hooks (with Optimistic Updates for Live Set Logging)
// ---------------------------------------------------------------------------

export function useFitnessToday() {
  return useQuery({
    queryKey: qk.fitnessToday(),
    queryFn: fitnessApi.getTodayWorkout,
  });
}

export function useFitnessRoutines(activeOnly = false) {
  return useQuery({
    queryKey: qk.fitnessRoutines(activeOnly),
    queryFn: () => fitnessApi.listRoutines(activeOnly),
  });
}

export function useFitnessExercises(params: {
  q?: string;
  muscle?: string;
  kind?: string;
  equipment?: string;
  limit?: number;
} = {}) {
  return useQuery({
    queryKey: qk.fitnessExercises(params),
    queryFn: () => fitnessApi.searchExercises(params),
    staleTime: 5 * 60_000,
  });
}

export function useFitnessMuscleMap(windowDays = 7) {
  return useQuery({
    queryKey: qk.fitnessMuscleMap(windowDays),
    queryFn: () => fitnessApi.getMuscleMap(windowDays),
  });
}

export function useFitnessOverview(days = 365) {
  return useQuery({
    queryKey: qk.fitnessOverview(days),
    queryFn: () => fitnessApi.getFitnessOverview(days),
  });
}

export function useFitnessBodyWeight(limit = 180) {
  return useQuery({
    queryKey: qk.fitnessBodyWeight(limit),
    queryFn: () => fitnessApi.listBodyWeight(limit),
  });
}

export function useFitnessSessions(params: { limit?: number; offset?: number; status?: string } = {}) {
  return useQuery({
    queryKey: qk.fitnessSessions(params),
    queryFn: () => fitnessApi.listSessions(params),
  });
}

export function useCreateFitnessExercise() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fitnessApi.createExercise,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness", "exercises"] });
    },
  });
}

export function useCreateFitnessRoutine() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fitnessApi.createRoutine,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness"] });
    },
  });
}

export function useUpdateFitnessRoutine() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ routineId, body }: { routineId: number; body: RoutinePatchPayload }) =>
      fitnessApi.updateRoutine(routineId, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness"] });
    },
  });
}

export function useDeleteFitnessRoutine() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (routineId: number) => fitnessApi.deleteRoutine(routineId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness"] });
    },
  });
}

export function useStartFitnessSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fitnessApi.startSession,
    onSuccess: (session) => {
      qc.setQueryData<TodayWorkoutPayload | undefined>(qk.fitnessToday(), (old) =>
        old ? { ...old, active_session: session } : old,
      );
      void qc.invalidateQueries({ queryKey: qk.fitnessToday() });
      void qc.invalidateQueries({ queryKey: ["fitness", "sessions"] });
    },
  });
}

export function useAddFitnessSet() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      sessionId,
      body,
    }: {
      sessionId: number;
      body: Parameters<typeof fitnessApi.addSet>[1];
    }) => fitnessApi.addSet(sessionId, body),
    onMutate: async ({ sessionId, body }) => {
      await qc.cancelQueries({ queryKey: qk.fitnessToday() });
      const prev = qc.getQueryData<TodayWorkoutPayload>(qk.fitnessToday());
      if (prev?.active_session && prev.active_session.id === sessionId) {
        const tempSet: FitnessSet = {
          id: -Date.now(),
          session_id: sessionId,
          exercise_slug: body.exercise_slug,
          set_order: body.set_order ?? prev.active_session.sets.filter((s) => s.exercise_slug === body.exercise_slug).length + 1,
          set_type: body.set_type ?? "working",
          superset_group: body.superset_group ?? null,
          weight_kg: body.weight_kg ?? null,
          reps: body.reps ?? null,
          duration_s: body.duration_s ?? null,
          distance_km: body.distance_km ?? null,
          speed_kph: body.speed_kph ?? null,
          rpe: body.rpe ?? null,
          rir: body.rir ?? null,
          is_completed: body.is_completed ?? true,
          is_pr: false,
          e1rm: 0,
          completed_at: body.is_completed === false ? null : new Date().toISOString(),
        };
        qc.setQueryData<TodayWorkoutPayload>(qk.fitnessToday(), {
          ...prev,
          active_session: {
            ...prev.active_session,
            sets: [...prev.active_session.sets, tempSet],
          },
        });
      }
      return { prev };
    },
    onError: (_err, _vars, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.fitnessToday(), ctx.prev);
    },
    onSuccess: (savedSet, { sessionId }) => {
      qc.setQueryData<TodayWorkoutPayload | undefined>(qk.fitnessToday(), (cur) => {
        if (!cur?.active_session || cur.active_session.id !== sessionId) return cur;
        const withoutTemp = cur.active_session.sets.filter((s) => s.id > 0);
        const exists = withoutTemp.some((s) => s.id === savedSet.id);
        return {
          ...cur,
          active_session: {
            ...cur.active_session,
            sets: exists
              ? withoutTemp.map((s) => (s.id === savedSet.id ? savedSet : s))
              : [...withoutTemp, savedSet],
          },
        };
      });
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: qk.fitnessToday() });
    },
  });
}

export function useUpdateFitnessSet() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      sessionId,
      setId,
      body,
    }: {
      sessionId: number;
      setId: number;
      body: Parameters<typeof fitnessApi.updateSet>[2];
    }) => fitnessApi.updateSet(sessionId, setId, body),
    onMutate: async ({ sessionId, setId, body }) => {
      await qc.cancelQueries({ queryKey: qk.fitnessToday() });
      const prev = qc.getQueryData<TodayWorkoutPayload>(qk.fitnessToday());
      if (prev?.active_session && prev.active_session.id === sessionId) {
        qc.setQueryData<TodayWorkoutPayload>(qk.fitnessToday(), {
          ...prev,
          active_session: {
            ...prev.active_session,
            sets: prev.active_session.sets.map((s) => (s.id === setId ? { ...s, ...body } : s)),
          },
        });
      }
      return { prev };
    },
    onError: (_err, _vars, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.fitnessToday(), ctx.prev);
    },
    onSuccess: (updated, { sessionId }) => {
      qc.setQueryData<TodayWorkoutPayload | undefined>(qk.fitnessToday(), (cur) => {
        if (!cur?.active_session || cur.active_session.id !== sessionId) return cur;
        return {
          ...cur,
          active_session: {
            ...cur.active_session,
            sets: cur.active_session.sets.map((s) => (s.id === updated.id ? updated : s)),
          },
        };
      });
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: qk.fitnessToday() });
    },
  });
}

export function useDeleteFitnessSet() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ sessionId, setId }: { sessionId: number; setId: number }) =>
      fitnessApi.deleteSet(sessionId, setId),
    onMutate: async ({ sessionId, setId }) => {
      await qc.cancelQueries({ queryKey: qk.fitnessToday() });
      const prev = qc.getQueryData<TodayWorkoutPayload>(qk.fitnessToday());
      if (prev?.active_session && prev.active_session.id === sessionId) {
        qc.setQueryData<TodayWorkoutPayload>(qk.fitnessToday(), {
          ...prev,
          active_session: {
            ...prev.active_session,
            sets: prev.active_session.sets.filter((s) => s.id !== setId),
          },
        });
      }
      return { prev };
    },
    onError: (_err, _vars, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.fitnessToday(), ctx.prev);
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: qk.fitnessToday() });
    },
  });
}

export function useFinishFitnessSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      sessionId,
      body,
    }: {
      sessionId: number;
      body?: { notes?: string | null; duration_s?: number | null; sync_brain?: boolean };
    }) => fitnessApi.finishSession(sessionId, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness"] });
      void qc.invalidateQueries({ queryKey: ["workouts"] });
    },
  });
}

export function useLogBodyWeight() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fitnessApi.logBodyWeight,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness", "body-weight"] });
      void qc.invalidateQueries({ queryKey: ["fitness", "overview"] });
    },
  });
}

export function useQuickLogWorkout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fitnessApi.quickLogWorkout,
    onSuccess: (res) => {
      if (res.committed) {
        void qc.invalidateQueries({ queryKey: ["fitness"] });
        void qc.invalidateQueries({ queryKey: ["workouts"] });
      }
    },
  });
}

export function useImportWorkoutCsv() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fitnessApi.importWorkoutCsv,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["fitness"] });
      void qc.invalidateQueries({ queryKey: ["workouts"] });
    },
  });
}
