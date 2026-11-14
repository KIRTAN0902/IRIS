"""IRIS Core orchestration tools for delegating to and monitoring persistent Fleet coworkers.

Registered ONLY in ``create_orchestrator_registry()`` for IRIS Core so coworkers
remain bounded and cannot recursively delegate work back through the supervisor.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import RiskLevel, Tool
from app.models.coworker import Coworker, CoworkerApproval, CoworkerEvent, CoworkerTask
from app.models.user import User


class GetCoworkerFleetStatusTool(Tool):
    name = "get_coworker_fleet_status"
    description = (
        "Inspect live availability and active task status of IRIS's specialized Fleet coworkers "
        "(Developer, Workspace, Notification, Scribe). IRIS Core is never listed in Fleet."
    )
    read_only = True
    risk_level = RiskLevel.READ_ONLY
    category = "coworker_orchestration"

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        from app.coworkers.registry import ensure_specialized_coworkers, evaluate_coworker_availability

        coworkers = ensure_specialized_coworkers(db, user)
        rows = []
        for c in coworkers:
            slug = (c.name or "").strip().lower()
            avail = evaluate_coworker_availability(db, user, slug, c.id)
            rows.append({
                "id": c.id,
                "name": c.name,
                "role": c.role,
                "status": avail.get("status", c.status),
                "available": bool(avail.get("availability", c.availability)),
                "message": avail.get("message", ""),
                "execution_target": avail.get("execution_target"),
                "allowed_capabilities": c.allowed_capabilities or [],
            })

        lines = [
            f"- **{r['name']}** ({r['role']}): status=`{r['status']}`, available={r['available']} — {r['message']}"
            for r in rows
        ]
        return ToolResult(
            tool_name=self.name,
            success=True,
            data={"coworkers": rows, "count": len(rows)},
            summary="Specialized Fleet Status:\n" + "\n".join(lines),
        )


class DelegateCoworkerTaskParams(BaseModel):
    coworker_name: str = Field(
        ...,
        description="Target specialized coworker name or role: Developer, Workspace, Notification, or Scribe.",
    )
    instruction: str = Field(
        ...,
        min_length=3,
        max_length=12000,
        description="Clear, complete task instruction for the coworker.",
    )
    objectives: list[str] = Field(
        default_factory=list,
        description="Optional concrete sub-objectives for the coworker to complete.",
    )
    acceptance_criteria: list[str] = Field(
        default_factory=list,
        description="Optional verifiable criteria for task completion.",
    )
    wait_for_completion: bool = Field(
        default=True,
        description="When True, execute and return the coworker's verified outcome or HITL approval state.",
    )


class DelegateCoworkerTaskTool(Tool):
    name = "delegate_to_coworker"
    description = (
        "Delegate a specialized domain task from IRIS Core to a persistent Fleet coworker "
        "(Developer, Workspace, Notification, or Scribe). Checks live availability before "
        "dispatching, persists CoworkerTask/CoworkerSession records, respects HITL approvals, "
        "and returns verified coworker outcomes back to IRIS Core."
    )
    parameters_schema = DelegateCoworkerTaskParams
    read_only = False
    risk_level = RiskLevel.ORDINARY_WRITE
    category = "coworker_orchestration"

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        from app.coworkers.execution import run_coworker_task
        from app.coworkers.registry import ensure_specialized_coworkers, evaluate_coworker_availability

        target_raw = (kwargs["coworker_name"] or "").strip().lower()
        if "iris core" in target_raw or "bubba" in target_raw:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Invalid delegation target: IRIS Core and BUBBA cannot be invoked as Fleet coworkers.",
                summary="Rejected invalid delegation target; choose Developer, Workspace, Notification, or Scribe.",
            )

        coworkers = ensure_specialized_coworkers(db, user)
        chosen: Coworker | None = None
        for c in coworkers:
            c_name = (c.name or "").strip().lower()
            c_role = (c.role or "").strip().lower()
            if target_raw == c_name or target_raw in c_name or target_raw in c_role:
                chosen = c
                break

        if not chosen:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=f"No specialized coworker matching '{kwargs['coworker_name']}'.",
                summary=f"Could not find coworker '{kwargs['coworker_name']}' in Fleet.",
            )

        slug = (chosen.name or "").strip().lower()
        avail = evaluate_coworker_availability(db, user, slug, chosen.id)
        if avail.get("status") in {"unavailable", "needs_setup"} and not avail.get("availability", True):
            msg = avail.get("message") or f"{chosen.name} is currently {avail.get('status')}."
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=msg,
                data={"coworker_id": chosen.id, "coworker_name": chosen.name, "availability": avail},
                summary=f"Cannot delegate to {chosen.name}: {msg}",
            )

        task_id = str(uuid4())
        task = CoworkerTask(
            id=task_id,
            user_id=user.id,
            coworker_id=chosen.id,
            instruction=kwargs["instruction"],
            objectives=list(kwargs.get("objectives") or [kwargs["instruction"]]),
            acceptance_criteria=list(kwargs.get("acceptance_criteria") or []),
            required_capabilities=list(chosen.allowed_capabilities or []),
            dependencies=[],
            permission_scope={
                "delegated_by": "iris_core",
                "auto_run": True,
                "conversational_auto_execute": True,
                "workspace_id": chosen.workspace_id,
            },
            remote_workspace_id=chosen.workspace_id if slug == "developer" else None,
            project_id=chosen.project_id,
            status="queued",
        )
        db.add(task)
        db.flush()
        db.add(
            CoworkerEvent(
                user_id=user.id,
                coworker_id=chosen.id,
                task_id=task.id,
                event_type="task_assigned",
                payload={"delegated_by": "iris_core", "instruction": task.instruction[:200]},
            )
        )
        db.commit()

        if not kwargs.get("wait_for_completion", True):
            return ToolResult(
                tool_name=self.name,
                success=True,
                verified=False,
                data={"task_id": task.id, "coworker_id": chosen.id, "coworker_name": chosen.name, "status": "queued"},
                summary=f"Queued persistent task `{task.id}` for coworker **{chosen.name}**.",
            )

        await run_coworker_task(task.id, user.id)
        db.expire_all()
        refreshed = db.query(CoworkerTask).filter_by(id=task.id, user_id=user.id).first()
        if not refreshed:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Delegated coworker task disappeared after execution.",
                summary=f"Failed to read delegated task `{task.id}` outcome.",
            )

        pending_approvals = [
            {
                "id": a.id,
                "capability": a.capability,
                "action": a.action,
                "reason": a.reason,
                "status": a.status,
            }
            for a in db.query(CoworkerApproval).filter_by(task_id=refreshed.id, status="pending").all()
        ]
        verification = refreshed.verification or {}
        is_verified = bool(verification.get("independently_verified"))
        payload = {
            "task_id": refreshed.id,
            "coworker_id": chosen.id,
            "coworker_name": chosen.name,
            "status": refreshed.status,
            "output": refreshed.output,
            "error": refreshed.error,
            "result": refreshed.result,
            "verification": verification,
            "pending_approvals": pending_approvals,
        }

        if refreshed.status in {"failed", "interrupted", "cancelled"}:
            return ToolResult(
                tool_name=self.name,
                success=False,
                verified=False,
                error=refreshed.error or f"Coworker task ended with status '{refreshed.status}'.",
                data=payload,
                summary=f"**{chosen.name}** task `{refreshed.id}` {refreshed.status}: {refreshed.error or refreshed.output or ''}",
            )

        if refreshed.status in {"waiting_approval", "waiting_input"}:
            return ToolResult(
                tool_name=self.name,
                success=True,
                verified=False,
                data=payload,
                summary=(
                    f"**{chosen.name}** paused task `{refreshed.id}` awaiting user approval/input: "
                    f"{refreshed.output or 'Pending approval.'}"
                ),
            )

        return ToolResult(
            tool_name=self.name,
            success=True,
            verified=is_verified,
            data=payload,
            summary=refreshed.output or f"{chosen.name} finished task `{refreshed.id}` with status `{refreshed.status}`.",
        )


def coworker_orchestration_tools() -> list[Tool]:
    return [GetCoworkerFleetStatusTool(), DelegateCoworkerTaskTool()]
