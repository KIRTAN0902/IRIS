"""Lightweight post-commit hooks bridging existing IRIS tables & chat into OntologyIngestionPipeline.

Every hook is additive, offline-safe (zero LLM calls), and wrapped so failures
never disrupt or slow down IRIS's primary request/response paths.
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.core.logging import get_logger
from app.mcp.gateway import BrainGateway
from app.mcp.ingestion import IngestEnvelope
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, _slugify
from app.models.knowledge_brain import KBNode
from app.utils.datetime import utcnow

logger = get_logger("iris.mcp.hooks")

_hook_gateway = BrainGateway(
    organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
)


def sync_task_to_brain(db: Session, task, *, event_type: str = "task_updated") -> None:  # noqa: ANN001
    """Link/update an IRIS ``tasks`` row via OntologyIngestionPipeline."""
    try:
        project_name = None
        structured_nodes: list[dict] = []
        structured_edges: list[dict] = []

        if getattr(task, "project_id", None) is not None:
            from app.models.project import Project

            proj = db.query(Project).filter(Project.id == task.project_id).first()
            if proj is not None:
                project_name = proj.name
                structured_nodes.append(
                    {
                        "temp_id": "proj",
                        "node_type": "project",
                        "title": proj.name,
                        "summary": proj.description or "",
                        "ref_table": "projects",
                        "ref_id": str(proj.id),
                        "status": (proj.status or "active").lower(),
                        "importance": 0.85,
                    }
                )

        goal_name = None
        if getattr(task, "goal_id", None) is not None:
            from app.models.goal import Goal

            g = db.query(Goal).filter(Goal.id == task.goal_id).first()
            if g is not None:
                goal_name = g.name
                structured_nodes.append(
                    {
                        "temp_id": "goal",
                        "node_type": "goal",
                        "title": g.name,
                        "summary": g.description or "",
                        "ref_table": "goals",
                        "ref_id": str(g.id),
                        "status": (g.status or "active").lower(),
                        "importance": 0.85,
                    }
                )

        raw_status = (task.status or "active").lower()
        norm_status = "pending" if raw_status in ("todo", "open") else ("completed" if raw_status == "done" else raw_status)
        prio = str(task.priority or "").upper()
        imp = {"CRITICAL": 0.95, "HIGH": 0.8, "MEDIUM": 0.6, "LOW": 0.4}.get(prio, 0.65)

        structured_nodes.append(
            {
                "temp_id": "task",
                "node_type": "task",
                "title": task.title,
                "summary": task.description or task.title,
                "ref_table": "tasks",
                "ref_id": str(task.id),
                "status": norm_status,
                "importance": imp,
                "attributes": {
                    "area": task.area,
                    "priority": task.priority,
                    "goal_id": task.goal_id,
                    "project_id": task.project_id,
                    "deadline": task.deadline.isoformat() if task.deadline else None,
                    "actual_duration": task.actual_duration,
                },
            }
        )
        if project_name:
            structured_edges.append({"source_key": "task", "target_key": "proj", "relation_type": "PART_OF"})
        if goal_name:
            structured_edges.append({"source_key": "task", "target_key": "goal", "relation_type": "ADVANCES"})
            if project_name:
                structured_edges.append({"source_key": "goal", "target_key": "proj", "relation_type": "TARGETS"})

        # Update HabitPattern on task completion
        if event_type == "task_completed" or norm_status == "completed":
            hour = utcnow().hour
            window = (
                "morning" if 5 <= hour < 12 else
                "afternoon" if 12 <= hour < 17 else
                "evening" if 17 <= hour < 22 else
                "night"
            )
            habit_key = f"habit_pattern:task-completion-{_slugify(str(project_name or 'general'))}"
            existing_habit = db.query(KBNode).filter(KBNode.canonical_key == habit_key).first()
            prev_attrs = json.loads(existing_habit.attributes_json or "{}") if existing_habit else {}
            count = int(prev_attrs.get("completion_count", 0)) + 1
            windows = dict(prev_attrs.get("time_windows", {}))
            windows[window] = int(windows.get(window, 0)) + 1
            peak_window = max(windows.items(), key=lambda kv: kv[1])[0]
            structured_nodes.append(
                {
                    "temp_id": "habit",
                    "node_type": "habit_pattern",
                    "canonical_key": habit_key,
                    "title": f"Task completion pattern ({project_name or 'general'})",
                    "summary": f"Completed {count} task(s); most active completion window: {peak_window}.",
                    "attributes": {
                        "completion_count": count,
                        "time_windows": windows,
                        "peak_window": peak_window,
                        "last_completed_task": task.title,
                    },
                    "importance": 0.7,
                }
            )
            if project_name:
                structured_edges.append({"source_key": "habit", "target_key": "proj", "relation_type": "OBSERVED_IN"})

        with begin_immediate_write(db):
            _hook_gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="task_event",
                    source_client="iris",
                    raw_content=f"[{event_type}] {task.title}",
                    project_hint=project_name,
                    structured_nodes=structured_nodes,
                    structured_edges=structured_edges,
                    structured_meta={"event_type": event_type, "task_id": task.id},
                ),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("brain_hook_task_skipped error=%s", type(exc).__name__)
        try:
            db.rollback()
        except Exception:
            pass


def sync_goal_to_brain(db: Session, goal, *, event_type: str = "goal_updated") -> None:  # noqa: ANN001
    """Link/update an IRIS ``goals`` row via BrainGateway, anchored to a hub or self:kirtan."""
    try:
        project_hint = None
        if getattr(goal, "project_id", None) is not None:
            from app.models.project import Project

            proj = db.query(Project).filter(Project.id == goal.project_id).first()
            if proj is not None:
                project_hint = proj.name

        with begin_immediate_write(db):
            _hook_gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="goal_event",
                    source_client="iris",
                    raw_content=f"[{event_type}] {goal.name}",
                    project_hint=project_hint,
                    structured_nodes=[
                        {
                            "temp_id": "goal",
                            "node_type": "goal",
                            "title": goal.name,
                            "summary": goal.description or goal.name,
                            "ref_table": "goals",
                            "ref_id": str(goal.id),
                            "status": (goal.status or "active").lower(),
                            "importance": 0.85,
                            "attributes": {
                                "area": goal.area,
                                "target_value": goal.target_value,
                                "current_value": goal.current_value,
                                "unit": goal.unit,
                                "deadline": goal.deadline.isoformat() if goal.deadline else None,
                            },
                        }
                    ],
                    structured_meta={"event_type": event_type, "goal_id": goal.id},
                ),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("brain_hook_goal_skipped error=%s", type(exc).__name__)
        try:
            db.rollback()
        except Exception:
            pass


def sync_project_to_brain(db: Session, project) -> None:  # noqa: ANN001
    """Link/update an IRIS ``projects`` row via BrainGateway."""
    try:
        with begin_immediate_write(db):
            _hook_gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="project_event",
                    source_client="iris",
                    raw_content=f"[project_sync] {project.name}",
                    structured_nodes=[
                        {
                            "node_type": "project",
                            "title": project.name,
                            "summary": project.description or "",
                            "ref_table": "projects",
                            "ref_id": str(project.id),
                            "status": (project.status or "active").lower(),
                            "importance": 0.85,
                            "attributes": {
                                "area": project.area,
                                "deadline": project.deadline.isoformat() if project.deadline else None,
                            },
                        }
                    ],
                    structured_meta={"project_id": project.id},
                    record_episode=False,
                ),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("brain_hook_project_skipped error=%s", type(exc).__name__)
        try:
            db.rollback()
        except Exception:
            pass


def sync_interaction_to_brain(
    db: Session,
    text_content: str,
    *,
    source_type: str = "iris_chat",
    source_client: str | None = None,
    project_hint: str | None = None,
) -> None:
    """Capture an IRIS chat or voice turn verbatim via BrainGateway."""
    if not (text_content or "").strip():
        return
    try:
        with begin_immediate_write(db):
            _hook_gateway.ingest(
                db,
                IngestEnvelope(
                    source_type=source_type,
                    source_client=source_client or source_type,
                    raw_content=text_content,
                    project_hint=project_hint,
                ),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("brain_hook_interaction_skipped error=%s", type(exc).__name__)
        try:
            db.rollback()
        except Exception:
            pass
