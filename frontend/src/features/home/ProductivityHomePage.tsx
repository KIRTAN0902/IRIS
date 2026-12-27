import { useEffect } from "react";
import {
  AlertCircle,
  ArrowRight,
  Bot,
  Calendar,
  CheckCircle2,
  Clock,
  Flame,
  ListTodo,
  Monitor,
  Play,
  RefreshCw,
  Repeat,
  Rocket,
  ShieldAlert,
  Sparkles,
  StopCircle,
  Zap,
} from "lucide-react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import {
  useCheckHabit,
  useCompleteFocus,
  useCompleteTask,
  useHabits,
  useMe,
  useRecommendation,
  useSituation,
  useStartFocus,
  useStartupAnalytics,
} from "@/hooks/queries";
import { useFocusStore } from "@/stores";
import { useLensStore } from "@/stores/lensStore";
import { useVoiceSession } from "@/features/home/VoiceSession";
import { cn } from "@/lib/format";

export function ProductivityHomePage() {
  const navigate = useNavigate();
  const activeLens = useLensStore((s) => s.activeLens);
  const settingsOpen = useLensStore((s) => s.settingsOpen);
  const historyDrawerOpen = useLensStore((s) => s.historyDrawerOpen);
  const setActiveLens = useLensStore((s) => s.setActiveLens);
  const setHorizonTab = useLensStore((s) => s.setHorizonTab);
  const voice = useVoiceSession();

  // Spacebar toggles voice listening on/off strictly on the Home screen
  useEffect(() => {
    if (activeLens !== "home") return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.code !== "Space" || e.repeat || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) {
        return;
      }
      if (settingsOpen || historyDrawerOpen) return;
      const activeEl = document.activeElement as HTMLElement | null;
      if (activeEl) {
        const tag = activeEl.tagName;
        if (
          tag === "INPUT" ||
          tag === "TEXTAREA" ||
          tag === "SELECT" ||
          tag === "BUTTON" ||
          tag === "A" ||
          activeEl.isContentEditable ||
          activeEl.getAttribute("contenteditable") === "true" ||
          activeEl.closest('[role="dialog"], [aria-modal="true"]')
        ) {
          return;
        }
      }
      if (document.querySelector('[role="dialog"], [aria-modal="true"]')) return;
      e.preventDefault();
      if (voice.phase === "off") {
        void voice.start();
      } else {
        voice.end();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeLens, settingsOpen, historyDrawerOpen, voice]);

  const situation = useSituation();
  const recommendation = useRecommendation({ use_ai: false });
  const startupAnalytics = useStartupAnalytics();
  const habits = useHabits();
  const me = useMe();
  const checkHabit = useCheckHabit();
  const completeTask = useCompleteTask();
  const runningFocus = useFocusStore((s) => s.running);
  const startFocus = useStartFocus();
  const completeFocus = useCompleteFocus();

  // Shared canonical query keys across Home, TopHUD, Studio, and Fleet
  const computer = useQuery({
    queryKey: ["computer-status"],
    queryFn: () => api.get<any>("/computer/status"),
    staleTime: 10_000,
    refetchInterval: 15_000,
  });

  const approvalsQuery = useQuery({
    queryKey: ["coworker-approvals", "pending"],
    queryFn: () => api.get<any[]>("/coworkers/approvals?status=pending"),
    staleTime: 10_000,
    refetchInterval: 20_000,
  });

  const coworkersQuery = useQuery({
    queryKey: ["coworkers"],
    queryFn: () => api.get<any[]>("/coworkers"),
    staleTime: 15_000,
    refetchInterval: 30_000,
  });

  const s = situation.data;
  const rec = recommendation.data;
  const startup = startupAnalytics.data;
  const nowBlock = s?.now?.current_block;
  const nextCommitment = s?.now?.next_commitment;
  const minutesLeft = s?.now?.minutes_left_in_block;
  const localTime = s?.now?.local_time;

  const urgentTasks = [
    ...(s?.tasks?.overdue ?? []),
    ...(s?.tasks?.in_progress ?? []),
    ...(s?.tasks?.due_today ?? []),
  ].slice(0, 5);

  const habitsToday = (habits.data ?? []).filter((h) => h.active && h.scheduled_today);
  const habitsDone = habitsToday.filter((h) => h.done_today).length;
  const habitsTotal = habitsToday.length;
  const routinePct = habitsTotal > 0 ? Math.round((habitsDone / habitsTotal) * 100) : 0;

  const pendingApprovals = approvalsQuery.data ?? [];
  const coworkerList = (coworkersQuery.data ?? []).filter(
    (c) =>
      !String(c.name || "").toLowerCase().includes("iris core") &&
      !String(c.name || "").toLowerCase().includes("bubba"),
  );
  const activeCoworkersCount = coworkerList.filter((c) => c.availability !== false).length;

  const greeting = () => {
    const h = new Date().getHours();
    const name = me.data?.name?.split(" ")[0] || "Kirtan";
    if (h >= 4 && h < 12) return `Good morning, ${name}`;
    if (h >= 12 && h < 17) return `Good afternoon, ${name}`;
    return `Good evening, ${name}`;
  };

  const currentDateFormatted = new Intl.DateTimeFormat("en-US", {
    weekday: "long",
    month: "long",
    day: "numeric",
    year: "numeric",
  }).format(new Date());

  const openLens = (lens: "home" | "studio" | "horizon" | "fleet" | "vault", tab?: string) => {
    setActiveLens(lens);
    if (lens === "horizon" && tab) {
      setHorizonTab(tab as Parameters<typeof setHorizonTab>[0]);
      navigate(`/?lens=horizon&tab=${tab}`);
      return;
    }
    navigate(lens === "home" ? "/" : `/?lens=${lens}`);
  };

  const recDecisionLabel = rec?.decision_type?.replace(/_/g, " ") || "FOCUS";
  const recDuration = rec?.duration_minutes || 25;

  return (
    <div className="relative min-h-[calc(100vh-3.5rem)] w-full overflow-y-auto bg-ops-ground">
      {/* 1. Main Structured Productivity Canvas */}
      <div className="mx-auto max-w-6xl px-4 py-6 md:px-8 space-y-6 pb-28">
        {/* Header: Date, Greeting & System Presence */}
        <header className="flex flex-col md:flex-row md:items-end justify-between gap-4 border-b border-ops-line/80 pb-5">
          <div>
            <div className="flex items-center gap-2">
              <span className="inline-flex items-center gap-1.5 rounded-full bg-ai/10 px-2.5 py-0.5 text-[11px] font-semibold text-ai border border-ai/20">
                <span className="h-1.5 w-1.5 rounded-full bg-ai animate-pulse" />
                IRIS Sovereign OS
              </span>
              <span className="text-xs text-ink-faint">·</span>
              <span className="text-xs text-ink-dim font-medium">{currentDateFormatted}</span>
            </div>
            <h1 className="text-2xl sm:text-3xl font-extrabold tracking-tight text-ink mt-1.5 font-display">
              {greeting()}
            </h1>
          </div>

          {/* Real-time Ambient Telemetry Badges */}
          <div className="flex flex-wrap items-center gap-2 text-xs">
            {localTime && (
              <div className="flex items-center gap-1.5 rounded-xl border border-ops-line bg-ops-panel px-3 py-1.5 text-ink-dim shadow-2xs">
                <Clock size={13} className="text-ai" />
                <span className="font-mono font-medium text-ink">{localTime}</span>
              </div>
            )}
            <div className="flex items-center gap-1.5 rounded-xl border border-ops-line bg-ops-panel px-3 py-1.5 text-ink-dim shadow-2xs">
              <Monitor
                size={13}
                className={computer.data?.companion_online ? "text-emerald-500" : "text-amber-500"}
              />
              <span>{computer.data?.companion_online ? "Windows Companion Online" : "Companion Idle"}</span>
            </div>
            <button
              type="button"
              onClick={() => openLens("fleet")}
              className="flex items-center gap-1.5 rounded-xl border border-ops-line bg-ops-panel px-3 py-1.5 text-ink-dim hover:border-ai/40 hover:text-ink transition shadow-2xs cursor-pointer"
            >
              <Bot size={13} className="text-ai" />
              <span>
                {pendingApprovals.length > 0
                  ? `${pendingApprovals.length} Approval(s) Waiting`
                  : `${activeCoworkersCount} Specialists Ready`}
              </span>
            </button>
          </div>
        </header>

        {/* Backend unreachable notice (honest state, never masks outage as "all clear") */}
        {situation.isError && (
          <div className="flex items-center justify-between gap-3 rounded-2xl border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-xs text-amber-800">
            <div className="flex items-center gap-2">
              <AlertCircle size={15} className="shrink-0 text-amber-600" />
              <span>Could not load live operational state from IRIS backend.</span>
            </div>
            <button
              type="button"
              onClick={() => {
                void situation.refetch();
                void recommendation.refetch();
              }}
              className="inline-flex items-center gap-1 rounded-lg bg-ops-panel border border-amber-500/30 px-2.5 py-1 font-semibold text-ink hover:bg-ops-raised cursor-pointer"
            >
              <RefreshCw size={12} />
              <span>Retry</span>
            </button>
          </div>
        )}

        {/* 2. SECTION: WHAT RIGHT NOW? (TEMPORAL HORIZON + DETERMINISTIC RECOMMENDATION) */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-5">
          {/* Active Horizon Card */}
          <div className="md:col-span-2 rounded-2xl border border-ops-line bg-ops-panel p-5 shadow-xs flex flex-col justify-between space-y-4">
            <div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-[10px] font-bold uppercase tracking-wider text-ai flex items-center gap-1">
                  <Calendar size={12} />
                  Active Temporal Block
                </span>
                {minutesLeft !== null && minutesLeft !== undefined && (
                  <span className="rounded-full bg-ops-raised px-2 py-0.5 text-[11px] font-mono text-ink-dim border border-ops-line">
                    {minutesLeft}m remaining
                  </span>
                )}
              </div>
              <h2 className="text-xl font-bold text-ink mt-2">
                {situation.isLoading ? "Syncing schedule…" : nowBlock || "Free Flow & Strategic Focus"}
              </h2>
              {nextCommitment ? (
                <p className="text-xs text-ink-dim mt-1.5">
                  Next commitment: <span className="font-semibold text-ink">{nextCommitment}</span>
                </p>
              ) : (
                <p className="text-xs text-ink-faint mt-1.5">
                  No upcoming calendar constraints for the next few hours.
                </p>
              )}
            </div>

            <div className="flex items-center justify-between border-t border-ops-line/60 pt-3 text-xs">
              <span className="text-ink-faint">
                {s?.today_schedule?.length ?? 0} scheduled block(s) today
              </span>
              <button
                type="button"
                onClick={() => openLens("horizon", "schedule")}
                className="font-semibold text-ai hover:underline cursor-pointer flex items-center gap-1"
              >
                <span>Full Schedule</span>
                <ArrowRight size={12} />
              </button>
            </div>
          </div>

          {/* Deterministic "Right Now" Recommendation + 1-Click Focus Engine */}
          <div className="rounded-2xl border border-ops-line bg-ops-panel p-5 shadow-xs flex flex-col justify-between space-y-4">
            <div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-[10px] font-bold uppercase tracking-wider text-ink-faint flex items-center gap-1">
                  <Zap size={12} className="text-amber-500" />
                  {runningFocus ? "Deep Work Engine" : `Do Now · ${recDecisionLabel}`}
                </span>
                {runningFocus ? (
                  <span className="flex items-center gap-1 rounded-full bg-emerald-500/10 px-2 py-0.5 text-[10px] font-bold text-emerald-600 animate-pulse">
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                    Sprint Active
                  </span>
                ) : (
                  rec?.source && (
                    <span className="rounded-full bg-ops-raised px-2 py-0.5 text-[9.5px] font-mono font-semibold text-ink-faint border border-ops-line uppercase">
                      {rec.source}
                    </span>
                  )
                )}
              </div>
              <h3 className="text-base font-bold text-ink mt-2 line-clamp-2">
                {runningFocus
                  ? "Sprint in Progress"
                  : rec?.title || "25m Strategic Deep Work"}
              </h3>
              <p className="text-xs text-ink-dim mt-1 line-clamp-2">
                {runningFocus
                  ? runningFocus.notes || "High-intensity focus block active."
                  : rec?.reason || "Lock onto your highest-leverage deliverable for one clean block."}
              </p>
            </div>

            <div className="space-y-2 pt-2">
              {runningFocus ? (
                <button
                  type="button"
                  onClick={() => completeFocus.mutate({ id: runningFocus.id })}
                  className="w-full inline-flex items-center justify-center gap-2 rounded-xl bg-critical text-white py-2 px-3 text-xs font-semibold hover:bg-critical/90 shadow-xs cursor-pointer transition"
                >
                  <StopCircle size={14} />
                  <span>End Focus Session</span>
                </button>
              ) : rec?.decision_type?.toUpperCase() === "WAIT" ? (
                <button
                  type="button"
                  onClick={() => openLens("horizon", "projects")}
                  className="w-full inline-flex items-center justify-center gap-2 rounded-xl border border-ops-line-bright bg-ops-raised text-ink py-2 px-3 text-xs font-semibold hover:bg-ops-raised/80 shadow-2xs cursor-pointer transition"
                >
                  <ArrowRight size={13} />
                  <span>Review Goals</span>
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() =>
                    startFocus.mutate({
                      task_id: rec?.task_id ?? null,
                      planned_duration: recDuration,
                      notes: rec?.title || "Sprint launched from Home command center",
                    })
                  }
                  className="w-full inline-flex items-center justify-center gap-2 rounded-xl bg-ai text-white py-2 px-3 text-xs font-semibold hover:bg-ai/90 shadow-xs cursor-pointer transition"
                >
                  <Play size={13} className="fill-current" />
                  <span>
                    {rec?.title
                      ? `Start ${recDuration}m Focus`
                      : "Start 25m Focus Sprint"}
                  </span>
                </button>
              )}
            </div>
          </div>
        </div>

        {/* 3. SECTION: DUAL STAGE: URGENT PRIORITIES & DAILY ROUTINES */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
          {/* Urgent Priorities (What matters today & what's falling behind) */}
          <section className="rounded-2xl border border-ops-line bg-ops-panel p-5 shadow-xs space-y-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <div className="h-7 w-7 rounded-lg bg-ai/10 flex items-center justify-center text-ai">
                  <ListTodo size={16} />
                </div>
                <div>
                  <h3 className="text-base font-bold text-ink">Urgent Priorities</h3>
                  <p className="text-[11px] text-ink-faint">
                    {situation.isLoading
                      ? "Loading priority queue…"
                      : `${urgentTasks.length} task(s) requiring immediate execution`}
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => openLens("horizon", "priorities")}
                className="text-xs font-semibold text-ai hover:underline cursor-pointer flex items-center gap-1"
              >
                <span>All Tasks</span>
                <ArrowRight size={11} />
              </button>
            </div>

            {situation.isLoading ? (
              <div className="space-y-2">
                {[0, 1, 2].map((i) => (
                  <div
                    key={i}
                    className="h-14 rounded-xl bg-ops-raised/70 border border-ops-line/60 animate-pulse"
                  />
                ))}
              </div>
            ) : urgentTasks.length === 0 ? (
              <div className="py-10 text-center rounded-xl bg-ops-void border border-dashed border-ops-line/80">
                <CheckCircle2 size={24} className="mx-auto text-emerald-500 mb-1.5 opacity-80" />
                <p className="text-xs font-medium text-ink">All urgent priorities cleared</p>
                <p className="text-[11px] text-ink-faint mt-0.5">
                  You are ahead of schedule. Open Priorities or delegate work via IRIS.
                </p>
              </div>
            ) : (
              <div className="space-y-2">
                {urgentTasks.map((t) => (
                  <div
                    key={t.id}
                    className="group flex items-center justify-between rounded-xl bg-ops-void p-3 border border-ops-line/80 hover:border-ai/40 transition shadow-2xs"
                  >
                    <div className="flex items-center gap-2.5 min-w-0 flex-1">
                      <button
                        type="button"
                        onClick={() => completeTask.mutate({ id: t.id })}
                        title="Mark task completed"
                        className="h-5 w-5 rounded-md border border-ops-line-bright flex items-center justify-center text-transparent hover:text-emerald-500 hover:border-emerald-500 transition cursor-pointer shrink-0"
                      >
                        <CheckCircle2 size={14} />
                      </button>
                      <div className="min-w-0 flex-1">
                        <p className="text-sm font-medium text-ink truncate">{t.title}</p>
                        <div className="flex items-center gap-1.5 mt-0.5">
                          <span className="text-[10px] text-ink-faint font-medium uppercase tracking-wider">
                            {t.area || "General"}
                          </span>
                          {t.due && (
                            <span className="text-[10px] text-critical font-medium">
                              · Due {t.due}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                    {t.priority && (
                      <span
                        className={cn(
                          "rounded-full px-2 py-0.5 text-[10px] font-bold uppercase shrink-0",
                          t.priority.toLowerCase() === "urgent" || t.priority.toLowerCase() === "critical"
                            ? "bg-critical/10 text-critical"
                            : t.priority.toLowerCase() === "high"
                            ? "bg-amber-500/10 text-amber-600"
                            : "bg-ai/10 text-ai",
                        )}
                      >
                        {t.priority}
                      </span>
                    )}
                  </div>
                ))}
              </div>
            )}
          </section>

          {/* Daily Routines & Cadence */}
          <section className="rounded-2xl border border-ops-line bg-ops-panel p-5 shadow-xs space-y-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <div className="h-7 w-7 rounded-lg bg-emerald-500/10 flex items-center justify-center text-emerald-600">
                  <Repeat size={16} />
                </div>
                <div>
                  <h3 className="text-base font-bold text-ink">Daily Routines</h3>
                  <p className="text-[11px] text-ink-faint">
                    {habitsTotal === 0
                      ? "0 of 0 scheduled"
                      : `${habitsDone} of ${habitsTotal} completed (${routinePct}%)`}
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => openLens("horizon", "routines")}
                className="text-xs font-semibold text-ai hover:underline cursor-pointer flex items-center gap-1"
              >
                <span>Manage</span>
                <ArrowRight size={11} />
              </button>
            </div>

            {/* Cadence Progress Bar */}
            <div className="space-y-1.5">
              <div className="h-2 w-full rounded-full bg-ops-raised overflow-hidden">
                <div
                  className="h-full rounded-full bg-emerald-500 transition-all duration-500 ease-out"
                  style={{ width: `${routinePct}%` }}
                />
              </div>
            </div>

            {habits.isLoading ? (
              <div className="space-y-2">
                {[0, 1].map((i) => (
                  <div
                    key={i}
                    className="h-12 rounded-xl bg-ops-raised/70 border border-ops-line/60 animate-pulse"
                  />
                ))}
              </div>
            ) : habitsToday.length === 0 ? (
              <div className="py-10 text-center rounded-xl bg-ops-void border border-dashed border-ops-line/80">
                <Repeat size={24} className="mx-auto text-ink-faint mb-1.5 opacity-60" />
                <p className="text-xs font-medium text-ink">No routines scheduled today</p>
                <p className="text-[11px] text-ink-faint mt-0.5">
                  Add morning, fitness, or evening routines in Routines tab.
                </p>
              </div>
            ) : (
              <div className="space-y-2">
                {habitsToday.map((h) => (
                  <div
                    key={h.id}
                    className="flex items-center justify-between rounded-xl bg-ops-void p-3 border border-ops-line/80 shadow-2xs"
                  >
                    <div className="flex items-center gap-2.5 min-w-0 flex-1">
                      <button
                        type="button"
                        onClick={() => checkHabit.mutate({ id: h.id, done: !h.done_today })}
                        title={h.done_today ? "Uncheck habit" : "Complete habit"}
                        className={cn(
                          "h-5 w-5 rounded-full border flex items-center justify-center transition cursor-pointer shrink-0",
                          h.done_today
                            ? "bg-emerald-500 border-emerald-500 text-white"
                            : "border-ops-line-bright text-transparent hover:border-ai",
                        )}
                      >
                        <CheckCircle2 size={13} />
                      </button>
                      <span
                        className={cn(
                          "text-sm font-medium truncate",
                          h.done_today ? "line-through text-ink-faint" : "text-ink",
                        )}
                      >
                        {h.name}
                      </span>
                    </div>
                    {h.streak > 0 && (
                      <span className="flex items-center gap-1 rounded-full bg-amber-500/10 text-amber-600 px-2 py-0.5 text-[10px] font-bold">
                        <Flame size={11} className="fill-current text-amber-500" />
                        <span>{h.streak}d streak</span>
                      </span>
                    )}
                  </div>
                ))}
              </div>
            )}
          </section>
        </div>

        {/* 4. SECTION: STRATEGIC PROGRESS & AUTONOMOUS OPERATIONS */}
        <section className="space-y-3">
          <div className="flex items-center justify-between">
            <span className="text-[10px] font-bold uppercase tracking-wider text-ai flex items-center gap-1">
              <Sparkles size={12} />
              Strategic Progress & Autonomous Operations
            </span>
            <span className="text-xs text-ink-faint">Progress &gt; Activity</span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            {/* Startup Strategic Priority Outcomes Card (Progress > Activity) */}
            <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 shadow-xs space-y-3">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <div className="h-7 w-7 rounded-lg bg-ai/10 flex items-center justify-center text-ai">
                    <Rocket size={15} />
                  </div>
                  <div>
                    <h4 className="text-xs font-bold text-ink">Startup Pipeline</h4>
                    <p className="text-[10px] text-ink-faint">Strategic Priority Outcomes</p>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => navigate("/startup")}
                  className="text-[11px] font-semibold text-ai hover:underline cursor-pointer"
                >
                  Pipeline →
                </button>
              </div>

              <div className="rounded-xl bg-ops-void p-2.5 border border-ops-line/80 text-xs">
                {startupAnalytics.isLoading ? (
                  <div className="h-9 rounded bg-ops-raised/70 animate-pulse" />
                ) : (
                  <div className="grid grid-cols-4 gap-1.5 text-center">
                    <div>
                      <p className="text-sm font-bold font-mono text-ink">
                        {startup?.pipeline?.leads_total ?? 0}
                      </p>
                      <p className="text-[10px] text-ink-faint">Leads</p>
                    </div>
                    <div>
                      <p className="text-sm font-bold font-mono text-ink">
                        {startup?.outreach?.replies ?? 0}
                      </p>
                      <p className="text-[10px] text-ink-faint">Replies</p>
                    </div>
                    <div>
                      <p className="text-sm font-bold font-mono text-ai">
                        {startup?.outreach?.meetings_booked ?? 0}
                      </p>
                      <p className="text-[10px] text-ink-faint">Meetings</p>
                    </div>
                    <div>
                      <p className="text-sm font-bold font-mono text-emerald-600">
                        {startup?.customers ?? 0}
                      </p>
                      <p className="text-[10px] text-ink-faint">Customers</p>
                    </div>
                  </div>
                )}
              </div>
            </div>

            {/* Specialist Coworkers Swarm & Approvals */}
            <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 shadow-xs space-y-3">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <div className="h-7 w-7 rounded-lg bg-ai/10 flex items-center justify-center text-ai">
                    <Bot size={15} />
                  </div>
                  <div>
                    <h4 className="text-xs font-bold text-ink">Coworker Fleet</h4>
                    <p className="text-[10px] text-ink-faint">
                      {coworkerList.length} Specialist Agents
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => openLens("fleet")}
                  className="text-[11px] font-semibold text-ai hover:underline cursor-pointer"
                >
                  Fleet →
                </button>
              </div>

              <div className="rounded-xl bg-ops-void p-2.5 border border-ops-line/80 text-xs space-y-1">
                {pendingApprovals.length > 0 ? (
                  <button
                    type="button"
                    onClick={() => openLens("fleet")}
                    className="w-full flex items-center justify-between text-critical font-medium hover:underline cursor-pointer"
                  >
                    <span className="flex items-center gap-1.5">
                      <ShieldAlert size={14} />
                      <span>{pendingApprovals.length} approval(s) waiting</span>
                    </span>
                    <ArrowRight size={12} />
                  </button>
                ) : (
                  <div className="flex justify-between text-ink-dim">
                    <span>Swarm Status:</span>
                    <span className="font-semibold text-emerald-600">
                      {activeCoworkersCount} Ready
                    </span>
                  </div>
                )}
                <div className="flex justify-between text-ink-dim">
                  <span>Governance:</span>
                  <span className="font-semibold text-ink">HITL Approvals Active</span>
                </div>
              </div>
            </div>

            {/* Windows 11 Desktop Companion */}
            <div className="rounded-2xl border border-ops-line bg-ops-panel p-4 shadow-xs space-y-3">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <div className="h-7 w-7 rounded-lg bg-ops-raised flex items-center justify-center text-ink">
                    <Monitor size={15} />
                  </div>
                  <div>
                    <h4 className="text-xs font-bold text-ink">Desktop Companion</h4>
                    <p className="text-[10px] text-ink-faint">Windows 11 Laptop Control</p>
                  </div>
                </div>
                <span
                  className={cn(
                    "h-2 w-2 rounded-full",
                    computer.data?.companion_online ? "bg-emerald-500" : "bg-gray-400",
                  )}
                />
              </div>

              <div className="rounded-xl bg-ops-void p-2.5 border border-ops-line/80 text-xs space-y-1">
                <div className="flex justify-between text-ink-dim">
                  <span>Status:</span>
                  <span className="font-semibold text-ink">
                    {computer.data?.session?.kill_switch_engaged
                      ? "🚨 Kill Switch Active"
                      : computer.data?.session?.state === "active"
                      ? "🟢 Desktop Session Active"
                      : computer.data?.companion_online
                      ? "Idle · Ready"
                      : "Companion Offline"}
                  </span>
                </div>
                <div className="flex justify-between text-ink-dim">
                  <span>Host:</span>
                  <span className="font-semibold text-ink">
                    {computer.data?.is_windows ? "Windows Workstation" : "Cloud / Local Host"}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
