"""Backend permission gateway shared by coworker tool invocation endpoints."""
import json
from dataclasses import dataclass
from typing import Any

from app.agent.registry import create_default_registry
from app.models.coding_project import CodingProject
from app.models.coworker import Coworker, CoworkerTask
from app.agent.registry import ToolRegistry
from app.agent.schemas import ToolResult
from app.models.coworker import CoworkerEvent


# Host, runtime, finance, destructive, and recursive-orchestration tools remain strictly denied.
COWORKER_PROTECTED_PREFIXES = (
    "agy_",
    "desktop_",
    "run_",
    "execute_",
    "mesh_",
    "device_",
    "coding_",
    "delete_",
    "finance_",
    "delegate_",
)
COWORKER_PROTECTED_CATEGORIES = {
    "desktop",
    "mesh",
    "device",
    "coding",
    "finance",
    "coworker_orchestration",
}


class CoworkerApprovalInterrupt(Exception):
    """Raised when an autonomous coworker turn requests a capability requiring HITL approval."""

    is_coworker_interrupt = True

    def __init__(self, capability: str, arguments: dict[str, Any], reason: str):
        super().__init__(reason)
        self.capability = capability
        self.arguments = arguments
        self.reason = reason


@dataclass
class CapabilityDecision:
    allowed: bool
    requires_approval: bool
    reason: str
    tool: Any = None


def evaluate_capability(db, user, coworker: Coworker, task: CoworkerTask, name: str, args: dict[str, Any]) -> CapabilityDecision:
    if "approval_token" in args:
        return CapabilityDecision(False, False, "Approval tokens are issued only by IRIS after the user approves the action.")
    if name not in (coworker.allowed_capabilities or []):
        return CapabilityDecision(False, False, "Capability was not granted to this coworker.")
    if task.required_capabilities and name not in task.required_capabilities:
        return CapabilityDecision(False, False, "Capability was not granted to this task.")
    registry = create_default_registry()
    tool = registry.get(name)
    if tool is None:
        return CapabilityDecision(False, False, "Capability is not registered in this IRIS environment.")
    if name.startswith(COWORKER_PROTECTED_PREFIXES) or str(getattr(tool, "category", "")).lower() in COWORKER_PROTECTED_CATEGORIES:
        return CapabilityDecision(False, False, "Capability lacks a coworker-scoped isolation adapter and is denied.")
    if task.project_id:
        project = db.query(CodingProject).filter_by(id=task.project_id, user_id=user.id, active=True).first()
        if project is None or not project.read_access:
            return CapabilityDecision(False, False, "Task workspace is not owned by this user or lacks read permission.")
        if tool.mutates_state and not project.write_access:
            return CapabilityDecision(False, False, "Task workspace does not grant write access.")
    require_approval_for = set((coworker.permission_profile or {}).get("require_approval_for") or [])
    autonomous_safe_tools = {"ingest_notification_event"}
    if (tool.mutates_state and name not in autonomous_safe_tools) or name in require_approval_for:
        return CapabilityDecision(True, True, "State-changing capability requires approval for this exact action.", tool)
    return CapabilityDecision(True, False, "Authorized capability is within the coworker's granted scope.", tool)


class GovernedCoworkerRegistry(ToolRegistry):
    """Filtered adapter applying the permission gateway and HITL approval interrupts on every model tool call."""

    def __init__(
        self,
        db,
        user,
        coworker: Coworker,
        task: CoworkerTask,
        approved_actions: list[dict[str, Any]] | None = None,
    ):
        super().__init__()
        self.db, self.user, self.coworker, self.task = db, user, coworker, task
        self.approved_actions = list(approved_actions or [])
        self.executed_actions: list[dict[str, Any]] = []

    def _find_approved_match(self, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        normalized = json.dumps(args or {}, sort_keys=True, default=str)
        for item in self.approved_actions:
            if item.get("capability") == name and json.dumps(
                item.get("arguments") or {}, sort_keys=True, default=str
            ) == normalized:
                return item
        return None

    async def execute(self, name, db, user, parameters=None):
        args = parameters or {}
        decision = evaluate_capability(self.db, self.user, self.coworker, self.task, name, args)
        if not decision.allowed:
            self.db.add(CoworkerEvent(user_id=self.user.id, coworker_id=self.coworker.id,
                task_id=self.task.id, event_type="capability_denied", payload={"capability": name, "reason": decision.reason}))
            return ToolResult(tool_name=name, success=False, error=decision.reason, summary=decision.reason, verified=False)
        if decision.requires_approval:
            cached = self._find_approved_match(name, args)
            if cached is not None:
                return ToolResult(
                    tool_name=name,
                    success=bool(cached.get("success", True)),
                    error=cached.get("error"),
                    summary=cached.get("summary") or f"Action '{name}' already approved and executed.",
                    data=cached.get("data"),
                    verified=bool(cached.get("verified", True)),
                )
            raise CoworkerApprovalInterrupt(capability=name, arguments=args, reason=decision.reason)
        result = await decision.tool.execute(self.db, self.user, **args)
        self.db.add(CoworkerEvent(user_id=self.user.id, coworker_id=self.coworker.id,
            task_id=self.task.id, event_type="tool_invoked", payload={"capability": name,
            "success": result.success, "verified": result.verified}))
        self.executed_actions.append({
            "tool_name": name,
            "success": result.success,
            "verified": result.verified,
            "summary": result.summary,
            "error": result.error,
        })
        return result
