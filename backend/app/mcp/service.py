"""Transport-agnostic IrisBrainService powering MCP, Browser Extension, and IRIS.

Inbound operations are 100% policy-free and lossless (verbatim persistence).
Outbound operations pass through `ContextPolicyEngine.enforce_outbound`.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.mcp.codebase_scanner import CodebaseScanner
from app.mcp.gateway import BrainGateway
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, normalize_canonical_key
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, MCPSecretApproval, MCPSyncCursor
from app.utils.datetime import utcnow


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


class IrisBrainService:
    """Unified Brain service backed by KnowledgeOrganizer and ContextPolicyEngine."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        policy: ContextPolicyEngine | None = None,
        pipeline: OntologyIngestionPipeline | None = None,
        gateway: BrainGateway | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService()
        )
        self.policy = policy or ContextPolicyEngine()
        self.pipeline = pipeline or OntologyIngestionPipeline(
            organizer=self.organizer,
            policy=self.policy,
        )
        self.gateway = gateway or BrainGateway(
            organizer=self.organizer,
            policy=self.policy,
            pipeline=self.pipeline,
        )

    # ------------------------------------------------------------------
    # INBOUND (Unrestricted, Policy-Free, Lossless)
    # ------------------------------------------------------------------

    def log_checkpoint(
        self,
        db: Session,
        *,
        project: str,
        milestone: str,
        what_changed: str | list[str],
        files_changed: list[str] | None = None,
        tests_status: str = "unknown",
        blockers: list[str] | None = None,
        next_steps: list[str] | None = None,
        source_client: str = "antigravity",
    ) -> dict[str, Any]:
        what_changed_text = (
            "\n".join(str(item) for item in what_changed)
            if isinstance(what_changed, list)
            else str(what_changed)
        )
        payload = {
            "project": project,
            "milestone": milestone,
            "what_changed": what_changed_text,
            "what_changed_items": list(what_changed) if isinstance(what_changed, list) else [what_changed_text],
            "files_changed": list(files_changed or []),
            "tests_status": tests_status,
            "blockers": list(blockers or []),
            "next_steps": list(next_steps or []),
        }
        with begin_immediate_write(db):
            res = self.gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="mcp_checkpoint",
                    source_client=source_client,
                    raw_content=what_changed_text,
                    project_hint=project,
                    structured_nodes=[
                        {
                            "temp_id": "cp",
                            "node_type": "checkpoint",
                            "title": milestone,
                            "summary": what_changed_text,
                            "attributes": {
                                "files_changed": payload["files_changed"],
                                "tests_status": tests_status,
                                "blockers": payload["blockers"],
                                "next_steps": payload["next_steps"],
                            },
                            "importance": 0.75,
                            "status": "completed",
                        }
                    ],
                    structured_edges=[
                        {
                            "source_key": "cp",
                            "target_key": normalize_canonical_key("project", project),
                            "relation_type": "HAS_CHECKPOINT",
                        }
                    ],
                    structured_meta=payload,
                ),
            )
            cp_id = next((nid for k, nid in res.nodes_by_key.items() if k.startswith("checkpoint:")), None)
            return {
                "episode_id": res.episode_id,
                "checkpoint_node_id": cp_id,
                "project_key": res.project_key,
                "milestone": milestone,
            }

    def create_handoff(
        self,
        db: Session,
        *,
        project: str,
        title: str,
        goal: str,
        decisions: list[str],
        constraints: list[str] | None = None,
        rejected_ideas: list[str] | None = None,
        file_hints: list[str] | None = None,
        raw_context: str | None = None,
        source_client: str = "unknown",
        target_client: str = "antigravity",
    ) -> dict[str, Any]:
        payload = {
            "project": project,
            "title": title,
            "goal": goal,
            "decisions": list(decisions or []),
            "constraints": list(constraints or []),
            "rejected_ideas": list(rejected_ideas or []),
            "file_hints": list(file_hints or []),
            "raw_context": raw_context,
            "target_client": target_client,
            "status": "pending",
        }
        proj_key = normalize_canonical_key("project", project)
        nodes_spec: list[dict[str, Any]] = [
            {
                "temp_id": "ho",
                "node_type": "handoff",
                "title": title,
                "summary": goal,
                "attributes": {
                    "goal": goal,
                    "decisions": payload["decisions"],
                    "constraints": payload["constraints"],
                    "rejected_ideas": payload["rejected_ideas"],
                    "file_hints": payload["file_hints"],
                    "raw_context": raw_context,
                    "target_client": target_client,
                },
                "importance": 0.85,
                "status": "pending",
            }
        ]
        edges_spec: list[dict[str, Any]] = [
            {"source_key": "ho", "target_key": proj_key, "relation_type": "HAS_HANDOFF"}
        ]
        for idx, dec in enumerate(decisions or []):
            dec_text = str(dec).strip()
            if not dec_text:
                continue
            tid = f"dec_{idx}"
            nodes_spec.append(
                {
                    "temp_id": tid,
                    "node_type": "decision",
                    "title": dec_text[:180],
                    "summary": dec_text,
                    "importance": 0.8,
                }
            )
            edges_spec.append({"source_key": tid, "target_key": "ho", "relation_type": "DERIVED_FROM"})
            edges_spec.append({"source_key": tid, "target_key": proj_key, "relation_type": "DECIDED_FOR"})

        with begin_immediate_write(db):
            res = self.gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="mcp_handoff",
                    source_client=source_client,
                    raw_content=raw_context or goal or title,
                    project_hint=project,
                    structured_nodes=nodes_spec,
                    structured_edges=edges_spec,
                    structured_meta=payload,
                ),
            )
            ho_id = next((nid for k, nid in res.nodes_by_key.items() if k.startswith("handoff:")), None)
            dec_ids = [nid for k, nid in res.nodes_by_key.items() if k.startswith("decision:")]
            return {
                "episode_id": res.episode_id,
                "handoff_id": ho_id,
                "project_key": res.project_key,
                "status": "pending",
                "decision_node_ids": dec_ids,
            }

    def save_memory(
        self,
        db: Session,
        *,
        content: str,
        scope: str,
        kind: str = "fact",
        source_client: str = "iris",
        sensitivity: str = "operational",
        supersedes_node_id: str | None = None,
        title: str | None = None,
        topic_key: str | None = None,
    ) -> dict[str, Any]:
        """Store a memory node verbatim via OntologyIngestionPipeline (zero inbound redaction)."""
        has_project_scope = bool(scope and scope.lower() not in ("global", "general", "*"))
        proj_key = normalize_canonical_key("project", scope) if has_project_scope else None
        node_title = (title or content[:140]).strip()
        rel = "DECIDED_FOR" if kind.lower() == "decision" else "BELONGS_TO"

        edges_spec: list[dict[str, Any]] = []
        if proj_key:
            edges_spec.append({"source_key": "mem", "target_key": proj_key, "relation_type": rel})
        if supersedes_node_id:
            edges_spec.append(
                {"source_key": "mem", "target_key": supersedes_node_id, "relation_type": "SUPERSEDES"}
            )

        with begin_immediate_write(db):
            res = self.gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="mcp_memory",
                    source_client=source_client,
                    raw_content=content,
                    project_hint=scope if has_project_scope else None,
                    structured_nodes=[
                        {
                            "temp_id": "mem",
                            "node_type": kind,
                            "title": node_title,
                            "summary": content,
                            "topic_key": topic_key,
                            "attributes": {"scope": scope},
                            "sensitivity": sensitivity,
                            "importance": 0.8 if kind in ("decision", "priority") else 0.65,
                        }
                    ],
                    structured_edges=edges_spec,
                    structured_meta={"scope": scope, "kind": kind, "sensitivity": sensitivity},
                ),
            )
            mem_key, mem_id = next(
                ((k, nid) for k, nid in res.nodes_by_key.items() if k != proj_key),
                (None, None),
            )
            return {
                "episode_id": res.episode_id,
                "node_id": mem_id,
                "canonical_key": mem_key,
                "sensitivity": sensitivity,
                "project_key": res.project_key,
                "superseded_node_ids": res.superseded_node_ids,
                "reconciliation_stats": res.reconciliation_stats,
            }

    def sync_task_or_priority_event(
        self,
        db: Session,
        *,
        event_type: str,
        title: str,
        project: str | None = None,
        goal: str | None = None,
        metadata: dict[str, Any] | None = None,
        source_client: str = "iris",
    ) -> dict[str, Any]:
        source_type = "priority_event" if "priority" in (event_type or "").lower() else "task_event"
        payload = {
            "event_type": event_type,
            "title": title,
            "project": project,
            "goal": goal,
            "metadata": dict(metadata or {}),
        }
        with begin_immediate_write(db):
            episode, nodes = self.organizer.ingest_structured_event(
                db,
                source_type=source_type,
                source_client=source_client,
                project_key=project,
                payload=payload,
            )
            return {
                "episode_id": episode.id,
                "project_key": episode.project_key,
                "linked_node_ids": [n.id for n in nodes],
            }

    def curate_knowledge(
        self,
        db: Session,
        *,
        node_id_or_key: str,
        action: str,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        target_merge_id: str | None = None,
        reason: str | None = None,
        source_client: str = "iris_chat",
    ) -> dict[str, Any]:
        """Directly curate a knowledge node (update | set_status | merge) with provenance history."""
        with begin_immediate_write(db):
            return self.gateway.curate(
                db,
                node_id_or_key=node_id_or_key,
                action=action,
                title=title,
                summary=summary,
                status=status,
                target_merge_id=target_merge_id,
                reason=reason,
                source_client=source_client,
            )

    def mint_secret_approval_ticket(
        self,
        db: Session,
        *,
        client_id: str,
        scope_hint: str = "*",
        ttl_seconds: int = 300,
        max_reads: int = 1,
        approved_by: str = "local_user",
    ) -> dict[str, Any]:
        now = utcnow()
        expires_at = now + timedelta(seconds=max(1, int(ttl_seconds)))
        with begin_immediate_write(db):
            ticket = MCPSecretApproval(
                client_id=client_id,
                scope_hint=scope_hint,
                approved_by=approved_by,
                max_reads=max(1, int(max_reads)),
                reads_used=0,
                expires_at=expires_at,
                created_at=now,
            )
            db.add(ticket)
            db.flush()
            return {
                "ticket_id": ticket.id,
                "client_id": ticket.client_id,
                "scope_hint": ticket.scope_hint,
                "max_reads": ticket.max_reads,
                "reads_used": ticket.reads_used,
                "expires_at": ticket.expires_at.isoformat(),
            }

    # ------------------------------------------------------------------
    # OUTBOUND (Egress Policy-Gated)
    # ------------------------------------------------------------------

    def get_context_pack(
        self,
        db: Session,
        *,
        client_id: str,
        project: str | None = None,
        task_hint: str = "",
        max_tokens: int = 1500,
        interactive: bool = False,
    ) -> dict[str, Any]:
        priorities: list[dict[str, Any]] = []
        goals: list[dict[str, Any]] = []
        tasks: list[dict[str, Any]] = []
        checkpoints: list[dict[str, Any]] = []
        handoffs: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        habit_patterns: list[dict[str, Any]] = []
        withheld_secrets = 0

        # Global active briefing mode (project is None/empty): strictly exclude sleeping & archived projects
        if not (project or "").strip():
            all_projects = (
                db.query(KBNode)
                .filter(KBNode.node_type == "project", KBNode.status.notin_(("archived", "superseded")))
                .order_by(KBNode.updated_at.desc())
                .all()
            )
            active_projects = [p for p in all_projects if p.status != "sleeping"]
            sleeping_projects = [p for p in all_projects if p.status == "sleeping"]
            sleeping_ids = {p.id for p in sleeping_projects}
            sleeping_child_ids: set[str] = set()
            if sleeping_ids:
                s_edges = (
                    db.query(KBEdge)
                    .filter(
                        KBEdge.valid_to.is_(None),
                        or_(
                            KBEdge.source_node_id.in_(sleeping_ids),
                            KBEdge.target_node_id.in_(sleeping_ids),
                        ),
                    )
                    .all()
                )
                for se in s_edges:
                    other = se.target_node_id if se.source_node_id in sleeping_ids else se.source_node_id
                    sleeping_child_ids.add(other)

            active_nodes = (
                db.query(KBNode)
                .filter(KBNode.status.notin_(("archived", "superseded", "sleeping")))
                .order_by(KBNode.updated_at.desc())
                .all()
            )
            for n in active_nodes:
                if n.id in sleeping_ids or (n.id in sleeping_child_ids and n.node_type != "self"):
                    continue
                if n.sensitivity == "secret":
                    withheld_secrets += 1
                    continue
                ser = self.organizer.serialize_node(n)
                if n.status == "tentative":
                    ser["lifecycle_flag"] = "[TENTATIVE]"
                if n.node_type == "priority":
                    priorities.append(ser)
                elif n.node_type == "goal":
                    goals.append(ser)
                elif n.node_type == "task":
                    tasks.append(ser)
                elif n.node_type == "checkpoint":
                    checkpoints.append(ser)
                elif n.node_type == "handoff" and n.status in ("pending", "in_progress"):
                    handoffs.append(ser)
                elif n.node_type == "decision":
                    decisions.append(ser)
                elif n.node_type == "habit_pattern":
                    habit_patterns.append(ser)

            hybrid = self.gateway.query(
                db,
                query=task_hint or "active workspace context",
                project_key=None,
                limit=8,
                hops=1,
                include_secrets=False,
                include_archived=False,
                include_sleeping=False,
            ).to_dict()
            withheld_secrets = max(withheld_secrets, int(hybrid.get("withheld_secrets_count", 0)))

            raw_pack = {
                "project": {"canonical_key": "global", "title": "Active Workspace", "status": "active"},
                "active_projects": [self.organizer.serialize_node(p) for p in active_projects],
                "sleeping_projects_omitted": len(sleeping_projects),
                "active_priorities": priorities[:5],
                "connected_goals": goals[:5],
                "recent_tasks": tasks[:6],
                "latest_checkpoints": checkpoints[:3],
                "pending_handoffs": handoffs[:5],
                "decisions": decisions[:8],
                "habit_patterns": habit_patterns[:4],
                "retrieved_context": hybrid["nodes"][:8],
                "withheld_secrets_count": withheld_secrets,
                "max_tokens": max_tokens,
            }
            decision = self.policy.enforce_outbound(
                db,
                client_id=client_id,
                operation="get_context_pack",
                payload=raw_pack,
                query=task_hint,
                nodes=hybrid["nodes"],
                scope_hint="*",
                interactive=interactive,
            )
            db.commit()
            return self._wrap_decision(decision)

        norm_proj = normalize_canonical_key("project", project)
        norm_dom = normalize_canonical_key("domain", project)
        proj_node = (
            db.query(KBNode)
            .filter(or_(KBNode.canonical_key == norm_proj, KBNode.canonical_key == norm_dom, KBNode.canonical_key == project.strip().lower()))
            .first()
        )
        is_sleeping_project = bool(proj_node is not None and proj_node.status == "sleeping")
        shelf_hierarchy: list[dict[str, Any]] = []

        if proj_node is not None:
            from app.mcp.librarian import LibrarianOrchestrator

            librarian = LibrarianOrchestrator(organizer=self.organizer)
            subtree = librarian.collect_recursive_subtree(
                db,
                proj_node.id,
                max_depth=5,
                allow_sleeping=is_sleeping_project,
                include_secrets=False,
            )
            shelf_hierarchy = subtree.get("shelf_groups") or []
            edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    or_(
                        KBEdge.source_node_id == proj_node.id,
                        KBEdge.target_node_id == proj_node.id,
                    ),
                )
                .all()
            )
            neighbor_ids = {
                e.target_node_id if e.source_node_id == proj_node.id else e.source_node_id
                for e in edges
            }
            for sub_node, _d in subtree.get("nodes") or []:
                if sub_node.id != proj_node.id:
                    neighbor_ids.add(sub_node.id)
            if neighbor_ids:
                neighbors = (
                    db.query(KBNode)
                    .filter(
                        KBNode.id.in_(neighbor_ids),
                        KBNode.status.notin_(("superseded", "archived")),
                    )
                    .order_by(KBNode.created_at.desc())
                    .all()
                )
                for n in neighbors:
                    if n.sensitivity == "secret":
                        withheld_secrets += 1
                        continue
                    ser = self.organizer.serialize_node(n)
                    if is_sleeping_project or n.status == "sleeping":
                        ser["lifecycle_flag"] = "[SLEEPING PROJECT — REFERENCE]"
                    elif n.status == "tentative":
                        ser["lifecycle_flag"] = "[TENTATIVE]"
                    if n.node_type == "priority":
                        priorities.append(ser)
                    elif n.node_type == "goal":
                        goals.append(ser)
                    elif n.node_type == "task":
                        tasks.append(ser)
                    elif n.node_type == "checkpoint":
                        checkpoints.append(ser)
                    elif n.node_type == "handoff" and n.status in ("pending", "in_progress"):
                        handoffs.append(ser)
                    elif n.node_type == "decision":
                        decisions.append(ser)
                    elif n.node_type == "habit_pattern":
                        habit_patterns.append(ser)

        # Also pull goals connected to project's tasks (2-hop task -> goal)
        if tasks:
            task_ids = [t["id"] for t in tasks]
            goal_edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.source_node_id.in_(task_ids),
                    KBEdge.relation_type == "ADVANCES",
                    KBEdge.valid_to.is_(None),
                )
                .all()
            )
            existing_goal_ids = {g["id"] for g in goals}
            extra_goal_ids = {e.target_node_id for e in goal_edges} - existing_goal_ids
            if extra_goal_ids:
                for g in (
                    db.query(KBNode)
                    .filter(KBNode.id.in_(extra_goal_ids), KBNode.status != "archived")
                    .all()
                ):
                    if g.sensitivity != "secret":
                        goals.append(self.organizer.serialize_node(g))

        hybrid = self.gateway.query(
            db,
            query=task_hint or project,
            project_key=project,
            limit=8,
            hops=1,
            include_secrets=False,
            include_archived=False,
            include_sleeping=True,
        ).to_dict()
        withheld_secrets = max(withheld_secrets, int(hybrid.get("withheld_secrets_count", 0)))

        proj_serialized = (
            self.organizer.serialize_node(proj_node)
            if proj_node
            else {"canonical_key": norm_proj}
        )
        if is_sleeping_project:
            proj_serialized["lifecycle_flag"] = "[SLEEPING PROJECT — REFERENCE]"
        elif proj_node and proj_node.status == "tentative":
            proj_serialized["lifecycle_flag"] = "[TENTATIVE]"

        raw_pack = {
            "project": proj_serialized,
            "sleeping_reference": is_sleeping_project,
            "shelf_hierarchy": shelf_hierarchy[:15],
            "active_priorities": priorities[:5],
            "connected_goals": goals[:5],
            "recent_tasks": tasks[:6],
            "latest_checkpoints": checkpoints[:3],
            "pending_handoffs": handoffs[:5],
            "decisions": decisions[:8],
            "habit_patterns": habit_patterns[:4],
            "retrieved_context": hybrid["nodes"][:8],
            "withheld_secrets_count": withheld_secrets,
            "max_tokens": max_tokens,
        }

        decision = self.policy.enforce_outbound(
            db,
            client_id=client_id,
            operation="get_context_pack",
            payload=raw_pack,
            query=task_hint,
            nodes=hybrid["nodes"],
            scope_hint=norm_proj,
            interactive=interactive,
        )
        db.commit()
        return self._wrap_decision(decision)

    def get_progress_delta(
        self,
        db: Session,
        *,
        client_id: str,
        project: str,
        include: list[str] | None = None,
        advance_cursor: bool = True,
        interactive: bool = False,
    ) -> dict[str, Any]:
        norm_proj = normalize_canonical_key("project", project)
        known_source_types = {
            "mcp_checkpoint",
            "mcp_handoff",
            "task_event",
            "priority_event",
            "goal_event",
            "project_event",
            "iris_chat",
            "iris_voice",
            "browser_capture",
            "memory_save",
        }
        requested_source_types = [i for i in (include or []) if i in known_source_types]
        requested_fields = [i for i in (include or []) if i not in known_source_types]
        allowed_types = requested_source_types if requested_source_types else ["mcp_checkpoint"]

        cursor = (
            db.query(MCPSyncCursor)
            .filter(
                MCPSyncCursor.client_id == client_id,
                MCPSyncCursor.project_key == norm_proj,
            )
            .first()
        )
        since_episode_id = cursor.last_episode_id if cursor else 0

        episodes = (
            db.query(KBEpisode)
            .filter(
                KBEpisode.project_key == norm_proj,
                KBEpisode.id > since_episode_id,
                KBEpisode.source_type.in_(allowed_types),
            )
            .order_by(KBEpisode.id.asc())
            .all()
        )

        deltas: list[dict[str, Any]] = []
        max_ep_id = since_episode_id
        for ep in episodes:
            max_ep_id = max(max_ep_id, ep.id)
            structured = _loads(ep.structured_json, {})
            if requested_fields:
                projected = {k: structured.get(k) for k in requested_fields if k in structured}
                deltas.append(
                    {
                        "episode_id": ep.id,
                        "source_type": ep.source_type,
                        "source_client": ep.source_client,
                        "created_at": ep.created_at.isoformat() if ep.created_at else None,
                        **projected,
                    }
                )
            else:
                deltas.append(
                    {
                        "episode_id": ep.id,
                        "source_type": ep.source_type,
                        "source_client": ep.source_client,
                        "raw_content": ep.raw_content,
                        "structured": structured,
                        "linked_node_ids": _loads(ep.linked_node_ids_json, []),
                        "created_at": ep.created_at.isoformat() if ep.created_at else None,
                    }
                )

        raw_payload = {
            "project_key": norm_proj,
            "previous_cursor": since_episode_id,
            "new_cursor": max_ep_id if advance_cursor else since_episode_id,
            "delta_count": len(deltas),
            "deltas": deltas,
        }

        decision = self.policy.enforce_outbound(
            db,
            client_id=client_id,
            operation="get_progress_delta",
            payload=raw_payload,
            scope_hint=norm_proj,
            interactive=interactive,
        )

        if decision.allowed and advance_cursor and max_ep_id > since_episode_id:
            if cursor is None:
                cursor = MCPSyncCursor(
                    client_id=client_id,
                    project_key=norm_proj,
                    last_episode_id=max_ep_id,
                    updated_at=utcnow(),
                )
                db.add(cursor)
            else:
                cursor.last_episode_id = max_ep_id
                cursor.updated_at = utcnow()

        db.commit()
        return self._wrap_decision(decision)

    def search_knowledge(
        self,
        db: Session,
        *,
        client_id: str,
        query: str,
        project: str | None = None,
        limit: int = 8,
        include_secrets_request: bool = False,
        interactive: bool = False,
    ) -> dict[str, Any]:
        scope_hint = normalize_canonical_key("project", project) if project else "*"
        tier = self.policy.classify_outbound_request(query=query)
        wants_secrets = tier == "secrets" or include_secrets_request

        if wants_secrets:
            # Retrieve including secrets so we can gate the entire response via Tier 2
            res = self.gateway.query(
                db,
                query=query,
                project_key=project,
                limit=limit,
                hops=1,
                include_secrets=True,
                screen_safe=False,
            ).to_dict()
            decision = self.policy.enforce_outbound(
                db,
                client_id=client_id,
                operation="search_knowledge",
                payload=res,
                query=query,
                nodes=res["nodes"],
                scope_hint=scope_hint,
                interactive=interactive,
            )
            db.commit()
            return self._wrap_decision(decision)

        res = self.gateway.query(
            db,
            query=query,
            project_key=project,
            limit=limit,
            hops=1,
            include_secrets=False,
            screen_safe=True,
        ).to_dict()
        decision = self.policy.enforce_outbound(
            db,
            client_id=client_id,
            operation="search_knowledge",
            payload=res,
            query=query,
            nodes=res["nodes"],
            scope_hint=scope_hint,
            interactive=interactive,
        )
        db.commit()
        return self._wrap_decision(decision)

    def list_handoffs(
        self,
        db: Session,
        *,
        client_id: str,
        status: str | None = "pending",
        project: str | None = None,
        interactive: bool = False,
    ) -> dict[str, Any]:
        q = db.query(KBNode).filter(KBNode.node_type == "handoff")
        if status:
            q = q.filter(KBNode.status == status)

        handoff_nodes = q.order_by(KBNode.created_at.desc()).all()
        if project:
            norm_proj = normalize_canonical_key("project", project)
            proj_node = db.query(KBNode).filter(KBNode.canonical_key == norm_proj).first()
            if proj_node is None:
                handoff_nodes = []
            else:
                edges = (
                    db.query(KBEdge)
                    .filter(
                        KBEdge.target_node_id == proj_node.id,
                        KBEdge.relation_type == "HAS_HANDOFF",
                    )
                    .all()
                )
                valid_ids = {e.source_node_id for e in edges}
                handoff_nodes = [h for h in handoff_nodes if h.id in valid_ids]

        serialized = [self.organizer.serialize_node(h) for h in handoff_nodes]
        decision = self.policy.enforce_outbound(
            db,
            client_id=client_id,
            operation="list_handoffs",
            payload={"handoffs": serialized, "count": len(serialized)},
            nodes=serialized,
            scope_hint=normalize_canonical_key("project", project) if project else "*",
            interactive=interactive,
        )
        db.commit()
        return self._wrap_decision(decision)

    def claim_handoff(
        self,
        db: Session,
        *,
        client_id: str,
        handoff_id: str,
        status: str = "in_progress",
        interactive: bool = False,
    ) -> dict[str, Any]:
        node = (
            db.query(KBNode)
            .filter(KBNode.id == handoff_id, KBNode.node_type == "handoff")
            .first()
        )
        if node is None:
            return {
                "allowed": False,
                "error": "handoff_not_found",
                "handoff_id": handoff_id,
            }

        attrs = _loads(node.attributes_json, {})
        attrs["claimed_by"] = client_id
        attrs["claimed_at"] = utcnow().isoformat()
        node.attributes_json = json.dumps(attrs)
        node.status = status
        node.updated_at = utcnow()
        db.flush()

        ser = self.organizer.serialize_node(node)
        decision = self.policy.enforce_outbound(
            db,
            client_id=client_id,
            operation="claim_handoff",
            payload={"handoff": ser},
            nodes=[ser],
            scope_hint=handoff_id,
            interactive=interactive,
        )
        db.commit()
        return self._wrap_decision(decision)

    def scan_codebase(
        self,
        db: Session,
        *,
        client_id: str,
        repo_path: str,
        project: str | None = None,
        store_manifest: bool = True,
        preserve_status: bool = True,
        interactive: bool = False,
    ) -> dict[str, Any]:
        """Run deterministic full-codebase scan, persist searchable manifest, and egress-scrub output."""
        scanner = CodebaseScanner(organizer=self.organizer)
        blueprint = scanner.scan(
            repo_path,
            project=project,
            db=db,
            store_manifest=store_manifest,
            preserve_status=preserve_status,
            source_client=client_id,
        )
        scope_hint = str(blueprint.get("project_meta", {}).get("canonical_key") or "*")
        decision = self.policy.enforce_outbound(
            db,
            client_id=client_id,
            operation="scan_codebase",
            payload=blueprint,
            scope_hint=scope_hint,
            interactive=interactive,
        )
        db.commit()
        return self._wrap_decision(decision)

    @staticmethod
    def _wrap_decision(decision) -> dict[str, Any]:  # noqa: ANN001
        if isinstance(decision.payload, dict):
            out = dict(decision.payload)
        else:
            out = {"data": decision.payload}
        out["policy"] = {
            "allowed": decision.allowed,
            "tier": decision.tier,
            "decision": decision.decision,
            "redacted_count": decision.redacted_count,
            "reason": decision.reason,
        }
        return out
