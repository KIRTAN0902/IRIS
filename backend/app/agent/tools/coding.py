"""Reviewed Autonomous Coding Tools for the IRIS Agent.

Routes coding requests through IRIS's reviewed CodingProject + CodingTaskRecord
pipeline (with isolated Git worktree metadata and mandatory human approval)
instead of the deprecated in-memory autonomous_coder_service runner.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
import uuid

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import Tool
from app.coding.contracts import TaskStatus
from app.coding.git_workspace import inspect_git_state, make_task_branch_name
from app.core.config import BASE_DIR
from app.models.coding_project import CodingProject
from app.models.coding_task import CodingTaskRecord
from app.models.user import User


class StartCodingParams(BaseModel):
    instruction: str = Field(
        ...,
        min_length=3,
        description="The programming task to execute (e.g. 'Add a test for outreach endpoint', 'Refactor auth error handling')",
    )
    workspace: str | None = Field(
        None,
        description="Registered project name, alias (e.g. 'iris'), or directory path. Defaults to the active project.",
    )
    agent_id: str = Field(
        default="antigravity-cli",
        description="Target coding adapter ('antigravity-cli' or 'codex-cli').",
    )


class GetCodingTaskParams(BaseModel):
    task_id: str = Field(..., description="The task ID returned when the coding task was created.")


def _resolve_coding_project(db: Session, user: User, workspace: str | None) -> CodingProject | None:
    """Resolve a registered CodingProject by name, alias, directory, or active default."""
    projects = (
        db.query(CodingProject)
        .filter_by(user_id=user.id, active=True)
        .order_by(CodingProject.is_active.desc(), CodingProject.last_accessed_at.desc().nullslast())
        .all()
    )
    if not projects:
        repo_root = BASE_DIR.parent
        if (repo_root / ".git").exists():
            default_proj = CodingProject(
                user_id=user.id,
                name=repo_root.name.upper(),
                directory=str(repo_root.resolve()),
                aliases=[repo_root.name.lower(), "core", "repo"],
                description=f"Local {repo_root.name} repository workspace",
                read_access=True,
                write_access=True,
                command_access=True,
                allowed_commands=["command(git)", "command(pytest)", "command(npm)"],
                is_active=True,
                active=True,
            )
            db.add(default_proj)
            db.commit()
            db.refresh(default_proj)
            projects = [default_proj]

    if not projects:
        return None

    if not workspace or not workspace.strip():
        return projects[0]

    needle = workspace.strip().casefold()
    for p in projects:
        if p.name.casefold() == needle or needle in [a.casefold() for a in (p.aliases or [])]:
            return p
        try:
            if str(Path(p.directory).resolve()).casefold() == str(Path(workspace).resolve()).casefold():
                return p
        except OSError:
            pass
    return None


def _serialize_task(task: CodingTaskRecord, project_dir: str | None = None) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "id": task.id,
        "project_id": task.project_id,
        "workspace": project_dir or (task.brief or {}).get("worktree_path") or "",
        "agent_id": task.agent_id,
        "instruction": task.instruction,
        "status": task.status,
        "approval_state": task.approval_state,
        "task_branch": (task.brief or {}).get("task_branch"),
        "result": task.result,
        "verification": task.verification,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "ended_at": task.ended_at.isoformat() if task.ended_at else None,
    }


class StartAutonomousCodingTool(Tool):
    name = "start_autonomous_coding"
    description = (
        "Draft a reviewed coding task brief for a registered project workspace in isolated Git worktree mode. "
        "Creates a task awaiting explicit user approval in Fleet / Coding Execution and returns its task ID."
    )
    parameters_schema = StartCodingParams
    read_only = False

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        instruction = kwargs["instruction"].strip()
        workspace = kwargs.get("workspace")
        agent_id = (kwargs.get("agent_id") or "antigravity-cli").strip()

        project = _resolve_coding_project(db, user, workspace)
        if project is None:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=(
                    f"No registered coding project matched '{workspace}'. "
                    "Register a workspace in Fleet / Coding Projects before drafting a coding task."
                ),
                summary=f"Could not resolve coding workspace '{workspace}'.",
            )
        if not project.read_access:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=f"Project '{project.name}' does not have read access enabled.",
                summary=f"Read access is disabled for project '{project.name}'.",
            )

        task_id = str(uuid.uuid4())
        git_info = inspect_git_state(project.directory)
        constraints = [
            "Execute strictly inside an isolated Git worktree.",
            "Never modify or push to protected branches (main, master).",
        ]
        brief: dict[str, Any] = {
            "project_id": project.id,
            "objective": instruction,
            "constraints": constraints,
            "relevant_decisions": [],
        }
        if git_info.get("is_git"):
            task_branch = make_task_branch_name(task_id, instruction)
            brief["task_branch"] = task_branch
            brief["base_commit"] = git_info.get("head_commit")
            brief["original_branch"] = git_info.get("branch")
            brief["constraints"] = [f"Dedicated task branch: {task_branch}", *constraints]

        row = CodingTaskRecord(
            id=task_id,
            user_id=user.id,
            project_id=project.id,
            agent_id=agent_id,
            instruction=instruction,
            brief=brief,
            status=TaskStatus.AWAITING_APPROVAL.value,
            approval_state="pending",
            events=[
                {"type": "task_created", "at": datetime.now(UTC).isoformat(), "source": "agent_tool"},
                {"type": "workspace_preflight", "git": git_info},
            ],
        )
        db.add(row)
        db.commit()
        db.refresh(row)

        summary = (
            f"Drafted reviewed coding task #{row.id} for '{project.name}' ({project.directory}) "
            f"awaiting approval at /api/coding/execution/tasks/{row.id}/approve."
        )
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=_serialize_task(row, project.directory),
            summary=summary,
        )


class GetCodingTaskStatusTool(Tool):
    name = "get_coding_task_status"
    description = "Check the live status, approval state, and verification output of a reviewed coding task."
    parameters_schema = GetCodingTaskParams
    read_only = True

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        task_id = kwargs["task_id"]
        task = db.query(CodingTaskRecord).filter_by(id=task_id, user_id=user.id).first()
        if not task:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=f"No coding task found with ID '{task_id}'.",
                summary=f"Task #{task_id} not found.",
            )

        project = db.query(CodingProject).filter_by(id=task.project_id, user_id=user.id).first()
        project_dir = project.directory if project else None
        summary = (
            f"Coding task #{task.id} is {task.status} (approval: {task.approval_state}). "
            f"Project: {project.name if project else task.project_id}"
        )
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=_serialize_task(task, project_dir),
            summary=summary,
        )


class ListCodingTasksTool(Tool):
    name = "list_coding_tasks"
    description = "List recent reviewed coding tasks and their approval/execution status."
    read_only = True

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        tasks = (
            db.query(CodingTaskRecord)
            .filter_by(user_id=user.id)
            .order_by(CodingTaskRecord.created_at.desc())
            .limit(10)
            .all()
        )
        project_ids = {t.project_id for t in tasks}
        projects_by_id = (
            {
                p.id: p.directory
                for p in db.query(CodingProject)
                .filter(CodingProject.user_id == user.id, CodingProject.id.in_(project_ids))
                .all()
            }
            if project_ids
            else {}
        )
        data = [_serialize_task(t, projects_by_id.get(t.project_id)) for t in tasks]
        summary = f"Found {len(tasks)} recent coding task(s)."
        return ToolResult(tool_name=self.name, success=True, data=data, summary=summary)


def coding_tools() -> list[Tool]:
    """Factory returning all reviewed coding agent tools."""
    return [
        StartAutonomousCodingTool(),
        GetCodingTaskStatusTool(),
        ListCodingTasksTool(),
    ]
