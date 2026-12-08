"""Proactive Briefings & Handoff Nudge Engine for IRIS.

Generates compact, screen-safe morning/evening briefings (<= 2,500 chars) and
idempotent proactive nudges for unclaimed MCP handoffs and overdue tasks.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.mcp.consolidator import SleepTimeConsolidator
from app.mcp.gateway import BrainGateway
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.models.goal import Goal
from app.models.knowledge_brain import KBNode
from app.models.task import Task
from app.utils.datetime import utcnow

_CREATE_NOTIF_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS iris_proactive_notifications (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        dedup_key TEXT UNIQUE NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        acknowledged_at TEXT
    )
    """
)

MAX_BRIEFING_CHARS = 2500


def _ensure_notif_table(db: Session) -> None:
    db.execute(_CREATE_NOTIF_TABLE_SQL)


def _table_exists(db: Session, name: str) -> bool:
    return (
        db.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"), {"n": name}).fetchone()
        is not None
    )


class ProactiveBriefingService:
    """Idempotent daily briefings & proactive handoff/overdue nudge engine."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        policy: ContextPolicyEngine | None = None,
        gateway: BrainGateway | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )
        self.policy = policy or ContextPolicyEngine()
        self.gateway = gateway or BrainGateway(organizer=self.organizer, policy=self.policy)
        self.consolidator = SleepTimeConsolidator(
            organizer=self.organizer, policy=self.policy, gateway=self.gateway
        )

    def generate_briefing(
        self,
        db: Session,
        *,
        kind: str = "morning",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Generate (or return existing same-day) morning/evening briefing."""
        norm_kind = "evening" if (kind or "").strip().lower() == "evening" else "morning"
        ts = now or utcnow()
        day_str = ts.strftime("%Y-%m-%d")
        notif_kind = f"{norm_kind}_briefing"
        dedup_key = f"{norm_kind}:{day_str}"

        # Idempotency check: return existing briefing for same day+kind
        if _table_exists(db, "iris_proactive_notifications"):
            existing = db.execute(
                text(
                    "SELECT id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at "
                    "FROM iris_proactive_notifications WHERE dedup_key = :dk"
                ),
                {"dk": dedup_key},
            ).fetchone()
            if existing is not None:
                return {
                    "id": existing[0],
                    "kind": existing[1],
                    "dedup_key": existing[2],
                    "title": existing[3],
                    "body": existing[4],
                    "payload": json.loads(existing[5] or "{}"),
                    "status": existing[6],
                    "created_at": existing[7],
                    "acknowledged_at": existing[8],
                    "deduplicated": True,
                }

        # 1. Active projects via BrainGateway (omits sleeping & archived)
        brief = self.gateway.query(
            db,
            query="active projects and recent checkpoints",
            project_key=None,
            explicit_intent="project_brief",
            limit=12,
            hops=1,
            include_secrets=False,
            include_archived=False,
            include_sleeping=False,
            layer_scope="all",
        ).to_dict()
        active_projects = [
            n for n in (brief.get("nodes") or []) if n.get("node_type") == "project"
        ][:6]
        sleeping_omitted = (
            db.query(KBNode)
            .filter(KBNode.node_type == "project", KBNode.status == "sleeping")
            .count()
        )

        # Latest checkpoints (non-sleeping/archived, non-secret)
        checkpoints = (
            db.query(KBNode)
            .filter(
                KBNode.node_type == "checkpoint",
                KBNode.status.notin_(("archived", "superseded", "sleeping")),
                KBNode.sensitivity != "secret",
            )
            .order_by(KBNode.created_at.desc())
            .limit(4)
            .all()
        )

        # 2. Open & overdue tasks + active goals
        open_tasks: list[Task] = []
        overdue_tasks: list[Task] = []
        active_goals: list[Goal] = []
        try:
            all_open_tasks = (
                db.query(Task)
                .filter(Task.status.notin_(("DONE", "CANCELLED", "done", "completed", "cancelled")))
                .order_by(Task.deadline.asc())
                .limit(20)
                .all()
            )
            open_tasks = all_open_tasks[:6]
            overdue_tasks = [t for t in all_open_tasks if t.deadline is not None and t.deadline < ts][:5]
        except Exception:
            pass
        try:
            active_goals = (
                db.query(Goal)
                .filter(Goal.status.notin_(("COMPLETED", "ARCHIVED", "completed", "archived")))
                .limit(5)
                .all()
            )
        except Exception:
            pass

        # 3. Unclaimed MCP handoffs with age
        pending_handoffs = (
            db.query(KBNode)
            .filter(
                KBNode.node_type == "handoff",
                KBNode.status == "pending",
                KBNode.sensitivity != "secret",
            )
            .order_by(KBNode.created_at.asc())
            .limit(6)
            .all()
        )
        handoff_items = []
        for ho in pending_handoffs:
            ref_ts = ho.created_at or ts
            age_h = round(max(0.0, (ts - ref_ts).total_seconds() / 3600.0), 1)
            safe_t, _ = self.policy.scrub_outbound_payload(ho.title or "")
            handoff_items.append({"id": ho.id, "title": str(safe_t)[:100], "age_hours": age_h})

        # 4. Open maintenance alerts
        open_alerts = self.consolidator.list_alerts(db, status="open", limit=5)

        # Render compact markdown body (<= 2,500 chars)
        title = f"IRIS {norm_kind.title()} Briefing ({day_str})"
        lines: list[str] = [f"## {title}"]
        if active_projects:
            lines.append(
                "**Active Projects:** "
                + ", ".join(str(p.get("title") or "")[:60] for p in active_projects)
                + (f" ({sleeping_omitted} sleeping omitted)" if sleeping_omitted else "")
            )
        elif sleeping_omitted:
            lines.append(f"**Active Projects:** None ({sleeping_omitted} sleeping omitted)")

        if checkpoints:
            lines.append("**Recent Checkpoints:**")
            for cp in checkpoints[:3]:
                lines.append(f"- {cp.title[:90]}")

        if overdue_tasks:
            lines.append(f"**Overdue Tasks ({len(overdue_tasks)}):**")
            for t in overdue_tasks[:4]:
                lines.append(f"- {t.title[:90]}")
        elif open_tasks:
            lines.append(f"**Open Tasks ({len(open_tasks)}):**")
            for t in open_tasks[:4]:
                lines.append(f"- {t.title[:90]}")

        if active_goals:
            lines.append("**Active Goals:** " + ", ".join(g.name[:50] for g in active_goals[:4]))

        if handoff_items:
            lines.append(f"**Unclaimed MCP Handoffs ({len(handoff_items)}):**")
            for h in handoff_items[:4]:
                lines.append(f"- {h['title']} ({h['age_hours']}h old)")

        if open_alerts:
            lines.append(f"**Maintenance Alerts ({len(open_alerts)}):**")
            for al in open_alerts[:3]:
                lines.append(f"- [{al['kind']}] {al['summary'][:110]}")

        # 5. Today's upcoming reminders & scheduled blocks (Wave 3B)
        today_reminders: list[dict[str, Any]] = []
        today_blocks: list[dict[str, Any]] = []
        try:
            from app.services.reminders import ReminderService

            rem_summary = ReminderService(policy=self.policy).get_today_summary(db, now=ts)
            today_reminders = rem_summary.get("reminders") or []
            today_blocks = rem_summary.get("scheduled_blocks") or []
        except Exception:
            pass

        if today_reminders:
            lines.append(f"**Upcoming Reminders ({len(today_reminders)}):**")
            for rem in today_reminders[:4]:
                lines.append(f"- [{rem.get('due_hhmm', '')}] {str(rem.get('title') or '')[:90]}")

        if today_blocks:
            lines.append(f"**Today's Scheduled Blocks ({len(today_blocks)}):**")
            for blk in today_blocks[:4]:
                lines.append(f"- {blk['start_time']}–{blk['end_time']}: {blk['name'][:80]}")

        raw_body = "\n".join(lines)
        scrubbed_body, _ = self.policy.scrub_outbound_payload(raw_body)
        body = str(scrubbed_body)
        if len(body) > MAX_BRIEFING_CHARS:
            body = body[: MAX_BRIEFING_CHARS - 3].rstrip() + "..."

        payload = {
            "kind": norm_kind,
            "date": day_str,
            "active_projects": [p.get("title") for p in active_projects],
            "sleeping_projects_omitted": sleeping_omitted,
            "checkpoints_count": len(checkpoints),
            "open_tasks_count": len(open_tasks),
            "overdue_tasks_count": len(overdue_tasks),
            "pending_handoffs": handoff_items,
            "open_maintenance_alerts": len(open_alerts),
            "upcoming_reminders_count": len(today_reminders),
            "scheduled_blocks_count": len(today_blocks),
        }

        notif_id = uuid4().hex[:16]
        with begin_immediate_write(db):
            _ensure_notif_table(db)
            db.execute(
                text(
                    """
                    INSERT OR IGNORE INTO iris_proactive_notifications
                        (id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at)
                    VALUES (:id, :kind, :dk, :title, :body, :payload, 'unread', :created_at, NULL)
                    """
                ),
                {
                    "id": notif_id,
                    "kind": notif_kind,
                    "dk": dedup_key,
                    "title": title,
                    "body": body,
                    "payload": json.dumps(payload, default=str),
                    "created_at": ts.isoformat(),
                },
            )

        return {
            "id": notif_id,
            "kind": notif_kind,
            "dedup_key": dedup_key,
            "title": title,
            "body": body,
            "payload": payload,
            "status": "unread",
            "created_at": ts.isoformat(),
            "acknowledged_at": None,
            "deduplicated": False,
        }

    def evaluate_nudges(
        self,
        db: Session,
        *,
        handoff_hours: int = 6,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Emit idempotent proactive nudges for stale unclaimed handoffs & overdue tasks."""
        ts = now or utcnow()
        day_str = ts.strftime("%Y-%m-%d")
        ho_cutoff = ts - timedelta(hours=handoff_hours)
        created: list[dict[str, Any]] = []

        stale_handoffs = (
            db.query(KBNode)
            .filter(
                KBNode.node_type == "handoff",
                KBNode.status == "pending",
                KBNode.sensitivity != "secret",
            )
            .all()
        )
        overdue_tasks: list[Task] = []
        try:
            overdue_tasks = (
                db.query(Task)
                .filter(
                    Task.status.notin_(("DONE", "CANCELLED", "done", "completed", "cancelled")),
                    Task.deadline.isnot(None),
                    Task.deadline < ts,
                )
                .limit(10)
                .all()
            )
        except Exception:
            pass

        with begin_immediate_write(db):
            _ensure_notif_table(db)
            for ho in stale_handoffs:
                ref_ts = ho.created_at or ts
                if ref_ts >= ho_cutoff:
                    continue
                dk = f"handoff_nudge:{ho.id}:{day_str}"
                age_h = round(max(0.0, (ts - ref_ts).total_seconds() / 3600.0), 1)
                safe_t, _ = self.policy.scrub_outbound_payload(ho.title or "")
                nid = uuid4().hex[:16]
                res = db.execute(
                    text(
                        """
                        INSERT OR IGNORE INTO iris_proactive_notifications
                            (id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at)
                        VALUES (:id, 'handoff_nudge', :dk, :title, :body, :payload, 'unread', :created_at, NULL)
                        """
                    ),
                    {
                        "id": nid,
                        "dk": dk,
                        "title": f"Unclaimed MCP handoff ({age_h}h): {str(safe_t)[:80]}",
                        "body": f"MCP handoff '{str(safe_t)[:120]}' has been pending for {age_h} hours.",
                        "payload": json.dumps({"handoff_id": ho.id, "age_hours": age_h}),
                        "created_at": ts.isoformat(),
                    },
                )
                if res.rowcount > 0:
                    created.append({"id": nid, "kind": "handoff_nudge", "dedup_key": dk})

            for task in overdue_tasks:
                dk = f"overdue_alert:{task.id}:{day_str}"
                safe_t, _ = self.policy.scrub_outbound_payload(task.title or "")
                nid = uuid4().hex[:16]
                res = db.execute(
                    text(
                        """
                        INSERT OR IGNORE INTO iris_proactive_notifications
                            (id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at)
                        VALUES (:id, 'overdue_alert', :dk, :title, :body, :payload, 'unread', :created_at, NULL)
                        """
                    ),
                    {
                        "id": nid,
                        "dk": dk,
                        "title": f"Overdue task: {str(safe_t)[:80]}",
                        "body": f"Task '{str(safe_t)[:120]}' passed its deadline.",
                        "payload": json.dumps({"task_id": task.id}),
                        "created_at": ts.isoformat(),
                    },
                )
                if res.rowcount > 0:
                    created.append({"id": nid, "kind": "overdue_alert", "dedup_key": dk})

        return {"ok": True, "created_count": len(created), "created": created}

    def list_notifications(
        self,
        db: Session,
        *,
        status: str | None = "unread",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        if not _table_exists(db, "iris_proactive_notifications"):
            return []
        if status:
            rows = db.execute(
                text(
                    "SELECT id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at "
                    "FROM iris_proactive_notifications WHERE status = :st ORDER BY created_at DESC LIMIT :lim"
                ),
                {"st": status, "lim": max(1, min(limit, 100))},
            ).fetchall()
        else:
            rows = db.execute(
                text(
                    "SELECT id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at "
                    "FROM iris_proactive_notifications ORDER BY created_at DESC LIMIT :lim"
                ),
                {"lim": max(1, min(limit, 100))},
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            safe_title, _ = self.policy.scrub_outbound_payload(str(r[3] or ""))
            safe_body, _ = self.policy.scrub_outbound_payload(str(r[4] or ""))
            out.append(
                {
                    "id": r[0],
                    "kind": r[1],
                    "dedup_key": r[2],
                    "title": str(safe_title),
                    "body": str(safe_body),
                    "payload": json.loads(r[5] or "{}"),
                    "status": r[6],
                    "created_at": r[7],
                    "acknowledged_at": r[8],
                }
            )
        return out

    def acknowledge_notification(
        self,
        db: Session,
        nudge_id: str,
        *,
        status: str = "acknowledged",
    ) -> dict[str, Any]:
        target_status = status if status in ("acknowledged", "dismissed") else "acknowledged"
        if not _table_exists(db, "iris_proactive_notifications"):
            raise ValueError(f"Notification '{nudge_id}' not found.")
        now_iso = utcnow().isoformat()
        with begin_immediate_write(db):
            res = db.execute(
                text(
                    "UPDATE iris_proactive_notifications SET status = :st, acknowledged_at = :ack WHERE id = :nid"
                ),
                {"st": target_status, "ack": now_iso, "nid": nudge_id},
            )
            if res.rowcount == 0:
                raise ValueError(f"Notification '{nudge_id}' not found.")
        return {"ok": True, "id": nudge_id, "status": target_status, "acknowledged_at": now_iso}

    def render_unread_nudge_badge(self, db: Session) -> str:
        """Return a 1-line compact summary of unread high-priority nudges for chat context."""
        if not _table_exists(db, "iris_proactive_notifications"):
            return ""
        rows = db.execute(
            text(
                "SELECT kind, COUNT(*) FROM iris_proactive_notifications "
                "WHERE status = 'unread' AND kind IN ('handoff_nudge', 'overdue_alert', 'maintenance_alert') "
                "GROUP BY kind"
            )
        ).fetchall()
        if not rows:
            return ""
        counts = {str(k): int(c) for k, c in rows if int(c) > 0}
        parts = []
        if counts.get("handoff_nudge"):
            parts.append(f"{counts['handoff_nudge']} pending MCP handoff(s)")
        if counts.get("overdue_alert"):
            parts.append(f"{counts['overdue_alert']} overdue task(s)")
        if counts.get("maintenance_alert"):
            parts.append(f"{counts['maintenance_alert']} maintenance alert(s)")
        return f"PROACTIVE NUDGES: {', '.join(parts)}" if parts else ""
