/** Centralized TanStack Query keys — one factory, no ad-hoc key strings. */

import type { TaskFilters } from "@/api/endpoints";

export const qk = {
  me: ["me"] as const,

  tasks: (filters: TaskFilters = {}) => ["tasks", filters] as const,
  projects: () => ["projects"] as const,
  goals: (area?: string) => ["goals", area ?? "all"] as const,

  timeBlocks: (range?: Record<string, unknown>) => ["time-blocks", range] as const,
  calendarEvents: (range?: Record<string, unknown>) => ["calendar-events", range] as const,
  availability: (params?: Record<string, unknown>) => ["availability", params] as const,

  focus: () => ["focus"] as const,
  reviews: () => ["reviews"] as const,

  startup: () => ["startup"] as const,
  leads: (filters: { startup_id?: number; status?: string } = {}) => ["leads", filters] as const,
  outreach: (filters: { lead_id?: number } = {}) => ["outreach", filters] as const,
  experiments: (filters: { status?: string } = {}) => ["experiments", filters] as const,

  analyticsTime: (period: string) => ["analytics-time", period] as const,
  analyticsProductivity: (period: string) => ["analytics-productivity", period] as const,
  analyticsStartup: () => ["analytics-startup"] as const,
  startupTrends: (weeks: number) => ["startup-trends", weeks] as const,
  priorities: () => ["priorities"] as const,

  recommendation: (params?: Record<string, unknown>) => ["ai-recommendation", params] as const,
  planDay: () => ["ai-plan-day", "draft"] as const,
  aiStatus: () => ["ai-status"] as const,

  // --- Intelligence (Phase 3) ---
  todayState: () => ["intelligence-today"] as const,
  signals: (params?: Record<string, unknown>) => ["intelligence-signals", params] as const,
  attention: () => ["intelligence-attention"] as const,
  decisions: (params?: Record<string, unknown>) => ["intelligence-decisions", params] as const,
  recurringSchedules: () => ["intelligence-recurring-schedules"] as const,

  // --- Chat & Assistant (Phase 4) ---
  chatConversations: () => ["chat-conversations"] as const,
  chatConversation: (id: number) => ["chat-conversation", id] as const,
  memories: (params?: Record<string, unknown>) => ["memories", params] as const,
  briefing: () => ["assistant-briefing"] as const,

  // --- Diary & Notes Notebook ---
  diary: (filters?: Record<string, unknown>) => ["diary-entries", filters] as const,
  diarySummary: () => ["diary-summary"] as const,

  // --- Native IRIS Fitness v2 ---
  fitness: () => ["fitness"] as const,
  fitnessToday: () => ["fitness", "today"] as const,
  fitnessRoutines: (activeOnly = false) => ["fitness", "routines", { activeOnly }] as const,
  fitnessExercises: (params?: Record<string, unknown>) => ["fitness", "exercises", params ?? {}] as const,
  fitnessMuscleMap: (windowDays = 7) => ["fitness", "muscle-map", windowDays] as const,
  fitnessOverview: (days = 365) => ["fitness", "overview", days] as const,
  fitnessBodyWeight: (limit = 180) => ["fitness", "body-weight", limit] as const,
  fitnessSessions: (params?: Record<string, unknown>) => ["fitness", "sessions", params ?? {}] as const,

  // --- IRIS Knowledge System ---
  knowledgeHealth: () => ["knowledge-health"] as const,
  knowledgeOverview: () => ["knowledge-overview"] as const,
  knowledgeNodes: (filters?: Record<string, unknown>) => ["knowledge-nodes", filters] as const,
  knowledgeNode: (id: string) => ["knowledge-node", id] as const,
  knowledgeGraph: (id: string, depth: number, limit: number) =>
    ["knowledge-graph", id, depth, limit] as const,
  knowledgeClaims: (filters?: Record<string, unknown>) => ["knowledge-claims", filters] as const,
  knowledgeNote: (id: string) => ["knowledge-note", id] as const,
  knowledgeNotes: (filters?: Record<string, unknown>) => ["knowledge-notes", filters] as const,
  knowledgeHistory: (filters?: Record<string, unknown>) =>
    ["knowledge-history", filters] as const,
  knowledgeInsights: () => ["knowledge-insights"] as const,
  knowledgeJobs: () => ["knowledge-jobs"] as const,
  knowledgePermissions: () => ["knowledge-permissions"] as const,
};

