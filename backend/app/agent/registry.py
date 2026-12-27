"""Tool Registry for discovering, documenting, and safely executing agent tools."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.awareness import (
    GetCompletedTasksTool,
    GetConversationTool,
    GetPersonalProfileTool,
    GetSituationTool,
    SearchConversationsTool,
)
from app.agent.tools.actions import action_tools
from app.agent.tools.base import Tool
from app.agent.tools.coding import coding_tools
from app.agent.tools.computer import computer_tools
from app.agent.tools.desktop import desktop_tools
from app.agent.tools.diary import diary_tools
from app.agent.tools.drive import drive_tools
from app.agent.tools.email import email_tools
from app.agent.tools.finance import finance_tools
from app.agent.tools.habits import habit_tools
from app.agent.tools.knowledge import knowledge_tools
from app.agent.tools.mesh import mesh_tools
from app.agent.tools.notification import notification_tools
from app.agent.tools.slack import slack_tools
from app.agent.tools.workouts import workout_tools
from app.agent.tools.goals import CreateGoalTool, GetGoalsTool, UpdateGoalTool
from app.agent.tools.intelligence import (
    GetAttentionItemsTool,
    GetCurrentRecommendationTool,
    GetCurrentStateTool,
    GetDecisionHistoryTool,
    GetDecisionRecommendationTool,
    GetTodayStateTool,
    RecordDecisionFeedbackTool,
)
from app.agent.tools.memory import (
    ForgetMemoryTool,
    ListMemoriesTool,
    SaveMemoryTool,
    SearchMemoryTool,
)
from app.agent.tools.schedule import (
    CreateRecurringScheduleTool,
    CreateTimeBlockTool,
    DeleteTimeBlockTool,
    GetRecurringSchedulesTool,
    GetScheduleTool,
    UpdateRecurringScheduleTool,
    UpdateTimeBlockTool,
)
from app.agent.tools.startup import GetOutreachStatusTool, GetStartupStatusTool, LogOutreachTool
from app.agent.tools.tasks import (
    CompleteTasksTool,
    CompleteTaskTool,
    CreateTaskTool,
    DeleteTasksTool,
    DeleteTaskTool,
    GetTasksTool,
    GetTaskTool,
    GetTodayTasksTool,
    UpdateTaskTool,
)
from app.ai.provider import ToolDefinition
from app.models.user import User


# Legacy KG v1 / ai_memories tools retired from default LLM schema exposure
# (kept registered in ToolRegistry for backward-compatible direct execute/get).
_LEGACY_HIDDEN_LLM_TOOLS: frozenset[str] = frozenset({
    "save_memory",
    "search_memory",
    "forget_memory",
    "list_memories",
    "manage_knowledge",
    "search_knowledge",
})

_CORE_LLM_TOOL_NAMES: tuple[str, ...] = (
    "query_brain",
    "curate_knowledge",
    "get_today_tasks",
    "get_tasks",
    "create_task",
    "update_task",
    "complete_task",
    "get_goals",
    "get_schedule",
    "get_situation",
    "search_conversations",
    "get_startup_status",
    "get_attention_items",
)

_DOMAIN_TOOLPACKS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(
            r"\b(?:navigate|go\s+to|switch\s+to|open|show|view|lens|drawer|observatory|3d\s+brain|brain\s+ui|context\s+deck|history\s+drawer|settings\s+overlay)\b",
            re.I,
        ),
        ("navigate_iris_ui",),
    ),
    (
        re.compile(r"\b(?:email|emails|gmail|inbox|mail|unread|draft|send\s+mail)\b", re.I),
        ("list_unread_emails", "search_emails", "get_email_details", "create_email_draft", "send_email"),
    ),
    (
        re.compile(r"\b(?:drive|google\s+drive|gdoc|google\s+doc|notebooklm|upload)\b", re.I),
        ("list_google_drive_files", "search_google_drive", "read_google_drive_file", "upload_to_google_drive"),
    ),
    (
        re.compile(r"\b(?:laptop|terminal|powershell|cmd|command|desktop|folder|directory|open|launch|vscode|antigravity|agy|screen|window|click|type)\b", re.I),
        (
            "run_laptop_terminal_command",
            "list_laptop_files",
            "read_laptop_file",
            "write_laptop_file",
            "search_laptop_files",
            "launch_laptop_app",
        ),
    ),
    (
        re.compile(r"\b(?:schedule|calendar|time\s*block|meeting|recurring|book|slot|focus|remind|reminder|reminders|alarm|snooze)\b", re.I),
        (
            "manage_reminders",
            "create_time_block",
            "update_time_block",
            "delete_time_block",
            "get_recurring_schedules",
            "create_recurring_schedule",
            "update_recurring_schedule",
        ),
    ),
    (
        re.compile(
            r"(?:https?://|\b(?:search|web|google|lookup|look\s+up|latest|news|docs?|documentation|article|url|website|browse|read\s+url|github\.com|instagram\.com|youtube\.com|youtu\.be|reel|save\s+link|ingest)\b)",
            re.I,
        ),
        ("web_research", "ingest_link"),
    ),
    (
        re.compile(r"\b(?:finance|finances|expense|expenses|spend|spending|transaction|transactions|budget|bill|bills|salary|income|savings|bank|statement|money|inr|rupee)\b", re.I),
        ("log_transaction", "log_transactions", "get_finances", "create_budget", "create_bill", "get_savings_goals"),
    ),
    (
        re.compile(
            r"\b(?:habit|habits|streak|routine|routines|gym|workout|workouts|exercise|exercises|yoga|fitness|lift|lifting|bench|squat|deadlift|muscle|muscles|fatigue|deload|progression|body\s*weight|bodyweight|plank|cardio|mobility|sets?|reps?)\b",
            re.I,
        ),
        (
            "get_habits",
            "log_habit",
            "get_workouts",
            "get_fitness_today",
            "quick_log_workout",
            "get_fitness_analytics",
            "manage_fitness_routine",
            "log_body_weight",
        ),
    ),
    (
        re.compile(r"\b(?:diary|journal|note|notes|idea|ideas|reflection|vault)\b", re.I),
        ("create_diary_entry", "read_diary_entries", "get_diary_entry", "update_diary_entry", "delete_diary_entry", "vault_note"),
    ),
    (
        re.compile(r"\b(?:code|coding|repo|repository|git|branch|pr|bug|refactor|handoff|clipboard|secret|approve)\b", re.I),
        (
            "ingest_clipboard_handoff",
            "approve_secret_share",
            "run_laptop_terminal_command",
            "read_laptop_file",
            "write_laptop_file",
            "search_laptop_files",
        ),
    ),
    (
        re.compile(r"\b(?:project|projects|goal|goals|outreach|lead|leads|crm|delete|bulk|complete\s+all)\b", re.I),
        ("create_goal", "update_goal", "complete_tasks", "delete_tasks", "delete_task", "get_outreach_status", "log_outreach"),
    ),
    (
        re.compile(r"\b(?:slack|notification|notifications|phone|mobile|device|mesh|coworker)\b", re.I),
        ("get_notifications", "list_slack_channels", "read_slack_messages"),
    ),
)


class ToolRegistry:
    """Registry maintaining available tools for the IRIS Agent."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def list_specs(self) -> list[dict[str, Any]]:
        return [tool.to_spec() for tool in self._tools.values()]

    def list_tools(self) -> list[Tool]:
        return list(self._tools.values())

    def list_tool_definitions(self) -> list[ToolDefinition]:
        return [tool.to_tool_definition() for tool in self._tools.values()]

    def select_tools_for_intent(
        self,
        user_message: str = "",
        *,
        max_tools: int = 25,
    ) -> list[Tool]:
        """Return an intent-scoped subset of tools capped at ``max_tools`` for LLM turns.

        Retires redundant legacy KG v1 / ``ai_memories`` schemas from default LLM exposure
        while keeping ``self.execute(...)`` 100% backward-compatible. Small custom registries
        (e.g. unit-test registries with <= ``max_tools`` tools) expose all non-legacy tools.
        """
        cap = max(1, int(max_tools))
        non_legacy = [t for name, t in self._tools.items() if name not in _LEGACY_HIDDEN_LLM_TOOLS]
        if len(non_legacy) <= cap:
            return non_legacy

        selected: list[Tool] = []
        seen: set[str] = set()

        def _add(name: str) -> None:
            if len(selected) >= cap or name in seen or name in _LEGACY_HIDDEN_LLM_TOOLS:
                return
            t = self._tools.get(name)
            if t is not None:
                selected.append(t)
                seen.add(name)

        # 1. Core tools always available
        for cname in _CORE_LLM_TOOL_NAMES:
            _add(cname)

        # 2. Domain-specific toolpacks matched by user intent
        msg = (user_message or "").strip()
        if msg:
            for pattern, pack_names in _DOMAIN_TOOLPACKS:
                if pattern.search(msg):
                    for pname in pack_names:
                        _add(pname)
                        if len(selected) >= cap:
                            break
                if len(selected) >= cap:
                    break

        return selected[:cap]

    def get_schemas_for_intent(
        self,
        user_message: str = "",
        *,
        max_tools: int = 25,
    ) -> list[dict[str, Any]]:
        """Return compact tool specs scoped to ``user_message`` (capped at ``max_tools``)."""
        return [t.to_spec() for t in self.select_tools_for_intent(user_message, max_tools=max_tools)]

    def get_tool_definitions_for_intent(
        self,
        user_message: str = "",
        *,
        max_tools: int = 25,
    ) -> list[ToolDefinition]:
        """Return native ToolDefinitions scoped to ``user_message`` (capped at ``max_tools``)."""
        return [
            t.to_tool_definition()
            for t in self.select_tools_for_intent(user_message, max_tools=max_tools)
        ]

    def is_mutating(self, name: str) -> bool:
        tool = self.get(name)
        return bool(tool and tool.mutates_state)

    async def execute(
        self,
        name: str,
        db: Session,
        user: User,
        parameters: dict[str, Any] | None = None,
        *,
        emit_event: bool = True,
    ) -> ToolResult:
        tool = self.get(name)
        if not tool:
            return ToolResult(
                tool_name=name,
                success=False,
                error=f"Tool '{name}' is not registered in the system.",
                summary=f"Attempted to call unrecognized tool '{name}'.",
            )
        params_model = getattr(tool, "params_model", None)
        if getattr(tool, "parameters_schema", None) is None and params_model is not None:
            try:
                validated = params_model.model_validate(parameters or {})
                result = await tool.run(db, user, validated)
            except Exception as exc:
                result = ToolResult(
                    tool_name=name,
                    success=False,
                    error=f"Tool execution failed: {type(exc).__name__}: {exc}",
                    summary=f"Failed to execute {name}.",
                )
        else:
            result = await tool.execute(db, user, **(parameters or {}))
        try:
            from app.core.egress_safety import egress_redact

            if result.summary:
                result.summary = egress_redact(result.summary)
            if result.error:
                result.error = egress_redact(result.error)
            if result.data is not None:
                result.data = egress_redact(result.data)
        except Exception:
            pass
        if emit_event and result.success and tool.mutates_state:
            try:
                from app.services.event_bus import domains_for_tool, emit_state_changed

                affected = domains_for_tool(name)
                if affected:
                    emit_state_changed(
                        affected,
                        source="text_chat",
                        summary=str(result.summary or name)[:200],
                    )
            except Exception:
                pass
        return result


def create_default_registry() -> ToolRegistry:
    """Create and populate registry with all default IRIS tools."""
    registry = ToolRegistry()

    # Awareness (situation + personal model)
    registry.register(GetSituationTool())
    registry.register(GetPersonalProfileTool())
    registry.register(GetCompletedTasksTool())
    registry.register(SearchConversationsTool())
    registry.register(GetConversationTool())

    # Tasks
    registry.register(GetTodayTasksTool())
    registry.register(GetTasksTool())
    registry.register(GetTaskTool())
    registry.register(CreateTaskTool())
    registry.register(UpdateTaskTool())
    registry.register(CompleteTaskTool())
    registry.register(DeleteTaskTool())
    registry.register(CompleteTasksTool())
    registry.register(DeleteTasksTool())

    # Goals
    registry.register(GetGoalsTool())
    registry.register(CreateGoalTool())
    registry.register(UpdateGoalTool())

    # Schedule
    registry.register(GetScheduleTool())
    registry.register(CreateTimeBlockTool())
    registry.register(UpdateTimeBlockTool())
    registry.register(DeleteTimeBlockTool())
    registry.register(GetRecurringSchedulesTool())
    registry.register(CreateRecurringScheduleTool())
    registry.register(UpdateRecurringScheduleTool())

    # Startup
    registry.register(GetStartupStatusTool())
    registry.register(GetOutreachStatusTool())
    registry.register(LogOutreachTool())

    # Intelligence
    registry.register(GetTodayStateTool())
    registry.register(GetCurrentStateTool())
    registry.register(GetAttentionItemsTool())
    registry.register(GetDecisionRecommendationTool())
    registry.register(GetCurrentRecommendationTool())
    registry.register(GetDecisionHistoryTool())
    registry.register(RecordDecisionFeedbackTool())

    # Memory
    registry.register(SaveMemoryTool())
    registry.register(SearchMemoryTool())
    registry.register(ForgetMemoryTool())
    registry.register(ListMemoriesTool())

    # Everything else the app can change (projects, CRM, focus, profile, ...)
    for tool in action_tools():
        registry.register(tool)

    # Money: transactions, budgets, bills, savings goals
    for tool in finance_tools():
        registry.register(tool)

    # Daily routines (gym, yoga...) with tick-offs and streaks
    for tool in habit_tools():
        registry.register(tool)

    # Gym workout plans
    for tool in workout_tools():
        registry.register(tool)

    # Multi-account Gmail (personal, work/college)
    for tool in email_tools():
        registry.register(tool)

    # Autonomous Antigravity Coding
    for tool in coding_tools():
        registry.register(tool)

    # Google Drive document retrieval & uploads
    for tool in drive_tools():
        registry.register(tool)

    # IRIS Mesh Continuity Ecosystem
    for tool in mesh_tools():
        registry.register(tool)

    # Desktop CLI & Execution Ecosystem
    for tool in desktop_tools():
        registry.register(tool)

    # Windows Real-Time Computer Control & GUI Automation
    for tool in computer_tools():
        registry.register(tool)

    # Universal Device Intelligence & Execution
    from app.devices.tools import device_tools
    for tool in device_tools():
        registry.register(tool)

    # Diary & Notes notebook
    for tool in diary_tools():
        registry.register(tool)

    # Durable knowledge retrieval and explicit capture
    for tool in knowledge_tools():
        registry.register(tool)

    # IRIS Brain Tier-2 approval & clipboard handoff tools
    from app.agent.tools.brain import brain_tools

    for tool in brain_tools():
        registry.register(tool)

    # Slack workspace integrations (for Workspace coworker)
    for tool in slack_tools():
        registry.register(tool)

    # Notification ingestion & listener status (for Notification coworker)
    for tool in notification_tools():
        registry.register(tool)

    # Wave 3B External World Connectors (web research, reminders, content intake)
    from app.agent.tools.connectors import connector_tools

    for tool in connector_tools():
        registry.register(tool)

    # Unified Interface Pass 2 Self-Navigation (`navigate_iris_ui`)
    from app.agent.tools.navigation import navigation_tools

    for tool in navigation_tools():
        registry.register(tool)

    return registry


def create_orchestrator_registry() -> ToolRegistry:
    """Create comprehensive registry for IRIS Core, enabling full multi-domain autonomy."""
    registry = create_default_registry()
    from app.agent.tools.coworkers import coworker_orchestration_tools

    for tool in coworker_orchestration_tools():
        registry.register(tool)
    return registry


# Global default instances
default_registry = create_default_registry()
orchestrator_registry = create_orchestrator_registry()


