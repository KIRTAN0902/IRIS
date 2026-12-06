/**
 * Endpoint functions grouped by backend module. One function per API call;
 * components and hooks import from here only.
 */

import { api } from "@/api/client";
import type { QueryValue } from "@/api/client";
import type {
  AIStatusOut,
  AskIRISResponse,
  AttentionItemOut,
  AvailabilityOut,
  CalendarEventOut,
  ConversationRow,
  DailyReviewAIOut,
  DailyReviewOut,
  DecisionFeedbackIn,
  DecisionFeedbackOut,
  DecisionHistoryOut,
  DecisionRecommendationOut,
  ExperimentOut,
  FocusSessionOut,
  GoalCreate,
  GoalOut,
  GoalTreeNode,
  GoalUpdate,
  LeadOut,
  MessageRow,
  OutreachActivityOut,
  PlanDayOut,
  ProductivityAnalytics,
  ProjectOut,
  RecommendationOut,
  RecurringScheduleIn,
  RecurringScheduleOut,
  RecurringScheduleUpdate,
  SignalOut,
  StartupAnalysisOut,
  StartupAnalytics,
  StartupOut,
  StartupTrends,
  AIMemoryIn,
  AIMemoryOut,
  AIMemoryUpdate,
  BriefingOut,

  ChatMessageIn,
  ChatMessageOut,
  ConversationDetailOut,
  ConversationOut,
  MemoryActionPayload,
  VisionIngestResponse,

  TaskCreate,
  TaskOut,
  TaskUpdate,
  TimeAnalytics,
  TimeBlockCreate,
  TimeBlockOut,
  TodayStateOut,
  UserOut,
  BillIn,
  BillOut,
  BudgetStatus,
  FinanceCategories,
  FinanceSummary,
  IsoDate,
  SavingsGoalIn,
  SavingsGoalOut,
  TransactionIn,
  TransactionKind,
  TransactionOut,
  HabitIn,
  HabitOut,
  Situation,
  ExerciseIn,
  WorkoutIn,
  WorkoutOut,
  Behavior,
  KnowledgeCaptureResult,
  KnowledgeClaim,
  KnowledgeGraph,
  KnowledgeHealth,
  KnowledgeInsights,
  KnowledgeJobs,
  KnowledgeNode,
  KnowledgeNote,
  KnowledgeNoteDetail,
  KnowledgeOverview,
  KnowledgePermission,
  KnowledgeSearch,
  KnowledgeVersion,
} from "@/types/api";

// --- Users ---------------------------------------------------------------------

export const usersApi = {
  me: () => api.get<UserOut>("/users/me"),
  updateMe: (patch: Partial<Pick<UserOut, "name" | "timezone">>) =>
    api.patch<UserOut>("/users/me", patch),
};

// --- Tasks ---------------------------------------------------------------------

export interface TaskFilters {
  area?: string;
  status?: string;
  priority?: string;
  goal_id?: number;
  project_id?: number;
  deadline_before?: string;
  deadline_after?: string;
  overdue_only?: boolean;
  open_only?: boolean;
  limit?: number;
  offset?: number;
}

export const tasksApi = {
  list: (filters: TaskFilters = {}) => api.get<TaskOut[]>("/tasks", { ...filters }),
  create: (data: TaskCreate) => api.post<TaskOut>("/tasks", data),
  get: (id: number) => api.get<TaskOut>(`/tasks/${id}`),
  update: (id: number, patch: TaskUpdate) => api.patch<TaskOut>(`/tasks/${id}`, patch),
  complete: (id: number, actualDuration?: number) =>
    api.post<TaskOut>(`/tasks/${id}/complete`, actualDuration != null ? { actual_duration: actualDuration } : undefined),
  remove: (id: number) => api.delete<void>(`/tasks/${id}`),
};

// --- Projects --------------------------------------------------------------------

export const projectsApi = {
  list: (area?: string) => api.get<ProjectOut[]>("/projects", area ? { area } : undefined),
  create: (data: { name: string; description?: string | null; area?: string; deadline?: string | null }) =>
    api.post<ProjectOut>("/projects", data),
};

// --- Goals -----------------------------------------------------------------------

export const goalsApi = {
  list: (params: { area?: string; tree?: boolean } = {}) =>
    api.get<(GoalOut | GoalTreeNode)[]>("/goals", params as Record<string, string | number | boolean>),
  create: (data: GoalCreate) => api.post<GoalTreeNode>("/goals", data),
  update: (id: number, patch: GoalUpdate) => api.patch<GoalOut>(`/goals/${id}`, patch),
  remove: (id: number) => api.delete<void>(`/goals/${id}`),
};

// --- Schedule ----------------------------------------------------------------------

export const scheduleApi = {
  timeBlocks: (params: { start?: string; end?: string; task_id?: number } = {}) =>
    api.get<TimeBlockOut[]>("/time-blocks", params),
  createTimeBlock: (data: TimeBlockCreate) => api.post<TimeBlockOut>("/time-blocks", data),
  deleteTimeBlock: (id: number) => api.delete<void>(`/time-blocks/${id}`),
  calendarEvents: (params: { start?: string; end?: string } = {}) =>
    api.get<CalendarEventOut[]>("/calendar-events", params),
  availability: (params: { window_start?: string; window_end?: string; hours_ahead?: number } = {}) =>
    api.get<AvailabilityOut>("/availability", params),
};

// --- Focus -------------------------------------------------------------------------

export const focusApi = {
  start: (data: { task_id?: number | null; planned_duration?: number | null; notes?: string | null } = {}) =>
    api.post<FocusSessionOut>("/focus/start", data),
  /** Complete a session; status PARTIAL ends it early without full credit. */
  complete: (id: number, status: "COMPLETED" | "PARTIAL" | "ABANDONED" = "COMPLETED", notes?: string) =>
    api.post<FocusSessionOut>(`/focus/${id}/complete`, { status, ...(notes ? { notes } : {}) }),
  list: () => api.get<FocusSessionOut[]>("/focus"),
};

// --- Reviews -------------------------------------------------------------------------

export const reviewsApi = {
  list: () => api.get<DailyReviewOut[]>("/reviews"),
  submit: (data: { date: string; productivity_rating?: number; notes?: string; blockers?: string }) =>
    api.post<DailyReviewOut>("/reviews", data),
};

// --- Startup ---------------------------------------------------------------------------

export const startupApi = {
  list: () => api.get<StartupOut[]>("/startup"),
  leads: (params: { startup_id?: number; status?: string } = {}) => api.get<LeadOut[]>("/leads", params),
  createLead: (data: Partial<LeadOut> & { startup_id: number; name: string }) =>
    api.post<LeadOut>("/leads", data),
  updateLead: (id: number, patch: Partial<LeadOut>) => api.patch<LeadOut>(`/leads/${id}`, patch),
  logOutreach: (data: {
    lead_id: number;
    startup_id: number;
    type?: string;
    result?: string;
    message?: string | null;
    notes?: string | null;
  }) => api.post<OutreachActivityOut>("/outreach", data),
  outreach: (params: { lead_id?: number; startup_id?: number } = {}) =>
    api.get<OutreachActivityOut[]>("/outreach", params),
  experiments: (params: { startup_id?: number; status?: string } = {}) =>
    api.get<ExperimentOut[]>("/experiments", params),
  createExperiment: (data: Record<string, unknown>) => api.post<ExperimentOut>("/experiments", data),
  updateExperiment: (id: number, patch: Partial<ExperimentOut>) =>
    api.patch<ExperimentOut>(`/experiments/${id}`, patch),
};

// --- Analytics --------------------------------------------------------------------------

export interface CustomRange {
  start?: string;
  end?: string;
}

export const analyticsApi = {
  time: (period: "today" | "week" | "month" | "custom" = "today", range?: CustomRange) =>
    api.get<TimeAnalytics>("/analytics/time", { period, ...range }),
  productivity: (period: "today" | "week" | "month" | "custom" = "week", range?: CustomRange) =>
    api.get<ProductivityAnalytics>("/analytics/productivity", { period, ...range }),
  startup: () => api.get<StartupAnalytics>("/analytics/startup"),
  startupTrends: (weeks = 8) => api.get<StartupTrends>("/analytics/startup/trends", { weeks }),
  priorities: (availableMinutes?: number) =>
    api.get<RankedTasksResponse[]>(
      "/analytics/priorities",
      availableMinutes ? { available_minutes: availableMinutes } : undefined,
    ),
};

export interface RankedTasksResponse {
  task: TaskOut;
  score: number;
  breakdown: {
    deadline_score: number;
    priority_score: number;
    strategic_score: number;
    goal_alignment_score: number;
    overdue_penalty: number;
    effort_fit_score: number;
    total: number;
  };
}

// --- AI -----------------------------------------------------------------------------------

export const aiApi = {
  recommend: (availableMinutes?: number) =>
    api.post<RecommendationOut>(
      "/ai/recommend",
      undefined,
      availableMinutes ? { available_minutes: availableMinutes } : undefined,
    ),
  planDay: (planDate?: string) =>
    api.post<PlanDayOut>("/ai/plan-day", undefined, planDate ? { plan_date: planDate } : undefined),
  dailyReview: (reviewDate?: string) =>
    api.post<DailyReviewAIOut>(
      "/ai/daily-review",
      undefined,
      reviewDate ? { review_date: reviewDate } : undefined,
    ),
  startupAnalysis: () => api.post<StartupAnalysisOut>("/ai/startup-analysis"),
  ask: (question: string, conversationId?: number) =>
    api.post<AskIRISResponse>("/ai/ask", { question, conversation_id: conversationId ?? null }),
  conversations: () => api.get<ConversationRow[]>("/ai/conversations"),
  messages: (conversationId: number) =>
    api.get<MessageRow[]>(`/ai/conversations/${conversationId}/messages`),
  status: () => api.get<AIStatusOut>("/ai/status"),
};

// --- Ephemeral Vision ---------------------------------------------------------

export const visionApi = {
  /** Analyze one or more images in RAM. The backend never persists the image itself. */
  ingest: (payload: {
    image_base64?: string;
    mime_type?: string;
    images?: Array<{ image_base64: string; mime_type?: string }>;
    prompt?: string;
    conversation_id?: number | null;
    domain_hint?: string;
  }) => api.post<VisionIngestResponse>("/vision/ingest", payload),
};

// --- Intelligence (Phase 3) ---------------------------------------------------------------

export const intelligenceApi = {
  today: () => api.get<TodayStateOut>("/intelligence/today"),
  signals: (params: { domain?: string; min_importance?: number; active_only?: boolean; limit?: number } = {}) =>
    api.get<SignalOut[]>("/intelligence/signals", params),
  attention: () => api.get<AttentionItemOut[]>("/intelligence/attention"),
  decisions: (params: { decision_type?: string; feedback?: string; limit?: number } = {}) =>
    api.get<DecisionHistoryOut[]>("/intelligence/decisions", params),
  feedback: (payload: DecisionFeedbackIn) =>
    api.post<DecisionFeedbackOut>("/intelligence/feedback", payload),
  recommend: (params: { available_minutes?: number; current_energy?: string; use_ai?: boolean } = {}) =>
    api.post<DecisionRecommendationOut>("/intelligence/recommend", undefined, params),
  recurringSchedules: () =>
    api.get<RecurringScheduleOut[]>("/intelligence/recurring-schedules"),
  createRecurringSchedule: (payload: RecurringScheduleIn) =>
    api.post<RecurringScheduleOut>("/intelligence/recurring-schedules", payload),
  updateRecurringSchedule: (id: number, payload: RecurringScheduleUpdate) =>
    api.patch<RecurringScheduleOut>(`/intelligence/recurring-schedules/${id}`, payload),
  deleteRecurringSchedule: (id: number) =>
    api.delete<void>(`/intelligence/recurring-schedules/${id}`),
};

// --- Chat & Action Layer (Phase 4) --------------------------------------------

export const chatApi = {
  conversations: (limit: number = 50) =>
    api.get<ConversationOut[]>("/chat/conversations", { limit }),
  createConversation: (title?: string) =>
    api.post<ConversationOut>("/chat/conversations", undefined, { title }),
  getConversation: (conversationId: number) =>
    api.get<ConversationDetailOut>(`/chat/conversations/${conversationId}`),
  sendMessage: (conversationId: number, payload: ChatMessageIn) =>
    api.post<ChatMessageOut>(`/chat/conversations/${conversationId}/messages`, payload),
  deleteConversation: (conversationId: number) =>
    api.delete<void>(`/chat/conversations/${conversationId}`),
  /** Update IRIS's memory from a reply sent with defer_memory. */
  remember: (messageId: number) =>
    api.post<{ memories_updated: ChatMessageOut["memories_updated"] }>(`/chat/messages/${messageId}/remember`),
};

// --- Voice ---------------------------------------------------------------------

export interface VoiceStatus {
  stt: { enabled: boolean; provider: string | null; model: string | null };
  tts: {
    enabled: boolean;
    provider: string | null;
    model: string | null;
    voice?: string | null;
    kokoro_available?: boolean;
  };
  live?: {
    enabled: boolean;
    model: string | null;
    voice: string | null;
    language?: string | null;
    supported_languages?: string[];
    supported_voices?: string[];
  };
}

export interface MicrophoneDevice {
  id: string;
  index: number;
  name: string;
  channels: number;
  is_default: boolean;
}

export interface WakeWordStatus {
  wake_phrase: string;
  offline: boolean;
  enabled: boolean;
  paused: boolean;
  state: "disabled" | "standby" | "listening" | "thinking" | "speaking" | "paused" | "error";
  sensitivity: number;
  cooldown_seconds: number;
  selected_microphone: string | null;
  available_microphones: MicrophoneDevice[];
  privacy_mic_listening: boolean;
  telemetry: {
    wake_count: number;
    false_reject_count: number;
    mic_error_count: number;
    mic_reconnect_count: number;
    avg_wake_latency_ms: number;
    last_wake_at: string | null;
    backend_rss_mb: number;
    wake_worker_rss_mb: number;
    wake_worker_running: boolean;
  };
  last_error: string | null;
}

export interface HandsfreeCommandResponse {
  handsfree: boolean;
  speak: string | null;
  task_id?: string;
  session_id?: string;
  text?: string;
  status?: string;
  approval_resolved?: boolean;
  approved?: boolean;
  cancelled?: boolean;
}

export const voiceApi = {
  status: () => api.get<VoiceStatus>("/voice/status"),
  transcribe: (audio: Blob) => api.postBlob<{ text: string }>("/voice/transcribe", audio),
  speak: (text: string, voice?: string) => api.postForBlob("/voice/speak", voice ? { text, voice } : { text }),
  /** Raw 16-bit mono PCM streamed as it is generated; rate in the X-Sample-Rate header. */
  speakStream: (text: string, voice?: string) => api.postForStream("/voice/speak/stream", voice ? { text, voice } : { text }),
  handsfreeCommandAudio: (audio: Blob, sessionId: string) =>
    api.postBlob<HandsfreeCommandResponse>(`/voice/handsfree/command?session_id=${encodeURIComponent(sessionId)}`, audio),
  handsfreeCommandText: (text: string, sessionId: string) =>
    api.post<HandsfreeCommandResponse>("/voice/handsfree/command", { text, session_id: sessionId }),
  cancelHandsfree: (taskId?: string, sessionId?: string) =>
    api.post<{ cancelled: boolean; task_id?: string | null }>("/voice/handsfree/cancel", {
      task_id: taskId,
      session_id: sessionId,
    }),
  wakeWordStatus: () => api.get<WakeWordStatus>("/voice/wake-word/status"),
  configureWakeWord: (payload: {
    enabled?: boolean;
    paused?: boolean;
    sensitivity?: number;
    microphone_id?: string;
  }) => api.post<WakeWordStatus>("/voice/wake-word/configure", payload),
  setWakeWordState: (state: string, reason?: string) =>
    api.post<WakeWordStatus>("/voice/wake-word/state", { state, reason }),
  microphones: () => api.get<{ microphones: MicrophoneDevice[]; count: number }>("/voice/microphones"),
};

// --- Memories & Context Layer ------------------------------------------------

export const memoriesApi = {
  list: (params?: { category?: string; search?: string; limit?: number }) =>
    api.get<AIMemoryOut[]>("/chat/memories", params),
  create: (payload: AIMemoryIn) =>
    api.post<AIMemoryOut>("/chat/memories", payload),
  update: (id: number, payload: AIMemoryUpdate) =>
    api.patch<AIMemoryOut>(`/chat/memories/${id}`, payload),
  delete: (id: number) =>
    api.delete<void>(`/chat/memories/${id}`),
};



// --- Assistant awareness -------------------------------------------------------

export const assistantApi = {
  briefing: (narrate = false) => api.get<BriefingOut>("/assistant/briefing", { narrate }),
  situation: () => api.get<Situation>("/assistant/situation"),
  profile: () => api.get<Record<string, unknown>>("/assistant/profile"),
  behavior: () => api.get<Behavior>("/assistant/behavior"),
};

// --- Personal finance ------------------------------------------------------------

export const financeApi = {
  summary: (month?: string) => api.get<FinanceSummary>("/finance/summary", { month }),
  categories: () => api.get<FinanceCategories>("/finance/categories"),
  transactions: (filters: { month?: string; kind?: TransactionKind; category?: string; q?: string } = {}) =>
    api.get<TransactionOut[]>("/finance/transactions", filters),
  createTransaction: (body: TransactionIn) => api.post<TransactionOut>("/finance/transactions", body),
  updateTransaction: (id: number, body: TransactionIn) =>
    api.patch<TransactionOut>(`/finance/transactions/${id}`, body),
  deleteTransaction: (id: number) => api.delete<void>(`/finance/transactions/${id}`),
  setBudget: (category: string, monthly_limit: number) =>
    api.put<BudgetStatus>("/finance/budgets", { category, monthly_limit }),
  deleteBudget: (id: number) => api.delete<void>(`/finance/budgets/${id}`),
  bills: () => api.get<BillOut[]>("/finance/bills"),
  createBill: (body: BillIn) => api.post<BillOut>("/finance/bills", body),
  updateBill: (id: number, body: BillIn) => api.patch<BillOut>(`/finance/bills/${id}`, body),
  payBill: (id: number, body: { paid_on?: IsoDate; amount?: number } = {}) =>
    api.post<BillOut>(`/finance/bills/${id}/pay`, body),
  deleteBill: (id: number) => api.delete<void>(`/finance/bills/${id}`),
  savings: () => api.get<SavingsGoalOut[]>("/finance/savings"),
  createSavings: (body: SavingsGoalIn) => api.post<SavingsGoalOut>("/finance/savings", body),
  updateSavings: (id: number, body: SavingsGoalIn) =>
    api.patch<SavingsGoalOut>(`/finance/savings/${id}`, body),
  addToSavings: (id: number, amount: number) =>
    api.post<SavingsGoalOut>(`/finance/savings/${id}/add`, { amount }),
  deleteSavings: (id: number) => api.delete<void>(`/finance/savings/${id}`),
};

// --- Routines ----------------------------------------------------------------------

export const habitsApi = {
  list: () => api.get<HabitOut[]>("/habits"),
  create: (body: HabitIn) => api.post<HabitOut>("/habits", body),
  update: (id: number, body: HabitIn) => api.patch<HabitOut>(`/habits/${id}`, body),
  check: (id: number, done: boolean) => api.post<HabitOut>(`/habits/${id}/check`, { done }),
  remove: (id: number) => api.delete<void>(`/habits/${id}`),
};

// --- Workouts ----------------------------------------------------------------------

export const workoutsApi = {
  list: () => api.get<WorkoutOut[]>("/workouts"),
  create: (body: WorkoutIn) => api.post<WorkoutOut>("/workouts", body),
  update: (id: number, body: WorkoutIn) => api.patch<WorkoutOut>(`/workouts/${id}`, body),
  remove: (id: number) => api.delete<void>(`/workouts/${id}`),
  updateExercise: (id: number, exerciseId: number, body: Partial<ExerciseIn>) =>
    api.patch<WorkoutOut>(`/workouts/${id}/exercises/${exerciseId}`, body),
  check: (id: number, exerciseId: number, done: boolean) =>
    api.post<WorkoutOut>(`/workouts/${id}/exercises/${exerciseId}/check`, { done }),
};

// --- Diary & Notes Notebook --------------------------------------------------------

export interface DiaryEntry {
  id: number;
  user_id: number;
  title: string;
  content: string;
  category: string;
  tags?: string[];
  is_pinned: boolean;
  mood?: string | null;
  created_at: string;
  updated_at: string;
}

export interface DiaryEntryIn {
  title: string;
  content?: string;
  category?: string;
  tags?: string[];
  is_pinned?: boolean;
  mood?: string | null;
}

export interface DiarySummary {
  total: number;
  categories: string[];
  all_tags: string[];
}

export const diaryApi = {
  entries: (filters: { category?: string; tag?: string; search?: string; is_pinned?: boolean } = {}) =>
    api.get<DiaryEntry[]>("/diary/entries", filters),
  summary: () => api.get<DiarySummary>("/diary/summary"),
  get: (id: number) => api.get<DiaryEntry>(`/diary/entries/${id}`),
  create: (body: DiaryEntryIn) => api.post<DiaryEntry>("/diary/entries", body),
  update: (id: number, body: Partial<DiaryEntryIn>) => api.patch<DiaryEntry>(`/diary/entries/${id}`, body),
  delete: (id: number) => api.delete<void>(`/diary/entries/${id}`),
};


// --- IRIS Knowledge System -----------------------------------------------------

export interface KnowledgeNodeFilters extends Record<string, QueryValue> {
  node_type?: string;
  query?: string;
  include_archived?: boolean;
  limit?: number;
  offset?: number;
}

export interface KnowledgeClaimFilters extends Record<string, QueryValue> {
  node_id?: string;
  claim_type?: string;
  category?: string;
  include_history?: boolean;
  limit?: number;
  offset?: number;
}

export interface KnowledgeNoteFilters extends Record<string, QueryValue> {
  note_type?: string;
  query?: string;
  include_archived?: boolean;
  limit?: number;
  offset?: number;
}

export interface KnowledgeHistoryFilters extends Record<string, QueryValue> {
  entity_type?: string;
  entity_id?: string;
  limit?: number;
  offset?: number;
}

export const knowledgeApi = {
  health: () => api.get<KnowledgeHealth>("/knowledge/health"),
  overview: () => api.get<KnowledgeOverview>("/knowledge/overview"),

  nodes: (filters: KnowledgeNodeFilters = {}) =>
    api.get<KnowledgeNode[]>("/knowledge/nodes", filters),
  node: (id: string) => api.get<KnowledgeNode>(`/knowledge/nodes/${id}`),
  createNode: (body: {
    name: string;
    node_type?: string;
    description?: string | null;
    aliases?: string[];
    sensitivity?: string | null;
    access_level?: string | null;
  }) => api.post<KnowledgeNode>("/knowledge/nodes", body),
  updateNode: (
    id: string,
    body: {
      canonical_name?: string;
      description?: string;
      status?: "active" | "archived";
      sensitivity?: string;
      access_level?: string;
      aliases?: string[];
    },
  ) => api.patch<KnowledgeNode>(`/knowledge/nodes/${id}`, body),
  archiveNode: (id: string) => api.post<KnowledgeNode>(`/knowledge/nodes/${id}/archive`),
  deleteNode: (id: string) => api.delete<void>(`/knowledge/nodes/${id}`),
  graph: (id: string, params: { depth?: number; limit?: number } = {}) =>
    api.get<KnowledgeGraph>(`/knowledge/nodes/${id}/graph`, params),

  claims: (filters: KnowledgeClaimFilters = {}) =>
    api.get<KnowledgeClaim[]>("/knowledge/claims", filters),
  claim: (id: string) => api.get<KnowledgeClaim>(`/knowledge/claims/${id}`),
  createClaim: (body: {
    node_id: string;
    text: string;
    claim_type?: string;
    category?: string;
    confidence?: number;
    verification_status?: string;
    sensitivity?: string | null;
    evidence_text?: string | null;
  }) => api.post<KnowledgeClaim>("/knowledge/claims", body),
  updateClaim: (
    id: string,
    body: {
      claim_text?: string;
      verification_status?: string;
      confidence?: number;
      sensitivity?: string;
    },
  ) => api.patch<KnowledgeClaim>(`/knowledge/claims/${id}`, body),
  archiveClaim: (id: string) => api.post<KnowledgeClaim>(`/knowledge/claims/${id}/archive`),
  deleteClaim: (id: string) => api.delete<void>(`/knowledge/claims/${id}`),

  search: (body: {
    query: string;
    limit?: number;
    categories?: string[];
    node_types?: string[];
    include_history?: boolean;
    as_of?: string | null;
  }) => api.post<KnowledgeSearch>("/knowledge/search", body),
  capture: (body: {
    text: string;
    title?: string;
    source_type?: string;
    source_ref?: string;
    origin?: string;
    process_now?: boolean;
  }) => api.post<KnowledgeCaptureResult>("/knowledge/capture", body),

  notes: (filters: KnowledgeNoteFilters = {}) =>
    api.get<KnowledgeNote[]>("/knowledge/notes", filters),
  note: (id: string) => api.get<KnowledgeNoteDetail>(`/knowledge/notes/${id}`),
  noteForNode: (nodeId: string) =>
    api.get<KnowledgeNoteDetail>(`/knowledge/nodes/${nodeId}/note`),
  createNote: (body: {
    title: string;
    content?: string;
    category?: string;
    tags?: string[];
    node_id?: string | null;
  }) => api.post<KnowledgeNote>("/knowledge/notes", body),
  updateNote: (id: string, body: { content: string; expected_hash?: string | null }) =>
    api.patch<KnowledgeNote>(`/knowledge/notes/${id}`, body),
  renameNote: (id: string, body: { title?: string; category?: string }) =>
    api.post<KnowledgeNote>(`/knowledge/notes/${id}/rename`, body),
  archiveNote: (id: string) => api.post<KnowledgeNote>(`/knowledge/notes/${id}/archive`),
  restoreNote: (id: string) => api.post<KnowledgeNote>(`/knowledge/notes/${id}/restore`),
  deleteNote: (id: string) => api.delete<void>(`/knowledge/notes/${id}`),
  importNote: (body: { path: string; content?: string }) =>
    api.post<Record<string, unknown>>("/knowledge/notes/import", body),
  reconcile: (limit = 200) =>
    api.post<Record<string, unknown>>("/knowledge/vault/reconcile", undefined, { limit }),
  rebuildIndex: () =>
    api.post<Record<string, unknown>>("/knowledge/vault/rebuild-index"),

  history: (filters: KnowledgeHistoryFilters = {}) =>
    api.get<KnowledgeVersion[]>("/knowledge/history", filters),
  insights: () => api.get<KnowledgeInsights>("/knowledge/insights"),
  jobs: () => api.get<KnowledgeJobs>("/knowledge/jobs"),
  drainJobs: (limit = 5) => api.post<Record<string, unknown>>("/knowledge/jobs/drain", { limit }),
  consolidate: (limit = 100) =>
    api.post<Record<string, unknown>>("/knowledge/consolidate", undefined, { limit }),

  permissions: () => api.get<KnowledgePermission[]>("/knowledge/permissions"),
  grantPermission: (body: {
    principal_type?: string;
    principal_id?: string;
    access_level?: string;
    knowledge_type?: string;
    knowledge_id?: string | null;
    can_read?: boolean;
    can_write?: boolean;
  }) => api.post<KnowledgePermission>("/knowledge/permissions", body),

  migrateMemory: (body: { dry_run?: boolean; limit?: number }) =>
    api.post<Record<string, unknown>>("/knowledge/migrate-memory", body),
};

// --- Memory Slash Commands (/api/memory/*) -------------------------------------

export const memoryCommandsApi = {
  run: (instruction: string, conversation_id?: number) =>
    api.post<MemoryActionPayload>("/memory/command", { instruction, conversation_id }),
  confirm: (
    planId: string,
    body: { selected_node_ids?: string[]; message_id?: number } = {},
  ) => api.post<MemoryActionPayload>(`/memory/command/${encodeURIComponent(planId)}/confirm`, body),
  cancel: (planId: string, body: { message_id?: number } = {}) =>
    api.post<MemoryActionPayload>(`/memory/command/${encodeURIComponent(planId)}/cancel`, body),
  undo: (undoToken: string, body: { message_id?: number } = {}) =>
    api.post<MemoryActionPayload>(`/memory/undo/${encodeURIComponent(undoToken)}`, body),
};
