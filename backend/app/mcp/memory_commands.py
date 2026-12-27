"""Autonomous & Explicit `/memory` Command Planner, Confirmation & Undo Engine.

Built directly on top of Phase 7.1 / 7.2 primitives:
- `KnowledgeOrganizer.hybrid_graph_retrieve` (FTS5 + sqlite-vec + graph hops)
- `KnowledgeOrganizer.curate_node` & `update_node_in_place_with_history`
- `OntologyIngestionPipeline` (3-stage semantic deduplication gate)
- `ContextPolicyEngine` (egress-only scrubbing on responses & optional LLM prompts)
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.mcp.gateway import BrainGateway, INTENT_SEMANTIC_RECALL
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.ontology import get_default_ontology
from app.mcp.organizer import (
    EmbeddingService,
    KnowledgeOrganizer,
    _sync_node_fts,
    normalize_canonical_key,
)
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBNode
from app.utils.datetime import utcnow

_PLAN_TTL_SECONDS = 1800.0
_LOCKED_SECRET_MASK = "[PROTECTED SECRET NODE — LOCKED BY POLICY]"

# Legacy module-level dicts kept empty for backward-compatible imports;
# all pending plans & undo snapshots are persisted in SQLite (`kb_memory_plans`).
_PENDING_PLANS: dict[str, dict[str, Any]] = {}
_UNDO_TOKENS: dict[str, dict[str, Any]] = {}

_CREATE_PLANS_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS kb_memory_plans (
        token_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )
    """
)


def _ensure_plans_table(db: Session) -> None:
    db.execute(_CREATE_PLANS_TABLE_SQL)


def _save_plan_token(db: Session, kind: str, token_id: str, payload: dict[str, Any]) -> None:
    now = time.time()
    expires = now + _PLAN_TTL_SECONDS
    with begin_immediate_write(db):
        _ensure_plans_table(db)
        db.execute(text("DELETE FROM kb_memory_plans WHERE expires_at < :now"), {"now": now})
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO kb_memory_plans
                    (token_id, kind, payload_json, created_at, expires_at)
                VALUES (:tid, :kind, :payload, :created_at, :expires_at)
                """
            ),
            {
                "tid": token_id,
                "kind": kind,
                "payload": json.dumps(payload, default=str),
                "created_at": now,
                "expires_at": expires,
            },
        )


def _pop_plan_token(db: Session, kind: str, token_id: str) -> dict[str, Any] | None:
    now = time.time()
    with begin_immediate_write(db):
        _ensure_plans_table(db)
        db.execute(text("DELETE FROM kb_memory_plans WHERE expires_at < :now"), {"now": now})
        row = db.execute(
            text(
                "SELECT payload_json FROM kb_memory_plans WHERE token_id = :tid AND kind = :kind"
            ),
            {"tid": token_id, "kind": kind},
        ).fetchone()
        if row is None:
            return None
        db.execute(
            text("DELETE FROM kb_memory_plans WHERE token_id = :tid AND kind = :kind"),
            {"tid": token_id, "kind": kind},
        )
        try:
            return json.loads(row[0])
        except Exception:
            return None


def _delete_plan_token(db: Session, kind: str, token_id: str) -> None:
    with begin_immediate_write(db):
        _ensure_plans_table(db)
        db.execute(
            text("DELETE FROM kb_memory_plans WHERE token_id = :tid AND kind = :kind"),
            {"tid": token_id, "kind": kind},
        )

_REMOVAL_KEYWORDS = (
    "remove",
    "delete",
    "terminate",
    "terminated",
    "archive",
    "wipe",
    "purge",
    "get rid of",
    "drop all",
    "clean up",
    "erase",
)

_SLEEP_KEYWORDS = (
    "sleep mode",
    "on sleep",
    "to sleep",
    "put to sleep",
    "sleeping",
    "paused",
    "pause ",
    "is stopped",
    "stopped and on sleep",
    "on hold",
    "cold reference",
)

_TENTATIVE_KEYWORDS = (
    "tentative",
    "unfinalized",
    "not finalized",
    "not final",
    "mark tentative",
)

_ACTIVATE_KEYWORDS = (
    "reactivate",
    "wake up",
    "back to active",
    "mark active",
    "resume ",
    "resumed",
)

_SWITCH_PATTERNS = (
    re.compile(
        r"\b(?:switched|switch|changed|change|migrated|migrate|upgraded|upgrade|moved|move)\s+"
        r"(?:from\s+)?(?P<old>.+?)\s+to\s+(?P<new>[^.!?\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:replaced|replace)\s+(?P<old>.+?)\s+with\s+(?P<new>[^.!?\n]+)",
        re.IGNORECASE,
    ),
)

_REMOVAL_FILLER = frozenset(
    {
        "memory", "iris", "hey", "please", "we", "have", "has", "had", "the", "a", "an",
        "terminated", "terminate", "completely", "so", "you", "also", "remove", "delete",
        "archive", "wipe", "purge", "data", "related", "to", "it", "all", "everything",
        "about", "from", "our", "my", "program", "project", "stuff", "things", "info",
        "information", "notes", "records", "nodes", "now", "onwards", "and", "of", "for",
        "in", "on", "this", "that", "please", "can", "could", "would", "just",
    }
)


def _prune_expired() -> None:
    now = time.monotonic()
    for store in (_PENDING_PLANS, _UNDO_TOKENS):
        expired = [k for k, v in store.items() if now - float(v.get("created_mono", 0)) > _PLAN_TTL_SECONDS]
        for k in expired:
            store.pop(k, None)


def _loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _screen_safe_text(text_val: str, sensitivity: str, policy: ContextPolicyEngine) -> str:
    if (sensitivity or "").lower() == "secret":
        return _LOCKED_SECRET_MASK
    scrubbed, _ = policy.scrub_outbound_payload(text_val or "")
    return str(scrubbed)


def _flexible_term_regex(term: str) -> re.Pattern[str]:
    """Match a phrase tolerating spaces, hyphens, or underscores between tokens."""
    tokens = [re.escape(t) for t in re.split(r"[\s\-_]+", term.strip()) if t]
    if not tokens:
        return re.compile(r"$^")
    pattern = r"[\s\-_]+".join(tokens)
    return re.compile(pattern, re.IGNORECASE)


def _snapshot_node(node: KBNode) -> dict[str, Any]:
    attrs = _loads_safe(node.attributes_json, {})
    history = attrs.get("history") if isinstance(attrs.get("history"), list) else []
    return {
        "node_id": node.id,
        "canonical_key": node.canonical_key,
        "title": node.title,
        "summary": node.summary or "",
        "status": node.status,
        "source_client": node.source_client,
        "history_len": len(history),
        "created_new": False,
    }


def _strip_command_prefix(raw: str) -> tuple[str, str]:
    """Strip leading `/memory` and optional subcommand (`sleep|update|remove`), returning (subcmd, body)."""
    cleaned = (raw or "").strip()
    if cleaned.lower().startswith("/memory"):
        cleaned = cleaned[len("/memory"):].strip()
    subcmd = ""
    for prefix in ("sleep", "update", "remove", "archive", "delete", "tentative", "activate"):
        if cleaned.lower().startswith(f"{prefix} "):
            subcmd = prefix
            cleaned = cleaned[len(prefix):].strip()
            break
    return subcmd, cleaned


class MemoryCommandEngine:
    """Plans, executes, confirms, and reverts `/memory` curation commands cleanly."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        policy: ContextPolicyEngine | None = None,
        pipeline: OntologyIngestionPipeline | None = None,
        gateway: BrainGateway | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )
        self.policy = policy or ContextPolicyEngine()
        self.pipeline = pipeline or OntologyIngestionPipeline(
            organizer=self.organizer,
            policy=self.policy,
        )
        self.ontology = get_default_ontology()
        self.gateway = gateway or BrainGateway(
            organizer=self.organizer,
            policy=self.policy,
            pipeline=self.pipeline,
            ontology=self.ontology,
        )

    def execute_command(
        self,
        db: Session,
        raw_instruction: str,
        *,
        source_client: str = "iris_chat",
        conversation_id: int | None = None,
        llm_planner_fn: Callable[[str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Parse and execute (or preview for confirmation) a `/memory` instruction."""
        _prune_expired()
        subcmd, body = _strip_command_prefix(raw_instruction)
        if not body:
            return {
                "ok": False,
                "state": "noop",
                "instruction": raw_instruction,
                "summary": "Provide an instruction after /memory (e.g. `/memory put nexus on sleep` or `/memory switched from X to Y`).",
                "changes": [],
                "proposed_actions": [],
                "undo_token": None,
            }

        low = f"{subcmd} {body}".strip().lower()

        # 1. Removal / Termination / Archive -> ALWAYS preview & require confirmation first
        if subcmd in ("remove", "archive", "delete") or any(k in low for k in _REMOVAL_KEYWORDS):
            return self._plan_removal(db, raw_instruction, body, conversation_id=conversation_id)

        # 2. Switch / Replace / In-Place Update -> Execute immediately with history + undo token
        for pat in _SWITCH_PATTERNS:
            m = pat.search(body)
            if m:
                old_val = m.group("old").strip(" \"'.,")
                new_val = m.group("new").strip(" \"'.,")
                if old_val and new_val and old_val.lower() != new_val.lower():
                    return self._execute_switch_update(
                        db,
                        raw_instruction=raw_instruction,
                        old_val=old_val,
                        new_val=new_val,
                        source_client=source_client,
                    )

        # 3. Lifecycle Status Change (sleeping / tentative / active) -> Execute immediately + undo token
        target_status: str | None = None
        if subcmd == "sleep" or any(k in low for k in _SLEEP_KEYWORDS):
            target_status = "sleeping"
        elif subcmd == "tentative" or any(k in low for k in _TENTATIVE_KEYWORDS):
            target_status = "tentative"
        elif subcmd == "activate" or any(k in low for k in _ACTIVATE_KEYWORDS):
            target_status = "active"

        if target_status is not None:
            return self._execute_status_change(
                db,
                raw_instruction=raw_instruction,
                body=body,
                target_status=target_status,
                source_client=source_client,
            )

        # 4. Optional LLM planner hook (receives scrubbed instruction + candidate summary)
        if llm_planner_fn is not None:
            scrubbed_inst, _ = self.policy.scrub_outbound_payload(body)
            cands = self.organizer.hybrid_graph_retrieve(
                db,
                query=body,
                limit=6,
                hops=0,
                include_secrets=False,
                include_archived=False,
            )
            plan = llm_planner_fn(str(scrubbed_inst), cands.get("nodes") or [])
            if isinstance(plan, dict) and plan.get("intent") == "archive":
                return self._plan_removal(
                    db,
                    raw_instruction,
                    str(plan.get("topic") or body),
                    conversation_id=conversation_id,
                )

        # 5. General knowledge update / add through Phase 7.2 3-stage reconciliation gate
        return self._execute_add_or_reconcile(
            db,
            raw_instruction=raw_instruction,
            body=body,
            source_client=source_client,
        )

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _plan_removal(
        self,
        db: Session,
        raw_instruction: str,
        body: str,
        *,
        conversation_id: int | None = None,
    ) -> dict[str, Any]:
        """Match Layer 1 + Layer 2 nodes related to the removal topic without mutating SQLite."""
        tokens = [
            t.lower()
            for t in re.findall(r"[a-z0-9_]+", body.lower())
            if len(t) >= 3 and t.lower() not in _REMOVAL_FILLER
        ]
        topic_query = " ".join(tokens) if tokens else body
        topic_tokens = set(tokens)

        all_active = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")), KBNode.node_type != "self")
            .all()
        )
        nodes_by_id = {n.id: n for n in all_active}

        matched: dict[str, tuple[KBNode, str]] = {}

        # A. Direct keyword match on title / summary / canonical_key
        for n in all_active:
            hay = f"{n.title} {n.summary or ''} {n.canonical_key}".lower()
            hits = [t for t in topic_tokens if t in hay]
            if hits:
                matched[n.id] = (n, f"Matched topic keyword(s): {', '.join(sorted(hits))}")

        # B. BrainGateway semantic search (including Layer 2 execution nodes) filtered by topic relevance
        if topic_query.strip():
            res = self.gateway.query(
                db,
                query=topic_query,
                limit=8,
                hops=1,
                include_secrets=False,
                include_archived=False,
                include_sleeping=True,
                layer_scope="all",
                explicit_intent=INTENT_SEMANTIC_RECALL,
            ).to_dict()
            for item in res.get("nodes") or []:
                nid = item["id"]
                node = nodes_by_id.get(nid)
                if node is None or nid in matched:
                    continue
                hay = f"{node.title} {node.summary or ''} {node.canonical_key}".lower()
                if any(t in hay for t in topic_tokens):
                    matched[nid] = (node, f"Hybrid semantic match (score={item.get('score', 0):.2f})")

        # C. 1-hop expansion from matched project/hub nodes to capture linked Layer 2 goals/tasks/facts
        matched_hub_ids = [
            nid for nid, (n, _) in matched.items() if n.node_type in ("project", "goal", "concept")
        ]
        if matched_hub_ids:
            edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    or_(
                        KBEdge.source_node_id.in_(matched_hub_ids),
                        KBEdge.target_node_id.in_(matched_hub_ids),
                    ),
                )
                .all()
            )
            for e in edges:
                hub_id = e.source_node_id if e.source_node_id in matched_hub_ids else e.target_node_id
                other_id = e.target_node_id if hub_id == e.source_node_id else e.source_node_id
                other = nodes_by_id.get(other_id)
                if other is None or other_id in matched:
                    continue
                # Never pull in unrelated project hubs or identity root via shared edges
                if other.node_type in ("self", "project", "identity", "person"):
                    continue
                hub_title = matched[hub_id][0].title
                matched[other_id] = (other, f"Linked to '{hub_title}' via {e.relation_type}")

        if not matched:
            return {
                "ok": True,
                "state": "noop",
                "plan_id": None,
                "instruction": raw_instruction,
                "summary": f"No active knowledge nodes matched '{topic_query}'. Nothing was modified.",
                "proposed_actions": [],
                "changes": [],
                "undo_token": None,
            }

        proposed_actions: list[dict[str, Any]] = []
        # Sort projects first, then goals/tasks/facts
        type_order = {"project": 0, "goal": 1, "priority": 2, "task": 3, "handoff": 4}
        ordered = sorted(
            matched.values(),
            key=lambda pair: (type_order.get(pair[0].node_type, 5), pair[0].title.lower()),
        )
        for node, reason in ordered:
            proposed_actions.append(
                {
                    "node_id": node.id,
                    "canonical_key": node.canonical_key,
                    "node_type": node.node_type,
                    "layer": self.ontology.get_layer(node.node_type),
                    "title": node.title,
                    "summary": _screen_safe_text(node.summary or "", node.sensitivity, self.policy)[:180],
                    "current_status": node.status,
                    "action": "archive",
                    "reason": reason,
                    "selected": True,
                }
            )

        plan_id = uuid4().hex[:16]
        _save_plan_token(
            db,
            "plan",
            plan_id,
            {
                "plan_id": plan_id,
                "instruction": raw_instruction,
                "topic": topic_query,
                "proposed_actions": proposed_actions,
            },
        )

        summary_text = (
            f"Found {len(proposed_actions)} node(s) related to '{topic_query}'. "
            "Review and confirm which items to soft-archive (reversible via Undo)."
        )
        try:
            from app.services.approval_broker import approval_broker

            approval_broker.register_approval(
                kind="memory_plan",
                summary=summary_text,
                approval_id=plan_id,
                conversation_id=conversation_id,
                proposed_actions=proposed_actions,
                expires_in_s=_PLAN_TTL_SECONDS,
                source="memory_cmd",
            )
        except Exception:
            pass

        return {
            "ok": True,
            "state": "confirmation_required",
            "plan_id": plan_id,
            "instruction": raw_instruction,
            "summary": summary_text,
            "proposed_actions": proposed_actions,
            "changes": [],
            "undo_token": None,
        }

    def _execute_switch_update(
        self,
        db: Session,
        *,
        raw_instruction: str,
        old_val: str,
        new_val: str,
        source_client: str,
    ) -> dict[str, Any]:
        """Update existing node(s) matching `old_val` in-place to `new_val` with history + undo token."""
        old_re = _flexible_term_regex(old_val)
        active_nodes = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")), KBNode.node_type != "self")
            .all()
        )
        targets = [
            n
            for n in active_nodes
            if old_re.search(n.title or "") or old_re.search(n.summary or "")
        ]

        if not targets:
            # Fallback hybrid retrieval for the old value
            res = self.organizer.hybrid_graph_retrieve(
                db,
                query=old_val,
                limit=3,
                hops=0,
                include_secrets=False,
                include_archived=False,
            )
            for hit in res.get("nodes") or []:
                if hit.get("node_type") in ("self", "project"):
                    continue
                found = db.query(KBNode).filter(KBNode.id == hit["id"]).first()
                if found is not None:
                    targets.append(found)
                    break

        if not targets:
            return self._execute_add_or_reconcile(
                db,
                raw_instruction=raw_instruction,
                body=f"Switched from {old_val} to {new_val}",
                source_client=source_client,
            )

        snapshots: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []

        # Preserve hyphenated slug style if the matched token was hyphenated (e.g. gemini-3.8-flash -> gemini-4)
        def _replace_preserving_style(text_val: str) -> str:
            def _sub(match: re.Match[str]) -> str:
                matched_str = match.group(0)
                if "-" in matched_str and " " in new_val:
                    return re.sub(r"\s+", "-", new_val.strip())
                return new_val.strip()

            return old_re.sub(_sub, text_val)

        with begin_immediate_write(db):
            for node in targets:
                snapshots.append(_snapshot_node(node))
                prev_title = node.title
                prev_summary = node.summary or ""
                new_title = _replace_preserving_style(prev_title)
                new_summary = _replace_preserving_style(prev_summary)
                if new_title == prev_title and new_summary == prev_summary:
                    new_summary = f"{prev_summary} (Updated to {new_val})".strip()

                updated = self.organizer.update_node_in_place_with_history(
                    db,
                    node,
                    new_title,
                    new_summary,
                    source_client=source_client,
                    reason=raw_instruction,
                )
                changes.append(
                    {
                        "node_id": updated.id,
                        "canonical_key": updated.canonical_key,
                        "node_type": updated.node_type,
                        "title": updated.title,
                        "action": "UPDATED",
                        "before": _screen_safe_text(prev_title, updated.sensitivity, self.policy),
                        "after": _screen_safe_text(updated.title, updated.sensitivity, self.policy),
                    }
                )

        undo_token = uuid4().hex[:16]
        _save_plan_token(
            db,
            "undo",
            undo_token,
            {
                "undo_token": undo_token,
                "snapshots": snapshots,
            },
        )

        return {
            "ok": True,
            "state": "applied",
            "plan_id": None,
            "instruction": raw_instruction,
            "summary": f"Memory Updated · {len(changes)} node(s) switched from '{old_val}' to '{new_val}'.",
            "changes": changes,
            "proposed_actions": [],
            "undo_token": undo_token,
        }

    def _execute_status_change(
        self,
        db: Session,
        *,
        raw_instruction: str,
        body: str,
        target_status: str,
        source_client: str,
    ) -> dict[str, Any]:
        """Set a project or entity to sleeping | tentative | active immediately with undo token."""
        body_low = body.lower()
        all_active = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")), KBNode.node_type != "self")
            .all()
        )

        # 1. Prefer exact project hub match mentioned in instruction (e.g. "nexus" -> project:nexus)
        target_node: KBNode | None = None
        projects = [n for n in all_active if n.node_type == "project"]
        for p in projects:
            slug = p.canonical_key.split(":", 1)[-1].lower()
            title_low = (p.title or "").lower()
            if (len(slug) >= 3 and re.search(rf"\b{re.escape(slug)}\b", body_low)) or (
                len(title_low) >= 3 and re.search(rf"\b{re.escape(title_low)}\b", body_low)
            ):
                target_node = p
                break

        # 2. Match any other non-archived node whose title appears in instruction
        if target_node is None:
            for n in all_active:
                title_low = (n.title or "").strip().lower()
                if len(title_low) >= 3 and re.search(rf"\b{re.escape(title_low)}\b", body_low):
                    target_node = n
                    break

        # 3. Hybrid search fallback
        if target_node is None:
            res = self.organizer.hybrid_graph_retrieve(
                db,
                query=body,
                limit=3,
                hops=0,
                include_secrets=False,
                include_archived=False,
                include_sleeping=True,
            )
            for hit in res.get("nodes") or []:
                if hit.get("node_type") != "self":
                    target_node = db.query(KBNode).filter(KBNode.id == hit["id"]).first()
                    if target_node is not None:
                        break

        if target_node is None:
            return {
                "ok": False,
                "state": "noop",
                "plan_id": None,
                "instruction": raw_instruction,
                "summary": f"Could not find an active node matching '{body}'.",
                "changes": [],
                "proposed_actions": [],
                "undo_token": None,
            }

        snapshots: list[dict[str, Any]] = [_snapshot_node(target_node)]
        # Capture snapshots of Layer 2 execution children that sleeping a project will pause
        if target_node.node_type == "project" and target_status == "sleeping":
            exec_types = ("task", "priority", "goal", "handoff", "blocker")
            p_edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    or_(KBEdge.source_node_id == target_node.id, KBEdge.target_node_id == target_node.id),
                )
                .all()
            )
            nb_ids = {
                e.target_node_id if e.source_node_id == target_node.id else e.source_node_id
                for e in p_edges
            }
            if nb_ids:
                for en in (
                    db.query(KBNode)
                    .filter(
                        KBNode.id.in_(nb_ids),
                        KBNode.node_type.in_(exec_types),
                        KBNode.status.in_(("active", "pending", "in_progress")),
                    )
                    .all()
                ):
                    snapshots.append(_snapshot_node(en))

        prev_status = target_node.status
        with begin_immediate_write(db):
            self.organizer.curate_node(
                db,
                target_node.id,
                action="set_status",
                status=target_status,
                reason=raw_instruction,
                source_client=source_client,
            )

        undo_token = uuid4().hex[:16]
        _save_plan_token(
            db,
            "undo",
            undo_token,
            {
                "undo_token": undo_token,
                "snapshots": snapshots,
            },
        )

        action_badge = target_status.upper()
        change = {
            "node_id": target_node.id,
            "canonical_key": target_node.canonical_key,
            "node_type": target_node.node_type,
            "title": target_node.title,
            "action": action_badge,
            "before": prev_status,
            "after": target_status,
        }
        return {
            "ok": True,
            "state": "applied",
            "plan_id": None,
            "instruction": raw_instruction,
            "summary": f"Lifecycle Updated · '{target_node.title}' set to {target_status}.",
            "changes": [change],
            "proposed_actions": [],
            "undo_token": undo_token,
        }

    def _execute_add_or_reconcile(
        self,
        db: Session,
        *,
        raw_instruction: str,
        body: str,
        source_client: str,
    ) -> dict[str, Any]:
        """Route freeform memory statements through Phase 7.2 3-stage reconciliation gate."""
        existing_ids_before = {nid for (nid,) in db.query(KBNode.id).all()}
        with begin_immediate_write(db):
            res = self.gateway.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    source_client=source_client,
                    raw_content=body,
                ),
            )

        created_ids = [nid for nid in res.node_ids if nid not in existing_ids_before]
        snapshots = [{"node_id": nid, "created_new": True} for nid in created_ids]
        changes: list[dict[str, Any]] = []
        for nid in res.node_ids:
            n = db.query(KBNode).filter(KBNode.id == nid).first()
            if n is None or n.node_type in ("self", "project"):
                continue
            action_label = "ADDED" if nid in created_ids else (
                "MERGED" if res.reconciliation_stats.get("merged", 0) > 0 else "UPDATED"
            )
            changes.append(
                {
                    "node_id": n.id,
                    "canonical_key": n.canonical_key,
                    "node_type": n.node_type,
                    "title": n.title,
                    "action": action_label,
                    "before": None,
                    "after": _screen_safe_text(n.summary or n.title, n.sensitivity, self.policy)[:160],
                }
            )

        undo_token = uuid4().hex[:16] if snapshots else None
        if undo_token:
            _save_plan_token(
                db,
                "undo",
                undo_token,
                {
                    "undo_token": undo_token,
                    "snapshots": snapshots,
                },
            )

        return {
            "ok": True,
            "state": "applied",
            "plan_id": None,
            "instruction": raw_instruction,
            "summary": f"Memory Saved · {len(changes) or 1} node(s) processed.",
            "changes": changes,
            "proposed_actions": [],
            "reconciliation_stats": res.reconciliation_stats,
            "undo_token": undo_token,
        }

    # ------------------------------------------------------------------
    # Confirm / Cancel / Undo
    # ------------------------------------------------------------------

    def confirm_memory_plan(
        self,
        db: Session,
        plan_id: str,
        *,
        selected_node_ids: list[str] | None = None,
        source_client: str = "iris_chat",
    ) -> dict[str, Any]:
        """Commit confirmed soft-archive removals and return applied receipt + undo token."""
        plan = _pop_plan_token(db, "plan", plan_id)
        if plan is None:
            raise ValueError(f"Memory plan '{plan_id}' not found or expired.")

        proposed = plan.get("proposed_actions") or []
        allowed_ids = {p["node_id"] for p in proposed}
        if selected_node_ids is not None:
            target_ids = [nid for nid in selected_node_ids if nid in allowed_ids]
        else:
            target_ids = [p["node_id"] for p in proposed if p.get("selected", True)]

        if not target_ids:
            return {
                "ok": True,
                "state": "cancelled",
                "plan_id": plan_id,
                "instruction": plan.get("instruction", ""),
                "summary": "No nodes selected; nothing was archived.",
                "changes": [],
                "proposed_actions": [],
                "undo_token": None,
            }

        snapshots: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []

        with begin_immediate_write(db):
            for nid in target_ids:
                node = db.query(KBNode).filter(KBNode.id == nid).first()
                if node is None or node.status == "archived":
                    continue
                snapshots.append(_snapshot_node(node))
                prev_status = node.status
                self.organizer.curate_node(
                    db,
                    node.id,
                    action="set_status",
                    status="archived",
                    reason=plan.get("instruction") or "Confirmed /memory archive",
                    source_client=source_client,
                )
                changes.append(
                    {
                        "node_id": node.id,
                        "canonical_key": node.canonical_key,
                        "node_type": node.node_type,
                        "title": node.title,
                        "action": "ARCHIVED",
                        "before": prev_status,
                        "after": "archived",
                    }
                )

        undo_token = uuid4().hex[:16]
        _save_plan_token(
            db,
            "undo",
            undo_token,
            {
                "undo_token": undo_token,
                "snapshots": snapshots,
            },
        )

        return {
            "ok": True,
            "state": "applied",
            "plan_id": plan_id,
            "instruction": plan.get("instruction", ""),
            "summary": f"Archived · {len(changes)} node(s) removed from active memory.",
            "changes": changes,
            "proposed_actions": [],
            "undo_token": undo_token,
        }

    def cancel_memory_plan(self, plan_id: str, db: Session | None = None) -> dict[str, Any]:
        _prune_expired()
        _PENDING_PLANS.pop(plan_id, None)
        if db is not None:
            _delete_plan_token(db, "plan", plan_id)
        return {
            "ok": True,
            "state": "cancelled",
            "plan_id": plan_id,
            "summary": "Cancelled. No memory nodes were modified.",
            "changes": [],
            "proposed_actions": [],
            "undo_token": None,
        }

    def undo_memory_action(self, db: Session, undo_token: str) -> dict[str, Any]:
        """Revert an applied /memory action cleanly, restoring exact prior fields and history."""
        record = _pop_plan_token(db, "undo", undo_token)
        if record is None:
            raise ValueError(f"Undo token '{undo_token}' not found or already reverted.")

        snapshots = list(record.get("snapshots") or [])
        reverted: list[dict[str, Any]] = []
        now = utcnow()

        with begin_immediate_write(db):
            for snap in reversed(snapshots):
                node = db.query(KBNode).filter(KBNode.id == snap["node_id"]).first()
                if node is None:
                    continue
                if snap.get("created_new"):
                    node.status = "archived"
                    node.updated_at = now
                    _sync_node_fts(db, node)
                    reverted.append(
                        {"node_id": node.id, "title": node.title, "restored_status": "archived"}
                    )
                    continue

                node.title = snap["title"]
                node.summary = snap["summary"]
                node.status = snap["status"]
                if snap.get("source_client"):
                    node.source_client = snap["source_client"]

                attrs = _loads_safe(node.attributes_json, {})
                hist = attrs.get("history")
                if isinstance(hist, list):
                    prev_len = int(snap.get("history_len", len(hist)))
                    attrs["history"] = hist[:prev_len]
                    node.attributes_json = json.dumps(attrs, default=str)

                aliases = _loads_safe(node.aliases_json, [])
                embed_input = f"{node.node_type} {node.title} {node.summary} {' '.join(str(a) for a in aliases)}"
                node.embedding_blob = self.organizer.embeddings.embed_text(embed_input)
                node.embedding_dim = self.organizer.embeddings.dim
                node.updated_at = now
                db.flush()
                _sync_node_fts(db, node)

                reverted.append(
                    {
                        "node_id": node.id,
                        "canonical_key": node.canonical_key,
                        "title": node.title,
                        "restored_status": node.status,
                    }
                )

        return {
            "ok": True,
            "state": "reverted",
            "reverted_count": len(reverted),
            "summary": f"Reverted · Restored {len(reverted)} node(s) to previous state.",
            "changes": reverted,
            "undo_token": None,
        }


default_memory_command_engine = MemoryCommandEngine()
