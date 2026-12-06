/**
 * Types mirroring the IRIS FastAPI Pydantic schemas (backend/app/schemas).
 * Kept in sync manually; the backend is the source of truth.
 */

// --- Enums (string unions) -----------------------------------------------------

export type LifeArea = "COLLEGE" | "INTERNSHIP" | "STARTUP" | "PERSONAL";
export type TaskPriority = "CRITICAL" | "HIGH" | "MEDIUM" | "LOW";
export type TaskStatus = "TODO" | "IN_PROGRESS" | "COMPLETED" | "CANCELLED" | "BLOCKED";
export type EnergyLevel = "DEEP_WORK" | "NORMAL" | "LOW_ENERGY";
export type ProjectStatus = "PLANNED" | "ACTIVE" | "ON_HOLD" | "COMPLETED" | "CANCELLED";
export type GoalStatus = "ACTIVE" | "ACHIEVED" | "BEHIND" | "PAUSED" | "ABANDONED";
export type TimeBlockType = "FOCUS" | "BREAK" | "MEETING" | "PERSONAL" | "OTHER";
export type TimeBlockStatus = "SCHEDULED" | "IN_PROGRESS" | "DONE" | "CANCELLED";
export type EventSource = "INTERNAL" | "GOOGLE_CALENDAR" | "OTHER";
export type FocusStatus = "RUNNING" | "COMPLETED" | "PARTIAL" | "ABANDONED";
export type LeadStatus =
  | "LEAD"
  | "CONTACTED"
  | "REPLIED"
  | "INTERESTED"
  | "MEETING"
  | "CUSTOMER"
  | "NOT_INTERESTED"
  | "LOST";
export type OutreachType = "EMAIL" | "LINKEDIN" | "CALL" | "WHATSAPP" | "OTHER";
export type OutreachResult =
  | "SENT"
  | "NO_REPLY"
  | "REPLIED"
  | "MEETING_BOOKED"
  | "NOT_INTERESTED"
  | "CONVERTED";
export type ExperimentStatus = "PLANNED" | "RUNNING" | "COMPLETED" | "CANCELLED";
export type StartupStatus = "IDEA" | "BUILDING" | "LAUNCHED" | "GROWING" | "PAUSED" | "ARCHIVED";

export const LIFE_AREAS: LifeArea[] = ["COLLEGE", "INTERNSHIP", "STARTUP", "PERSONAL"];
export const TASK_PRIORITIES: TaskPriority[] = ["CRITICAL", "HIGH", "MEDIUM", "LOW"];
export const TASK_STATUSES: TaskStatus[] = [
  "TODO",
  "IN_PROGRESS",
  "COMPLETED",
  "CANCELLED",
  "BLOCKED",
];
export const LEAD_STATUSES: LeadStatus[] = [
  "LEAD",
  "CONTACTED",
  "REPLIED",
  "INTERESTED",
  "MEETING",
  "CUSTOMER",
  "NOT_INTERESTED",
  "LOST",
];
export const OUTREACH_RESULTS: OutreachResult[] = [
  "SENT",
  "NO_REPLY",
  "REPLIED",
  "MEETING_BOOKED",
  "NOT_INTERESTED",
  "CONVERTED",
];

// --- Shared --------------------------------------------------------------------

/** ISO datetime strings as returned by the API. */
export type Iso = string;

export interface ErrorEnvelope {
  error: {
    code: string;
    message: string;
    category?: string;
    retryable?: boolean;
    recovery_action?: string | null;
    correlation_id?: string;
  };
}

// --- Users ---------------------------------------------------------------------

export interface UserOut {
  id: number;
  name: string;
  email: string;
  timezone: string;
  created_at: Iso;
  updated_at: Iso;
}

// --- Tasks ---------------------------------------------------------------------

export interface TaskOut {
  id: number;
  user_id: number;
  title: string;
  description: string | null;
  area: LifeArea;
  priority: TaskPriority;
  status: TaskStatus;
  deadline: Iso | null;
  estimated_duration: number | null;
  actual_duration: number | null;
  energy_level: EnergyLevel | null;
  goal_id: number | null;
  project_id: number | null;
  created_at: Iso;
  updated_at: Iso;
  completed_at: Iso | null;
  is_overdue: boolean;
}

export interface TaskCreate {
  title: string;
  description?: string | null;
  area?: LifeArea;
  priority?: TaskPriority;
  status?: TaskStatus;
  deadline?: Iso | null;
  estimated_duration?: number | null;
  actual_duration?: number | null;
  energy_level?: EnergyLevel | null;
  goal_id?: number | null;
  project_id?: number | null;
}

export type TaskUpdate = Partial<Omit<TaskCreate, "title">> & { title?: string };

export interface TaskPriorityBreakdown {
  deadline_score: number;
  priority_score: number;
  strategic_score: number;
  goal_alignment_score: number;
  overdue_penalty: number;
  effort_fit_score: number;
  total: number;
}

export interface RankedTask {
  task: TaskOut;
  score: number;
  breakdown: TaskPriorityBreakdown;
}

// --- Projects ------------------------------------------------------------------

export interface ProjectOut {
  id: number;
  user_id: number;
  name: string;
  description: string | null;
  area: LifeArea;
  status: ProjectStatus;
  deadline: Iso | null;
  task_count?: number;
  created_at: Iso;
  updated_at: Iso;
}

// --- Goals ---------------------------------------------------------------------

export interface GoalOut {
  id: number;
  user_id: number;
  name: string;
  description: string | null;
  parent_goal_id: number | null;
  area: LifeArea;
  deadline: Iso | null;
  target_value: number | null;
  current_value: number;
  unit: string | null;
  status: GoalStatus;
  progress_fraction: number | null;
  created_at: Iso;
  updated_at: Iso;
}

export interface GoalTreeNode extends GoalOut {
  children: GoalTreeNode[];
}

export interface GoalCreate {
  name: string;
  description?: string | null;
  parent_goal_id?: number | null;
  area?: LifeArea;
  deadline?: Iso | null;
  target_value?: number | null;
  current_value?: number;
  unit?: string | null;
  status?: GoalStatus;
}

export type GoalUpdate = Partial<GoalCreate>;

// --- Schedule ------------------------------------------------------------------

export interface TimeBlockOut {
  id: number;
  user_id: number;
  task_id: number | null;
  start_time: Iso;
  end_time: Iso;
  type: TimeBlockType;
  status: TimeBlockStatus;
  notes: string | null;
  duration_minutes: number;
  created_at: Iso;
}

export interface TimeBlockCreate {
  task_id?: number | null;
  start_time: Iso;
  end_time: Iso;
  type?: TimeBlockType;
  notes?: string | null;
  allow_overlap?: boolean;
}

export interface CalendarEventOut {
  id: number;
  user_id: number;
  title: string;
  description: string | null;
  start_time: Iso;
  end_time: Iso;
  location: string | null;
  source: EventSource;
  external_id: string | null;
  duration_minutes: number;
  created_at: Iso;
}

export interface AvailabilityInterval {
  start: Iso;
  end: Iso;
  minutes: number;
}

export interface AvailabilityOut {
  window_start: Iso;
  window_end: Iso;
  total_free_minutes: number;
  free_intervals: AvailabilityInterval[];
  busy_intervals: AvailabilityInterval[];
}

// --- Focus ---------------------------------------------------------------------

export interface FocusSessionOut {
  id: number;
  user_id: number;
  task_id: number | null;
  started_at: Iso;
  ended_at: Iso | null;
  planned_duration: number | null;
  actual_duration: number | null;
  status: FocusStatus;
  notes: string | null;
}

// --- Reviews -------------------------------------------------------------------

export interface DailyReviewOut {
  id: number;
  user_id: number;
  date: string; // YYYY-MM-DD
  completed_tasks: number | null;
  incomplete_tasks: number | null;
  blockers: string | null;
  productivity_rating: number | null;
  notes: string | null;
  ai_summary: string | null;
  created_at: Iso;
  updated_at: Iso;
}

// --- Startup -------------------------------------------------------------------

export interface StartupOut {
  id: number;
  user_id: number;
  name: string;
  description: string | null;
  current_objective: string | null;
  status: StartupStatus;
  created_at: Iso;
  updated_at: Iso;
}

export interface LeadOut {
  id: number;
  startup_id: number;
  name: string;
  company: string | null;
  role: string | null;
  email: string | null;
  phone: string | null;
  website: string | null;
  source: string | null;
  status: LeadStatus;
  notes: string | null;
  last_contacted: Iso | null;
  next_follow_up: Iso | null;
  created_at: Iso;
  updated_at: Iso;
}

export interface OutreachActivityOut {
  id: number;
  lead_id: number;
  startup_id: number;
  type: OutreachType;
  timestamp: Iso;
  message: string | null;
  result: OutreachResult | null;
  notes: string | null;
}

export interface ExperimentOut {
  id: number;
  startup_id: number;
  name: string;
  hypothesis: string | null;
  action: string | null;
  metric: string | null;
  target: string | null;
  result: string | null;
  conclusion: string | null;
  next_action: string | null;
  status: ExperimentStatus;
  started_at: Iso | null;
  ended_at: Iso | null;
}

// --- Analytics -----------------------------------------------------------------

export interface AreaMinutes {
  COLLEGE: number;
  INTERNSHIP: number;
  STARTUP: number;
  PERSONAL: number;
}

export interface TimeAnalytics {
  period: string;
  start: Iso;
  end: Iso;
  focused_minutes: AreaMinutes;
  scheduled_minutes: AreaMinutes;
  total_focused_minutes: number;
}

export interface ProductivityAnalytics {
  period: string;
  start: Iso;
  end: Iso;
  tasks_completed: number;
  tasks_created: number;
  tasks_overdue_open: number;
  completion_rate: number;
  planned_minutes: number;
  actual_minutes: number;
  average_task_duration_minutes: number;
  focus_sessions_count: number;
  focus_minutes: number;
}

export interface StartupPipelineCounts {
  leads_total: number;
  by_status: Partial<Record<LeadStatus, number>>;
}

export interface OutreachTotals {
  total: number;
  sent: number;
  replies: number;
  meetings_booked: number;
  conversions: number;
  reply_rate: number;
  meeting_rate: number;
  conversion_rate: number;
}

export interface StartupAnalytics {
  startup_id: number;
  startup_name: string;
  pipeline: StartupPipelineCounts;
  outreach: OutreachTotals;
  active_goals: number;
  goals_behind: string[];
  running_experiments: number;
  customers: number;
}

export interface WeeklyTrendPoint {
  week_start: string;
  new_leads: number;
  outreach_sent: number;
  replies: number;
  meetings: number;
  conversions: number;
}

export interface StartupTrends {
  startup_id: number;
  weeks: WeeklyTrendPoint[];
}

// --- AI ------------------------------------------------------------------------

export type AISource = "AI" | "DETERMINISTIC";

export interface AgentModelItem {
  id: string;
  name: string;
  role: string;
  provider: string;
  model: string;
  fallback?: string;
  status: string;
}

export interface VoiceConfigOut {
  stt_provider: string;
  stt_model: string;
  tts_provider: string;
  tts_model: string;
  tts_voice: string;
  live_model?: string;
  live_enabled?: boolean;
}

export interface AIStatusOut {
  provider: string;
  model: string;
  configured: boolean;
  responding: boolean;
  status: "OPERATIONAL" | "NOT_RESPONDING" | "NOT_CONFIGURED" | string;
  message: string;
  strategy?: string;
  last_error?: string | null;
  consecutive_failures?: number;
  last_checked_at?: string;
  agents?: AgentModelItem[];
  voice?: VoiceConfigOut;
  models?: Record<string, string>;
}

export interface AIMeta {
  source: AISource;
  ai_available: boolean;
}

export interface RecommendationOut extends AIMeta {
  recommendation_type: "TASK" | "BREAK" | "REST" | "STRATEGIC_NOTE";
  task_id: number | null;
  title: string;
  reason: string;
  duration_minutes: number | null;
  expected_outcome: string | null;
  confidence: number;
}

export interface PlanDayBlock {
  task_id: number | null;
  start: Iso;
  end: Iso;
  reason: string;
}

export interface PlanDayOut extends AIMeta {
  date: string;
  blocks: PlanDayBlock[];
  unscheduled_task_ids: number[];
  summary: string | null;
}

export interface DailyReviewAIOut extends AIMeta {
  summary: string;
  college_status: string | null;
  internship_status: string | null;
  startup_status: string | null;
  main_problem: string | null;
  recommendation_for_tomorrow: string | null;
}

export interface StartupAnalysisOut extends AIMeta {
  observation: string;
  possible_cause: string | null;
  recommendation: string | null;
  priority: "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";
  data_evidence: Record<string, number> | null;
}

export interface AskIRISResponse extends AIMeta {
  answer: string;
  follow_ups: string[];
  conversation_id: number;
  coding_action?: { status: "drafted" | "ambiguous" | "project_required"; task_id?: string; project_id?: number; project_name?: string; projects?: Array<{id:number;name:string}> } | null;
}

export interface VisualActionableItem {
  kind: string;
  title?: string;
  amount?: number | null;
  merchant?: string | null;
  category?: string | null;
  due_date?: string | null;
}

/** Text-only telemetry derived from an ephemeral image; never includes image data. */
export interface VisualContext {
  summary: string;
  extracted_text_or_code: string;
  detected_domain: string;
  actionable_items: VisualActionableItem[];
  memory_facts: string[];
  provider: string;
  model: string;
  image_persisted: boolean;
}

export interface VisionIngestResponse {
  answer: string;
  conversation_id: number;
  source: AISource | string;
  actions_taken: ActionExecuted[];
  visual_context: VisualContext;
  memory_id: number;
  image_persisted: boolean;
  message: ChatMessageOut;
}

export interface ConversationRow {
  id: number;
  title: string;
  updated_at: Iso;
}

export interface MessageRow {
  id: number;
  role: "USER" | "ASSISTANT" | "SYSTEM" | "TOOL";
  content: string;
  created_at: Iso;
}

// --- Intelligence (Phase 3) ---------------------------------------------------

export type DecisionType = "MUST_DO" | "SHOULD_DO" | "COULD_DO" | "WAIT" | "ASK_USER";
export type DecisionFeedbackStatus =
  | "ACCEPTED"
  | "REJECTED"
  | "DEFERRED"
  | "COMPLETED"
  | "PARTIALLY_COMPLETED";

export interface AlternativeOption {
  title: string;
  area: string | null;
  trade_off_reason: string;
}

export interface DecisionStep {
  step_number: number;
  title: string;
  task_id: number | null;
  area: string | null;
  duration_minutes: number;
  reason: string;
  expected_outcome: string | null;
}

export interface DecisionRecommendationOut extends AIMeta {
  recommendation_type: "TASK" | "BREAK" | "REST" | "STRATEGIC_NOTE" | "SEQUENCE" | "ASK_USER";
  decision_type: DecisionType;
  decision: string | null;
  task_id: number | null;
  title: string;
  reason: string;
  duration_minutes: number | null;
  expected_outcome: string | null;
  confidence: number;
  opportunity_cost: string | null;
  evidence: string[];
  observed_facts?: string[];
  derived_insights?: string[];
  alternatives_considered?: AlternativeOption[];
  sequence?: DecisionStep[];
  missing_information?: string | null;
}

export interface CurrentWindowInfo {
  is_in_flexible_window: boolean;
  is_in_hard_constraint: boolean;
  active_block_name: string | null;
  active_block_type: string | null;
  minutes_remaining_in_block: number | null;
  minutes_until_next_hard_constraint: number | null;
  next_hard_constraint_name: string | null;
}

export interface SignalOut {
  id?: number | null;
  domain: string;
  signal_type: string;
  source: string;
  provenance: string;
  importance: number;
  urgency: number;
  title: string;
  summary: string | null;
  payload?: Record<string, unknown> | null;
  timestamp: Iso;
  expires_at?: Iso | null;
  is_active: boolean;
}

export interface AttentionItemOut {
  id: string;
  type: string;
  domain: string;
  title: string;
  description: string;
  score: number;
  urgency: number;
  impact: number;
  provenance: string;
  deadline: Iso | null;
  suggested_action: string | null;
  source_id: number | string | null;
}

export interface DecisionHistoryOut {
  id: number;
  user_id: number;
  task_id: number | null;
  recommendation_type: string;
  decision_type: string;
  title: string;
  reason: string | null;
  expected_outcome: string | null;
  duration_minutes: number | null;
  confidence: number | null;
  source: string;
  opportunity_cost: string | null;
  evidence: string[] | null;
  feedback: string | null;
  feedback_notes: string | null;
  feedback_at: Iso | null;
  created_at: Iso;
}

export interface DecisionFeedbackIn {
  recommendation_id: number;
  feedback: DecisionFeedbackStatus | string;
  notes?: string | null;
}

export interface DecisionFeedbackOut {
  id: number;
  recommendation_id: number;
  feedback: string;
  feedback_notes: string | null;
  feedback_at: Iso;
  message: string;
}

export interface RecurringScheduleIn {
  name: string;
  type?: string;
  days_of_week?: string;
  start_time: string;
  end_time: string;
  is_hard_constraint?: boolean;
  status?: string;
  extra_data?: Record<string, unknown> | null;
}

export interface RecurringScheduleUpdate {
  name?: string | null;
  type?: string | null;
  days_of_week?: string | null;
  start_time?: string | null;
  end_time?: string | null;
  is_hard_constraint?: boolean | null;
  status?: string | null;
  extra_data?: Record<string, unknown> | null;
}

export interface RecurringScheduleOut {
  id: number;
  user_id: number;
  name: string;
  type: string;
  days_of_week: string;
  start_time: string;
  end_time: string;
  is_hard_constraint: boolean;
  status: string;
  extra_data?: Record<string, unknown> | null;
  created_at: Iso;
  updated_at: Iso;
}

export interface TodayStateOut {
  date: string;
  current_time: string;
  user_timezone: string;
  available_minutes_today: number;
  current_window: CurrentWindowInfo;
  fixed_commitments: Array<{
    name: string;
    start: string;
    end: string;
    type?: string;
    is_hard_constraint?: boolean;
  }>;
  flexible_windows: Array<{
    start: string;
    end: string;
    minutes?: number;
  }>;
  urgent_obligations: Array<{
    title: string;
    deadline?: string;
    urgency?: string | number;
    area?: string;
    type?: string;
  }>;
  tasks: Array<Record<string, unknown>>;
  goals: Array<Record<string, unknown>>;
  startup?: Record<string, unknown> | null;
  current_recommendation?: Record<string, unknown> | null;
  attention_items: AttentionItemOut[];
  domain_signals: Record<string, SignalOut[]>;
  recent_decisions: Array<{
    id: number;
    title: string;
    decision_type: string;
    feedback: string | null;
    created_at: Iso;
  }>;
  ai_status?: AIStatusOut | null;
}

// --- Chat & Assistant (Phase 4) -----------------------------------------------

export interface ActionExecuted {
  tool_name: string;
  success: boolean;
  summary: string | null;
  error?: string | null;
  data?: unknown;
}

export interface ImageAttachmentPayload {
  image_base64: string;
  mime_type?: string;
}

export interface ChatMessageIn {
  content: string;
  /** Spoken by voice: IRIS keeps the reply short enough to read aloud. */
  voice?: boolean;
  /** Reply without waiting for memory extraction; then call chatApi.remember(). */
  defer_memory?: boolean;
  /** Ephemeral image payload; the backend drops it after analysis. */
  image_base64?: string;
  mime_type?: string;
  /** Ephemeral multiple image payloads. */
  images?: ImageAttachmentPayload[];
}

export interface AIMemoryUpdated {
  id: number;
  category: string;
  key: string | null;
  content: string;
  importance: number;
}

export interface MemoryActionChange {
  node_id: string;
  canonical_key?: string;
  node_type?: string;
  title: string;
  action: string;
  before?: string | null;
  after?: string | null;
  restored_status?: string;
}

export interface MemoryProposedAction {
  node_id: string;
  canonical_key: string;
  node_type: string;
  layer: "knowledge" | "execution" | string;
  title: string;
  summary?: string;
  current_status: string;
  action: string;
  reason: string;
  selected: boolean;
}

export interface MemoryActionPayload {
  ok: boolean;
  state: "applied" | "confirmation_required" | "reverted" | "cancelled" | "noop";
  plan_id?: string | null;
  instruction?: string;
  summary: string;
  changes?: MemoryActionChange[];
  proposed_actions?: MemoryProposedAction[];
  undo_token?: string | null;
  reverted_count?: number;
}

export interface ChatMessageOut {
  id: number;
  conversation_id: number;
  role: "USER" | "ASSISTANT" | "SYSTEM" | "TOOL";
  content: string;
  actions_taken: ActionExecuted[];
  evidence: string[];
  recommended_action: {
    task_id?: number | null;
    title?: string;
    duration_minutes?: number | null;
    decision_type?: string;
    reason?: string;
  } | null;
  source: AISource | string;
  memories_updated?: AIMemoryUpdated[];
  created_at: Iso;
  fast_path?: boolean;
  visual_context?: VisualContext | null;
  memory_action?: MemoryActionPayload | null;
}

export interface ConversationOut {
  id: number;
  title: string;
  /** Rolling summary shared with every other conversation (IRIS's episodic memory). */
  summary?: string | null;
  topics?: string[] | null;
  created_at: Iso;
  updated_at: Iso;
}

export interface ConversationDetailOut {
  id: number;
  title: string;
  created_at: Iso;
  updated_at: Iso;
  messages: ChatMessageOut[];
}

// --- Memories & Context Layer ------------------------------------------------

export type MemoryCategory =
  | "PREFERENCE"
  | "ROUTINE"
  | "WORK_STYLE"
  | "FACT"
  | "PEOPLE"
  | "PROJECT"
  | "CONSTRAINT"
  | "INSTRUCTION"
  | "VISUAL_CONTEXT"
  | "GENERAL";

export interface AIMemoryOut {
  id: number;
  user_id: number;
  conversation_id: number | null;
  category: MemoryCategory;
  key: string | null;
  content: string;
  importance: number;
  confidence: number;
  source: string;
  is_active: boolean;
  access_count: number;
  last_accessed_at: Iso | null;
  created_at: Iso;
  updated_at: Iso;
}

export interface AIMemoryIn {
  content: string;
  category?: MemoryCategory;
  key?: string | null;
  importance?: number;
  confidence?: number;
  conversation_id?: number | null;
}

export interface AIMemoryUpdate {
  content?: string;
  category?: MemoryCategory;
  key?: string | null;
  importance?: number;
  is_active?: boolean;
}


// --- Assistant awareness (situation + personal model + briefing) -------------

export interface BriefingPoint {
  kind: "now" | "next" | "risk" | "deadline" | "focus" | "energy" | "tip" | "change" | "done";
  text: string;
}

export interface BriefingOut {
  greeting: string;
  headline: string;
  points: BriefingPoint[];
  text: string;
  source: "AI" | "DETERMINISTIC";
}

// --- Personal finance ------------------------------------------------------------

export type TransactionKind = "EXPENSE" | "INCOME";
export type PaymentAccount = "UPI" | "CASH" | "CARD" | "BANK" | "WALLET" | "OTHER";
export type BillFrequency = "WEEKLY" | "MONTHLY" | "QUARTERLY" | "YEARLY" | "ONCE";
export type SavingsGoalStatus = "ACTIVE" | "ACHIEVED" | "ARCHIVED";

export const PAYMENT_ACCOUNTS: PaymentAccount[] = ["UPI", "CASH", "CARD", "BANK", "WALLET", "OTHER"];
export const BILL_FREQUENCIES: BillFrequency[] = ["MONTHLY", "WEEKLY", "QUARTERLY", "YEARLY", "ONCE"];

/** Calendar dates (no time) from the API: "2026-10-08". */
export type IsoDate = string;

export interface TransactionOut {
  id: number;
  kind: TransactionKind;
  amount: number;
  category: string;
  account: PaymentAccount;
  occurred_on: IsoDate;
  note: string | null;
  bill_id: number | null;
  created_at: Iso;
}

export interface TransactionIn {
  kind?: TransactionKind;
  amount?: number;
  category?: string;
  account?: PaymentAccount;
  occurred_on?: IsoDate | null;
  note?: string | null;
}

export interface BudgetStatus {
  id: number;
  category: string;
  monthly_limit: number;
  spent: number;
  remaining: number;
  percent: number;
}

export interface BillOut {
  id: number;
  name: string;
  amount: number;
  category: string;
  account: PaymentAccount;
  frequency: BillFrequency;
  next_due: IsoDate;
  last_paid_on: IsoDate | null;
  active: boolean;
  note: string | null;
  days_until_due: number;
}

export interface BillIn {
  name?: string;
  amount?: number;
  category?: string;
  account?: PaymentAccount;
  frequency?: BillFrequency;
  next_due?: IsoDate;
  active?: boolean;
  note?: string | null;
}

export interface SavingsGoalOut {
  id: number;
  name: string;
  target_amount: number;
  saved_amount: number;
  deadline: IsoDate | null;
  status: SavingsGoalStatus;
  note: string | null;
  percent: number;
}

export interface SavingsGoalIn {
  name?: string;
  target_amount?: number;
  saved_amount?: number;
  deadline?: IsoDate | null;
  status?: SavingsGoalStatus;
  note?: string | null;
}

export interface FinanceSummary {
  month: string;
  today: IsoDate;
  income: number;
  expense: number;
  net: number;
  previous_month_expense: number;
  by_category: { category: string; amount: number; budget: number | null }[];
  income_by_category: { category: string; amount: number }[];
  daily: { day: IsoDate; expense: number; income: number }[];
  budgets: BudgetStatus[];
  bills_due: BillOut[];
  savings: SavingsGoalOut[];
  recent: TransactionOut[];
}

export interface FinanceCategories {
  expense: string[];
  income: string[];
}

// --- Routines & today ------------------------------------------------------------

export interface HabitDay {
  day: IsoDate;
  scheduled: boolean;
  done: boolean;
}

export interface HabitOut {
  id: number;
  name: string;
  days_of_week: string;
  time: string | null;
  duration_min: number | null;
  description: string | null;
  active: boolean;
  position: number;
  scheduled_today: boolean;
  done_today: boolean;
  streak: number;
  best_streak: number;
  last_7: HabitDay[];
}

export interface HabitIn {
  name?: string;
  days_of_week?: string;
  time?: string | null;
  duration_min?: number | null;
  description?: string | null;
  active?: boolean;
}

export interface SituationTask {
  id: number;
  title: string;
  area: LifeArea;
  priority: TaskPriority;
  status: TaskStatus;
  due: string | null;
  estimated_minutes: number | null;
}

/** The live snapshot IRIS reasons over (GET /assistant/situation). */
export interface Situation {
  now: {
    local_time: string;
    timezone: string;
    part_of_day: string;
    current_block: string | null;
    in_hard_commitment: boolean;
    minutes_left_in_block: number | null;
    next_flexible_window: string | null;
    next_commitment: string | null;
    minutes_until_next_commitment: number | null;
    free_minutes: number | null;
    sleep_time: string | null;
  };
  today_schedule: { start: string; end: string; title: string; kind: string; hard: boolean; status: "done" | "now" | "upcoming" }[];
  tasks: {
    open_count: number;
    in_progress: SituationTask[];
    overdue: SituationTask[];
    due_today: SituationTask[];
    due_this_week: SituationTask[];
    blocked: SituationTask[];
  };
  done: { today: { title: string; area: LifeArea; at: string }[]; last_7_days_count: number };
}

// --- Workouts ----------------------------------------------------------------------

export interface ExerciseIn {
  name: string;
  sets_reps?: string | null;
  time?: string | null;
  muscles?: string | null;
  weight?: string | null;
  notes?: string | null;
}

export interface ExerciseOut extends ExerciseIn {
  id: number;
  position: number;
  sets_reps: string | null;
  time: string | null;
  muscles: string | null;
  weight: string | null;
  notes: string | null;
  done_today: boolean;
}

export interface WorkoutIn {
  name?: string;
  focus?: string | null;
  days_of_week?: string;
  duration?: string | null;
  notes?: string | null;
  exercises?: ExerciseIn[];
}

export interface WorkoutOut {
  id: number;
  name: string;
  focus: string | null;
  days_of_week: string;
  duration: string | null;
  notes: string | null;
  is_today: boolean;
  exercises: ExerciseOut[];
  done_count: number;
  last_done_on: IsoDate | null;
}

// --- Behaviour patterns ----------------------------------------------------------------

export interface BehaviorTrend {
  recent_pct: number;
  prior_pct: number;
  direction: "improving" | "slipping" | "steady";
}

export interface Behavior {
  window_days: number;
  consistency_score: number | null;
  confidence: "early" | "growing" | "solid";
  evidence: number;
  deadlines: {
    samples: number;
    enough: boolean;
    on_time?: number;
    late?: number;
    missed?: number;
    dropped?: number;
    on_time_pct?: number;
    typical_delay?: string | null;
    slipping_area?: string | null;
    trend?: BehaviorTrend | null;
  } | null;
  routines: {
    samples: number;
    enough: boolean;
    pct?: number;
    routines: { name: string; done: number; scheduled: number; pct: number }[];
    weakest_day?: { day: string; pct: number } | null;
    strongest_day?: { day: string; pct: number } | null;
    trend?: BehaviorTrend | null;
  } | null;
  workouts: { samples: number; enough: boolean; full?: number; partial?: number; skipped?: number; pct?: number } | null;
  money: {
    samples: number;
    enough: boolean;
    month_so_far?: number;
    last_month_same_point?: number;
    change_pct?: number | null;
    top_category?: string | null;
    weekend_heavier?: boolean;
  } | null;
  engagement: { active_days: number; of_days: number };
  adapt: { iris: string; you: string }[];
}

// --- IRIS Knowledge System -----------------------------------------------------

export interface KnowledgeNode {
  id: string;
  node_type: string;
  canonical_name: string;
  normalized_name: string;
  description: string | null;
  aliases: string[];
  metadata: Record<string, unknown>;
  status: string;
  sensitivity: string;
  access_level: string;
  claim_count: number;
  created_at: string | null;
  updated_at: string | null;
  archived_at: string | null;
}

export interface KnowledgeClaim {
  id: string;
  node_id: string;
  node_name: string | null;
  node_type: string | null;
  claim_text: string;
  claim_type: string;
  category: string;
  confidence: number;
  verification_status: string;
  source_id: string | null;
  valid_from: string | null;
  valid_until: string | null;
  observed_at: string | null;
  recorded_at: string | null;
  supersedes_claim_id: string | null;
  superseded_by_claim_id: string | null;
  sensitivity: string;
  access_level: string;
  metadata: Record<string, unknown>;
  archived_at: string | null;
}

export interface KnowledgeRelationship {
  id: string;
  source_node_id: string;
  target_node_id: string;
  relationship_type: string;
  confidence: number;
  valid_from: string | null;
  valid_until: string | null;
  metadata: Record<string, unknown>;
}

export interface KnowledgeGraph {
  nodes: KnowledgeNode[];
  relationships: KnowledgeRelationship[];
  truncated: boolean;
}

export interface KnowledgeNote {
  id: string;
  node_id: string | null;
  title: string;
  note_type: string;
  storage_path: string;
  content_hash: string;
  db_version: number;
  sync_status: string;
  conflict_path: string | null;
  sensitivity: string;
  access_level: string;
  metadata: Record<string, unknown>;
  last_synced_at: string | null;
  archived_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface KnowledgeNoteDetail {
  note: KnowledgeNote;
  content: string;
  content_hash: string;
  missing: boolean;
}

export interface KnowledgeVersion {
  id: string;
  entity_type: string;
  entity_id: string;
  version_number: number;
  change_type: string;
  change_reason: string | null;
  actor: string;
  snapshot: Record<string, unknown>;
  created_at: string | null;
}

export interface KnowledgeReview {
  id: string;
  review_type: string;
  target_type: string;
  target_id: string;
  status: string;
  reason: string | null;
  details: Record<string, unknown>;
  created_at: string | null;
}

export interface KnowledgeOverview {
  recent_nodes: KnowledgeNode[];
  recent_claims: KnowledgeClaim[];
  important_projects: KnowledgeNode[];
  recent_insights: KnowledgeClaim[];
  reviews: KnowledgeReview[];
  categories: { key: string; label: string }[];
  counts_by_type: Record<string, number>;
  totals: Record<string, number>;
  health: KnowledgeHealth;
}

export interface KnowledgeSearchResult {
  claim_id: string;
  node_id: string;
  node_name: string;
  node_type: string;
  claim_text: string;
  claim_type: string;
  category: string;
  confidence: number;
  verification_status: string;
  sensitivity: string;
  score: number;
  signals: string[];
  source: string | null;
  valid_from: string | null;
  valid_until: string | null;
  superseded_by_claim_id: string | null;
}

export interface KnowledgeSearch {
  query: string;
  as_of: string | null;
  results: KnowledgeSearchResult[];
  count: number;
  candidate_count: number;
  truncated: boolean;
}

export interface KnowledgeCaptureResult {
  source_id: string;
  job_id: string | null;
}

export interface KnowledgeJob {
  id: string;
  job_type: string;
  status: string;
  attempts: number;
  max_attempts: number;
  last_error: string | null;
  result: Record<string, unknown> | null;
  created_at: string | null;
  completed_at: string | null;
}

export interface KnowledgeJobs {
  by_status: Record<string, number>;
  queued: number;
  running: number;
  failed: number;
  dead: number;
  oldest_queued_at: string | null;
  worker_id: string;
  recent: KnowledgeJob[];
}

export interface KnowledgeHealth {
  state: string;
  counts: Record<string, number>;
  jobs_by_status: Record<string, number>;
  queued_jobs: number;
  oldest_queued_at: string | null;
  embedding_coverage: number;
  vault: { backend: string; bucket: string; configured: boolean };
  pgvector: { enabled: boolean; available: boolean };
  generated_at: string;
}

export interface KnowledgePermission {
  id: string;
  knowledge_type: string;
  knowledge_id: string | null;
  principal_type: string;
  principal_id: string;
  access_level: string;
  can_read: boolean;
  can_write: boolean;
  expires_at: string | null;
  created_at: string | null;
}

export interface KnowledgeInsights {
  insights: KnowledgeClaim[];
  reviews: KnowledgeReview[];
  counts: { inferences: number; understanding: number; open_reviews: number };
}
