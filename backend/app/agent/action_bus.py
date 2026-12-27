"""UnifiedActionBus: Single execution layer sharing all ToolRegistry capabilities across Text and Voice.

Guarantees:
- Zero duplicated DB/service logic between Text Chat and Gemini Live Voice.
- Non-bypassable Class C/D and password-field safety enforcement (`SecurityPolicyError`).
- Automatic `egress_redact()` on all results.
- Automatic `iris_state_changed` event broadcast on state mutations.
- Concise, spoken-ready plain-text formatting (`<= 550` chars, 0 UUIDs) when `spoken_mode=True`.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.computer.security import SecurityPolicyError, assert_not_password_field
from app.core.egress_safety import egress_redact
from app.core.logging import get_logger
from app.models.user import User
from app.services.event_bus import domains_for_tool, emit_state_changed

logger = get_logger("iris.agent.action_bus")

_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_URL_RE = re.compile(r"https?://\S+")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_CODE_RE = re.compile(r"```[\s\S]*?```|`([^`]*)`")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?\b")

# Class C/D high-risk tools that MUST NEVER be bypassed via generic action_bus dispatch without approval.
_CLASS_CD_RESTRICTED_TOOLS: frozenset[str] = frozenset({
    "run_laptop_terminal_command",
    "execute_desktop_command",
    "computer_control",
    "desktop_operator_action",
    "browser_operator",
    "start_autonomous_coding",
    "write_laptop_file",
})

# Friendly (domain, action) -> (canonical_tool_name, default_injected_params)
_DOMAIN_ACTION_MAP: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {
    # Tasks
    ("tasks", "list"): ("get_tasks", {}),
    ("tasks", "get"): ("get_tasks", {}),
    ("tasks", "today"): ("get_today_tasks", {}),
    ("tasks", "get_one"): ("get_task", {}),
    ("tasks", "create"): ("create_task", {}),
    ("tasks", "add"): ("create_task", {}),
    ("tasks", "update"): ("update_task", {}),
    ("tasks", "complete"): ("complete_task", {}),
    ("tasks", "done"): ("complete_task", {}),
    ("tasks", "finish"): ("complete_task", {}),
    ("tasks", "complete_many"): ("complete_tasks", {}),
    ("tasks", "delete"): ("delete_task", {}),
    ("tasks", "remove"): ("delete_task", {}),
    ("tasks", "delete_many"): ("delete_tasks", {}),
    # Goals
    ("goals", "list"): ("get_goals", {}),
    ("goals", "get"): ("get_goals", {}),
    ("goals", "create"): ("create_goal", {}),
    ("goals", "add"): ("create_goal", {}),
    ("goals", "update"): ("update_goal", {}),
    ("goals", "delete"): ("delete_goal", {}),
    # Projects
    ("projects", "list"): ("get_projects", {}),
    ("projects", "get"): ("get_projects", {}),
    ("projects", "create"): ("create_project", {}),
    ("projects", "add"): ("create_project", {}),
    ("projects", "update"): ("update_project", {}),
    ("projects", "delete"): ("delete_project", {}),
    # Reminders
    ("reminders", "list"): ("manage_reminders", {"action": "list"}),
    ("reminders", "get"): ("manage_reminders", {"action": "list"}),
    ("reminders", "create"): ("manage_reminders", {"action": "create"}),
    ("reminders", "add"): ("manage_reminders", {"action": "create"}),
    ("reminders", "snooze"): ("manage_reminders", {"action": "snooze"}),
    ("reminders", "complete"): ("manage_reminders", {"action": "complete"}),
    ("reminders", "cancel"): ("manage_reminders", {"action": "cancel"}),
    # Schedule
    ("schedule", "list"): ("get_schedule", {}),
    ("schedule", "get"): ("get_schedule", {}),
    ("schedule", "create"): ("create_time_block", {}),
    ("schedule", "add"): ("create_time_block", {}),
    ("schedule", "create_block"): ("create_time_block", {}),
    ("schedule", "update"): ("update_time_block", {}),
    ("schedule", "update_block"): ("update_time_block", {}),
    ("schedule", "delete"): ("delete_time_block", {}),
    ("schedule", "delete_block"): ("delete_time_block", {}),
    ("schedule", "recurring_list"): ("get_recurring_schedules", {}),
    ("schedule", "get_recurring"): ("get_recurring_schedules", {}),
    ("schedule", "recurring_create"): ("create_recurring_schedule", {}),
    ("schedule", "create_recurring"): ("create_recurring_schedule", {}),
    ("schedule", "recurring_update"): ("update_recurring_schedule", {}),
    ("schedule", "update_recurring"): ("update_recurring_schedule", {}),
    ("schedule", "recurring_delete"): ("delete_recurring_schedule", {}),
    # Finance
    ("finance", "list"): ("get_finances", {}),
    ("finance", "get"): ("get_finances", {}),
    ("finance", "summary"): ("get_finances", {}),
    ("finance", "transactions"): ("get_transactions", {}),
    ("finance", "log"): ("log_transaction", {}),
    ("finance", "add"): ("log_transaction", {}),
    ("finance", "log_transaction"): ("log_transaction", {}),
    ("finance", "log_many"): ("log_transactions", {}),
    ("finance", "log_transactions"): ("log_transactions", {}),
    ("finance", "update"): ("update_transaction", {}),
    ("finance", "delete"): ("delete_transactions", {}),
    ("finance", "set_budget"): ("set_budget", {}),
    ("finance", "budget"): ("set_budget", {}),
    ("finance", "delete_budget"): ("delete_budget", {}),
    ("finance", "bills"): ("get_bills", {}),
    ("finance", "create_bill"): ("create_bill", {}),
    ("finance", "update_bill"): ("update_bill", {}),
    ("finance", "pay_bill"): ("pay_bill", {}),
    ("finance", "delete_bill"): ("delete_bill", {}),
    ("finance", "savings"): ("get_savings_goals", {}),
    ("finance", "savings_goals"): ("get_savings_goals", {}),
    ("finance", "create_savings_goal"): ("create_savings_goal", {}),
    ("finance", "add_to_savings_goal"): ("add_to_savings_goal", {}),
    # Diary
    ("diary", "create"): ("create_diary_entry", {}),
    ("diary", "add"): ("create_diary_entry", {}),
    ("diary", "list"): ("read_diary_entries", {}),
    ("diary", "read"): ("read_diary_entries", {}),
    ("diary", "get"): ("get_diary_entry", {}),
    ("diary", "update"): ("update_diary_entry", {}),
    ("diary", "delete"): ("delete_diary_entry", {}),
    ("diary", "vault_note"): ("vault_note", {}),
    ("diary", "note"): ("vault_note", {}),
    # Habits / Routines
    ("habits", "list"): ("get_routines", {}),
    ("habits", "get"): ("get_routines", {}),
    ("habits", "create"): ("create_routine", {}),
    ("habits", "add"): ("create_routine", {}),
    ("habits", "update"): ("update_routine", {}),
    ("habits", "delete"): ("delete_routine", {}),
    ("habits", "check"): ("check_routine", {}),
    ("habits", "log"): ("check_routine", {}),
    ("habits", "complete"): ("check_routine", {}),
    # Workouts & Fitness v2
    ("workouts", "list"): ("get_workouts", {}),
    ("workouts", "get"): ("get_workouts", {}),
    ("workouts", "save"): ("save_workout", {}),
    ("workouts", "create"): ("save_workout", {}),
    ("workouts", "log"): ("quick_log_workout", {}),
    ("workouts", "quick_log"): ("quick_log_workout", {}),
    ("workouts", "today"): ("get_fitness_today", {}),
    ("workouts", "analytics"): ("get_fitness_analytics", {}),
    ("workouts", "muscle_map"): ("get_fitness_analytics", {}),
    ("workouts", "routines"): ("manage_fitness_routine", {"action": "list"}),
    ("workouts", "create_routine"): ("manage_fitness_routine", {"action": "create"}),
    ("workouts", "update_routine"): ("manage_fitness_routine", {"action": "update"}),
    ("workouts", "delete_routine"): ("manage_fitness_routine", {"action": "delete"}),
    ("workouts", "body_weight"): ("log_body_weight", {}),
    ("workouts", "log_weight"): ("log_body_weight", {}),
    ("workouts", "update"): ("update_workout", {}),
    ("workouts", "delete"): ("delete_workout", {}),
    ("workouts", "check"): ("check_exercises", {}),
    ("workouts", "check_exercises"): ("check_exercises", {}),
    ("workouts", "update_exercise"): ("update_exercise", {}),
    ("fitness", "today"): ("get_fitness_today", {}),
    ("fitness", "quick_log"): ("quick_log_workout", {}),
    ("fitness", "log"): ("quick_log_workout", {}),
    ("fitness", "analytics"): ("get_fitness_analytics", {}),
    ("fitness", "muscle_map"): ("get_fitness_analytics", {}),
    ("fitness", "routines"): ("manage_fitness_routine", {"action": "list"}),
    ("fitness", "create_routine"): ("manage_fitness_routine", {"action": "create"}),
    ("fitness", "update_routine"): ("manage_fitness_routine", {"action": "update"}),
    ("fitness", "delete_routine"): ("manage_fitness_routine", {"action": "delete"}),
    ("fitness", "body_weight"): ("log_body_weight", {}),
    ("fitness", "log_weight"): ("log_body_weight", {}),
    # Gmail / Email
    ("gmail", "unread"): ("list_unread_emails", {}),
    ("gmail", "list_unread"): ("list_unread_emails", {}),
    ("gmail", "list"): ("list_unread_emails", {}),
    ("gmail", "search"): ("search_emails", {}),
    ("gmail", "get"): ("get_email_details", {}),
    ("gmail", "details"): ("get_email_details", {}),
    ("gmail", "draft"): ("create_email_draft", {}),
    ("gmail", "create_draft"): ("create_email_draft", {}),
    ("gmail", "send"): ("send_email", {}),
    ("gmail", "accounts"): ("get_email_accounts", {}),
    ("email", "unread"): ("list_unread_emails", {}),
    ("email", "list_unread"): ("list_unread_emails", {}),
    ("email", "search"): ("search_emails", {}),
    ("email", "get"): ("get_email_details", {}),
    ("email", "draft"): ("create_email_draft", {}),
    ("email", "send"): ("send_email", {}),
    ("email", "accounts"): ("get_email_accounts", {}),
    # Google Drive
    ("drive", "list"): ("list_google_drive_files", {}),
    ("drive", "search"): ("search_google_drive", {}),
    ("drive", "read"): ("read_google_drive_file", {}),
    ("drive", "upload"): ("upload_to_google_drive", {}),
    # Brain v2
    ("brain", "query"): ("query_brain", {}),
    ("brain", "search"): ("query_brain", {}),
    ("brain", "curate"): ("curate_knowledge", {}),
    ("brain", "update"): ("curate_knowledge", {"action": "update"}),
    ("brain", "set_status"): ("curate_knowledge", {"action": "set_status"}),
    ("brain", "merge"): ("curate_knowledge", {"action": "merge"}),
    ("brain", "preview_archive"): ("curate_knowledge", {"action": "preview_archive"}),
    ("brain", "approve_secret"): ("approve_secret_share", {}),
    ("brain", "clipboard_handoff"): ("ingest_clipboard_handoff", {}),
    # Web Research & Content Intake
    ("web", "search"): ("web_research", {"mode": "search"}),
    ("web", "read_url"): ("web_research", {"mode": "read_url"}),
    ("web", "read"): ("web_research", {"mode": "read_url"}),
    ("web", "ingest_link"): ("ingest_link", {}),
    ("web", "ingest"): ("ingest_link", {}),
    # UI Self-Navigation
    ("ui", "navigate"): ("navigate_iris_ui", {}),
    ("ui", "open"): ("navigate_iris_ui", {}),
    ("ui", "show"): ("navigate_iris_ui", {}),
    ("ui", "go"): ("navigate_iris_ui", {}),
    ("navigation", "navigate"): ("navigate_iris_ui", {}),
    # Safe Device/Mesh actions
    ("device", "launch_app"): ("launch_laptop_app", {}),
    ("device", "battery"): ("get_device_battery", {}),
    ("device", "mesh_status"): ("get_device_mesh_status", {}),
    ("device", "ring_phone"): ("ring_my_phone", {}),
    ("device", "lock"): ("lock_workstation", {}),
    # Startup & Focus
    ("startup", "status"): ("get_startup_status", {}),
    ("startup", "outreach"): ("get_outreach_status", {}),
    ("startup", "log_outreach"): ("log_outreach", {}),
    ("startup", "leads"): ("get_leads", {}),
    ("startup", "create_lead"): ("create_lead", {}),
    ("startup", "experiments"): ("get_experiments", {}),
    ("startup", "create_experiment"): ("create_experiment", {}),
    ("focus", "start"): ("start_focus", {}),
    ("focus", "finish"): ("finish_focus", {}),
}


def format_spoken_output(payload: Any, *, max_chars: int = 550) -> str:
    """Format any action result into concise, spoken-ready plain text scrubbed of secrets & UUIDs."""
    if payload is None:
        return "Done."

    def _flatten(obj: Any) -> str:
        if isinstance(obj, str):
            return obj
        if isinstance(obj, (int, float, bool)):
            return str(obj)
        if isinstance(obj, list):
            parts = [_flatten(item) for item in obj[:5]]
            return "; ".join(p for p in parts if p)
        if isinstance(obj, dict):
            for key in ("spoken_summary", "summary", "message", "confirmation", "result", "error"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            pairs = []
            for k, v in obj.items():
                if k in {"id", "uuid", "task_id", "reminder_id", "episode_id", "handoff_id", "canonical_key", "url"}:
                    continue
                if v is None or v == "" or v == [] or v == {}:
                    continue
                flat_v = _flatten(v)
                if flat_v:
                    pairs.append(f"{k.replace('_', ' ')}: {flat_v}")
            return "; ".join(pairs[:6]) if pairs else "Done."
        return str(obj)

    text = _flatten(payload)
    text = _MD_CODE_RE.sub(lambda m: m.group(1) or " ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _URL_RE.sub("", text)
    text = _UUID_RE.sub("", text)
    text = _ISO_TS_RE.sub(r"\1", text)
    text = re.sub(r"[{}[\]*_~#`<>|]", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ;,")

    try:
        from app.mcp.policy import ContextPolicyEngine

        scrubbed, _ = ContextPolicyEngine().scrub_outbound_payload(text)
        text = str(scrubbed).strip()
    except Exception:
        pass

    text = str(egress_redact(text)).strip()
    if not text:
        return "Done."
    if len(text) <= max_chars:
        return text
    cut = text[: max(1, max_chars - 1)].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}." if cut else text[:max_chars]


@dataclass
class ActionBusResult:
    ok: bool
    tool_name: str
    domain: str
    action: str
    summary: str
    spoken_text: str
    data: Any = None
    error: str | None = None
    mutated: bool = False
    domains_affected: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tool_name": self.tool_name,
            "domain": self.domain,
            "action": self.action,
            "summary": self.summary,
            "spoken_text": self.spoken_text,
            "data": self.data,
            "error": self.error,
            "mutated": self.mutated,
            "domains_affected": list(self.domains_affected),
        }


class UnifiedActionBus:
    """Shared execution bus routing Voice and Text actions through `ToolRegistry`."""

    def __init__(self, registry: Any | None = None) -> None:
        self._registry = registry

    def _get_registry(self) -> Any:
        if self._registry is not None:
            return self._registry
        from app.agent.registry import default_registry

        return default_registry

    @staticmethod
    def parse_params(params: dict[str, Any] | str | None) -> dict[str, Any]:
        if params is None:
            return {}
        if isinstance(params, dict):
            return dict(params)
        if isinstance(params, str):
            raw = params.strip()
            if not raw:
                return {}
            try:
                parsed = json.loads(raw)
                return dict(parsed) if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}

    def resolve_tool(
        self,
        *,
        domain: str = "",
        action: str = "",
        tool_name: str = "",
        params: dict[str, Any] | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Resolve friendly `(domain, action)` or direct `tool_name` to a canonical ToolRegistry name."""
        merged = dict(params or {})
        dom = (domain or "").strip().lower()
        act = (action or "").strip().lower()
        direct = (tool_name or "").strip()

        registry = self._get_registry()

        if direct and registry.get(direct) is not None:
            return direct, merged

        mapped = _DOMAIN_ACTION_MAP.get((dom, act))
        if mapped is not None:
            resolved_name, defaults = mapped
            for k, v in defaults.items():
                merged.setdefault(k, v)
            return resolved_name, merged

        # Allow direct registered tool name in `action` when unambiguous
        if act and registry.get(act) is not None:
            return act, merged

        return None, merged

    @staticmethod
    def _enforce_safety_guardrails(tool_name: str, params: dict[str, Any]) -> None:
        """Enforce non-bypassable Class C/D and password-field safety policies."""
        if tool_name in _CLASS_CD_RESTRICTED_TOOLS:
            approval_token = str(params.get("approval_token") or "").strip()
            if not approval_token:
                raise SecurityPolicyError(
                    f"Tool '{tool_name}' requires Class C/D approval and cannot be bypassed via UnifiedActionBus."
                )

        # Enforce password-field refusal whenever UI/typing/target parameters are present
        for key in ("target", "selector", "label", "field", "control_type", "element"):
            val = params.get(key)
            if isinstance(val, dict):
                assert_not_password_field(element=val, operation=f"execute {tool_name}")
            elif isinstance(val, str) and val.strip():
                assert_not_password_field(
                    element={
                        "name": val,
                        "control_type": str(params.get("control_type") or ""),
                        "is_password": bool(params.get("is_password", False)),
                    },
                    selector=val,
                    operation=f"execute {tool_name}",
                )

    async def execute(
        self,
        *,
        user: User,
        domain: str = "",
        action: str = "",
        tool_name: str = "",
        params: dict[str, Any] | str | None = None,
        db: Session | None = None,
        db_factory: Callable[[], Session] | None = None,
        source: str = "voice_live",
        conversation_id: int | None = None,
        spoken_mode: bool = False,
    ) -> ActionBusResult:
        """Execute a tool through ToolRegistry with safety, redaction, and live UI event sync."""
        parsed_params = self.parse_params(params)
        resolved_name, merged_params = self.resolve_tool(
            domain=domain,
            action=action,
            tool_name=tool_name,
            params=parsed_params,
        )
        if not resolved_name:
            err = f"Unknown IRIS action ({domain or 'direct'}.{action or tool_name})."
            safe_err = str(egress_redact(err))
            return ActionBusResult(
                ok=False,
                tool_name=tool_name or action or "",
                domain=domain,
                action=action,
                summary=safe_err,
                spoken_text=format_spoken_output(safe_err),
                error=safe_err,
            )

        # Never bypass Class C/D safety policies or password-field refusal
        self._enforce_safety_guardrails(resolved_name, merged_params)

        if resolved_name == "navigate_iris_ui":
            merged_params.setdefault("source", source)
        elif resolved_name in {"create_goal", "create_project"}:
            if "name" not in merged_params and "title" in merged_params:
                merged_params["name"] = merged_params.pop("title")

        registry = self._get_registry()
        tool = registry.get(resolved_name)
        if tool is None:
            err = f"Tool '{resolved_name}' is not registered."
            return ActionBusResult(
                ok=False,
                tool_name=resolved_name,
                domain=domain,
                action=action,
                summary=err,
                spoken_text=format_spoken_output(err),
                error=err,
            )

        async def _run_with_session(session: Session):
            return await registry.execute(
                resolved_name,
                session,
                user,
                merged_params,
                emit_event=False,
            )

        if db is not None:
            tool_result = await _run_with_session(db)
        elif db_factory is not None:
            def _run_sync_in_thread():
                with db_factory() as thread_db:
                    return asyncio.run(_run_with_session(thread_db))

            tool_result = await asyncio.to_thread(_run_sync_in_thread)
        else:
            raise ValueError("UnifiedActionBus.execute requires either `db` or `db_factory`.")

        # Scrub every output field via Security Pass 1 egress_redact()
        safe_summary = str(egress_redact(tool_result.summary or ("Done." if tool_result.success else "Action failed.")))
        safe_error = str(egress_redact(tool_result.error)) if tool_result.error else None
        safe_data = egress_redact(tool_result.data) if tool_result.data is not None else None

        affected: list[str] = []
        mutated = bool(tool_result.success and tool.mutates_state)
        if mutated:
            affected = domains_for_tool(resolved_name)
            if resolved_name in {"quick_log_workout", "manage_fitness_routine", "log_body_weight"} or domain.strip().lower() in {"workouts", "fitness"}:
                for extra in ("workouts", "fitness"):
                    if extra not in affected:
                        affected.append(extra)
            if not affected and domain:
                affected = [domain.strip().lower()]
            if affected:
                emit_state_changed(
                    affected,
                    source=source,
                    conversation_id=conversation_id,
                    summary=safe_summary[:200],
                )

        spoken_source: Any = safe_summary
        if not tool_result.success and safe_error:
            spoken_source = safe_error
        elif spoken_mode and isinstance(safe_data, dict) and safe_data.get("spoken_summary"):
            spoken_source = safe_data["spoken_summary"]

        spoken_text = format_spoken_output(spoken_source, max_chars=550)

        return ActionBusResult(
            ok=bool(tool_result.success),
            tool_name=resolved_name,
            domain=domain or (affected[0] if affected else ""),
            action=action or resolved_name,
            summary=safe_summary,
            spoken_text=spoken_text,
            data=safe_data,
            error=safe_error,
            mutated=mutated,
            domains_affected=affected,
        )


default_action_bus = UnifiedActionBus()
