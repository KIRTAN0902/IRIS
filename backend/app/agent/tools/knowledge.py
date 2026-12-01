"""Compact 3-tool Knowledge Base interface for IRIS Core and authorised coworkers.

Exposes **at most 3 knowledge tools** (`search_knowledge`, `manage_knowledge`,
`vault_note`) to prevent tool-schema bloat while supporting full read, write,
supersession, archival, entity deduplication, contradiction review, and
Markdown Vault note management.

Invariants:
- All reads and writes enforce ``app.knowledge.permissions`` principal checks
  and credential redaction (``contains_credential`` / ``redact_credentials``).
- ``manage_knowledge(action="capture")`` persists the raw claim and updates the
  local ``HashEmbeddingProvider`` index synchronously (~5–10 ms, zero LLM calls)
  so the fact is immediately searchable on the very next turn, while queueing
  deeper LLM graph extraction/consolidation asynchronously.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import RiskLevel, Tool, VerificationStrategy
from app.knowledge.embeddings import embedding_service
from app.knowledge.jobs import enqueue_job
from app.knowledge.markdown_sync import MarkdownSyncError, markdown_sync
from app.knowledge.permissions import build_permission_context, record_denial
from app.knowledge.retrieval import knowledge_retrieval
from app.knowledge.service import KnowledgeError, knowledge_service
from app.knowledge.types import (
    ClaimType,
    JobType,
    NodeType,
    VerificationStatus,
    classify_sensitivity,
    contains_credential,
    max_sensitivity,
    redact_credentials,
)
from app.models.knowledge import KnowledgeClaim, KnowledgeNode, KnowledgeSource
from app.models.user import User

_DOMAIN_TO_CATEGORIES: dict[str, list[str]] = {
    "startup": ["projects", "decisions", "goals"],
    "internship": ["projects", "learning", "decisions", "work"],
    "college": ["learning", "goals"],
    "personal": ["personal", "experiences", "goals"],
}

_VALID_CLAIM_TYPES = {item.value for item in ClaimType}
_VALID_NODE_TYPES = {item.value for item in NodeType}


def _resolve_folder_category(pillar: str | None, node_type: str, claim_type: str) -> str:
    p = (pillar or "").strip().lower()
    if p == "startup":
        return "decisions" if claim_type == ClaimType.DECISION.value else "projects"
    if p == "college":
        return "goals" if node_type == NodeType.GOAL.value else "learning"
    if p == "internship":
        return "work"
    if p == "personal":
        return "personal"
    if node_type == NodeType.GOAL.value:
        return "goals"
    if claim_type == ClaimType.DECISION.value or node_type == NodeType.DECISION.value:
        return "decisions"
    if node_type == NodeType.PROJECT.value:
        return "projects"
    if node_type == NodeType.PREFERENCE.value:
        return "personal"
    return "general"


def _infer_node_and_claim_type(
    text: str,
    *,
    claim_type: str | None,
    node_type: str | None,
) -> tuple[str, str]:
    nt = (node_type or "").strip().lower()
    ct = (claim_type or "").strip().lower()
    if nt not in _VALID_NODE_TYPES:
        lower = text.lower()
        if any(w in lower for w in ("prefer", "always ", "never ", "my preference", "tone", "style")):
            nt = NodeType.PREFERENCE.value
        elif any(w in lower for w in ("decided", "decision", "switched to", "migrated to", "chose ")):
            nt = NodeType.DECISION.value
        elif any(w in lower for w in ("my goal", "objective", "target is", "aim to")):
            nt = NodeType.GOAL.value
        else:
            nt = NodeType.TOPIC.value
    if ct not in _VALID_CLAIM_TYPES:
        if nt == NodeType.DECISION.value:
            ct = ClaimType.DECISION.value
        else:
            ct = ClaimType.FACT.value
    return nt, ct


# --- Tool 1: search_knowledge -------------------------------------------------


class SearchKnowledgeParams(BaseModel):
    query: str = Field(
        "",
        max_length=500,
        description="Search query across claims and Vault notes. Leave empty or pass 'overview' for a KB summary.",
    )
    domain: str | None = Field(
        None,
        max_length=60,
        description="Optional domain/pillar filter: startup, internship, college, personal, projects, decisions, goals, learning.",
    )
    limit: int = Field(8, ge=1, le=20, description="Maximum number of authorised results.")
    include_history: bool = Field(False, description="Include superseded historical claims.")


class SearchKnowledgeTool(Tool):
    name = "search_knowledge"
    description = (
        "Search the user's Knowledge Base (entities, verified claims, decisions, preferences, "
        "goals, and Markdown Vault notes) with provenance. Pass an empty query or 'overview' "
        "to get a high-level knowledge summary and open review count."
    )
    parameters_schema = SearchKnowledgeParams
    risk_level = RiskLevel.READ_ONLY
    read_only = True
    category = "knowledge"

    def __init__(self, principal: str = "iris_core") -> None:
        self.principal = principal

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        query = (kwargs.get("query") or "").strip()
        domain = (kwargs.get("domain") or "").strip().lower() or None
        limit = int(kwargs.get("limit") or 8)
        include_history = bool(kwargs.get("include_history", False))

        if not query or query.lower() in {"overview", "summary", "all"}:
            data = knowledge_service.overview(db, user.id, principal=self.principal)
            claims = [
                {
                    "claim_id": claim.id,
                    "node": claim.node.canonical_name if claim.node else None,
                    "claim": redact_credentials(claim.claim_text),
                    "type": claim.claim_type,
                    "verification": claim.verification_status,
                }
                for claim in data["recent_claims"][:limit]
            ]
            nodes = [
                {"node_id": node.id, "name": node.canonical_name, "type": node.node_type}
                for node in data["recent_nodes"][:limit]
            ]
            notes = [
                {"note_id": n.id, "title": n.title, "path": n.storage_path}
                for n in markdown_sync.list_notes(db, user_id=user.id, limit=min(limit, 8))
            ]
            return ToolResult(
                tool_name=self.name,
                success=True,
                data={
                    "mode": "overview",
                    "totals": data["totals"],
                    "recent_nodes": nodes,
                    "recent_claims": claims,
                    "recent_notes": notes,
                    "open_reviews": len(data["reviews"]),
                },
                summary=(
                    f"Knowledge base: {data['totals']['nodes']} entities, "
                    f"{data['totals']['claims']} active claims, "
                    f"{len(notes)} Vault note(s), {len(data['reviews'])} open review(s)."
                ),
            )

        categories = _DOMAIN_TO_CATEGORIES.get(domain, [domain]) if domain else None
        result = knowledge_retrieval.search(
            db,
            user_id=user.id,
            query=query,
            principal=self.principal,
            limit=limit,
            categories=categories,
            include_history=include_history,
        )
        # If strict domain category filter missed (e.g. claim filed under 'general'), retry broadly.
        if not result["results"] and categories:
            result = knowledge_retrieval.search(
                db,
                user_id=user.id,
                query=f"{domain} {query}".strip(),
                principal=self.principal,
                limit=limit,
                include_history=include_history,
            )

        claims = [
            {
                "claim_id": item["claim_id"],
                "node_id": item["node_id"],
                "node": item["node_name"],
                "claim": redact_credentials(item["claim_text"]),
                "type": item["claim_type"],
                "verification": item["verification_status"],
                "confidence": item["confidence"],
                "source": item["source"]["ref"] if item.get("source") else None,
            }
            for item in result["results"]
        ]

        # Also surface matching Markdown Vault notes (respecting node permissions).
        permission = build_permission_context(db, user.id, self.principal)
        matched_notes: list[dict[str, Any]] = []
        for note in markdown_sync.list_notes(db, user_id=user.id, query=query, limit=min(limit, 5)):
            if note.node_id:
                linked_node = (
                    db.query(KnowledgeNode)
                    .filter(KnowledgeNode.id == note.node_id, KnowledgeNode.user_id == user.id)
                    .first()
                )
                if linked_node and not permission.can_read(
                    sensitivity=linked_node.sensitivity,
                    access_level=linked_node.access_level,
                    node_type=linked_node.node_type,
                    node_id=linked_node.id,
                ):
                    record_denial(self.principal, "note_search")
                    continue
            matched_notes.append(
                {
                    "note_id": note.id,
                    "title": note.title,
                    "path": note.storage_path,
                    "node_id": note.node_id,
                }
            )

        return ToolResult(
            tool_name=self.name,
            success=True,
            data={
                "claims": claims,
                "notes": matched_notes,
                "count": len(claims),
                "note_count": len(matched_notes),
            },
            summary=(
                f"Found {len(claims)} claim(s) and {len(matched_notes)} Vault note(s) for '{query}'."
                if (claims or matched_notes)
                else f"No authorised knowledge matched '{query}'."
            ),
        )


# --- Tool 2: manage_knowledge -------------------------------------------------


class ManageKnowledgeParams(BaseModel):
    action: Literal["capture", "supersede", "archive", "merge", "resolve_review"] = Field(
        ...,
        description=(
            "Mutation action: 'capture' (save & immediately index a fact/preference/decision/goal), "
            "'supersede' (replace an outdated claim preserving history), "
            "'archive' (soft-archive a claim or entity), "
            "'merge' (deduplicate source entity into target entity), or "
            "'resolve_review' (list open contradictions when review_id is omitted, or resolve one)."
        ),
    )
    text: str | None = Field(
        None,
        max_length=8000,
        description="Fact/preference/decision/goal text for 'capture' or replacement text for 'supersede'.",
    )
    title: str | None = Field(
        None,
        max_length=200,
        description="Optional short entity/topic name for 'capture' or 'supersede'.",
    )
    claim_type: str | None = Field(
        None,
        description="Optional claim type: fact, decision, observation, experience, understanding, inference.",
    )
    node_type: str | None = Field(
        None,
        description="Optional entity type: preference, decision, goal, project, person, topic, concept.",
    )
    pillar: str | None = Field(
        None,
        description="Optional operator pillar: startup, internship, college, personal.",
    )
    pinned: bool = Field(
        False,
        description="Pin this item to the Standing Operator Profile.",
    )
    claim_id: str | None = Field(
        None,
        description="Target claim ID for 'supersede' or 'archive'.",
    )
    node_id: str | None = Field(
        None,
        description="Target entity ID (or name) for 'archive', or duplicate source entity for 'merge'.",
    )
    target_node_id: str | None = Field(
        None,
        description="Canonical target entity ID (or name) for 'merge'.",
    )
    review_id: str | None = Field(
        None,
        description="Review ID for 'resolve_review'. Omit to list open contradictions.",
    )
    resolution: Literal["resolved", "dismissed"] = Field(
        "resolved",
        description="Outcome when resolving a review.",
    )
    winning_claim_id: str | None = Field(
        None,
        description="Claim ID to keep/verify when resolving a contradiction review.",
    )
    losing_claim_id: str | None = Field(
        None,
        description="Outdated claim ID to supersede when resolving a contradiction review.",
    )
    reason: str | None = Field(
        None,
        max_length=500,
        description="Short reason for supersession, archival, or review resolution.",
    )


class ManageKnowledgeTool(Tool):
    name = "manage_knowledge"
    description = (
        "Actively manage the user's Knowledge Base: capture new facts/preferences/decisions/goals "
        "(immediately indexed and searchable with zero LLM delay), supersede outdated claims with "
        "temporal history, archive stale items, merge duplicate entities, or list/resolve "
        "contradiction reviews."
    )
    parameters_schema = ManageKnowledgeParams
    risk_level = RiskLevel.ORDINARY_WRITE
    verification_strategy = VerificationStrategy.DB_CHECK
    read_only = False
    category = "knowledge"

    def __init__(self, principal: str = "iris_core") -> None:
        self.principal = principal

    def _check_write_permission(self, db: Session, user: User) -> ToolResult | None:
        permission = build_permission_context(db, user.id, self.principal)
        if not permission.can_write():
            record_denial(self.principal, "knowledge_write")
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=f"Principal '{self.principal}' is not permitted to mutate the knowledge base.",
                summary="Knowledge write denied by principal policy.",
            )
        return None

    def _resolve_node_ref(self, db: Session, user_id: int, ref: str) -> KnowledgeNode | None:
        node = knowledge_service.get_node(db, user_id, ref, principal="user")
        if node is not None:
            return node
        return knowledge_service.find_node(db, user_id, ref)

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        action = str(kwargs["action"]).strip().lower()

        # Listing open reviews is read-only; every other branch requires write authorization.
        if action == "resolve_review" and not kwargs.get("review_id"):
            reviews = knowledge_service.list_reviews(db, user.id, status="open", limit=20)
            items = [
                {
                    "review_id": r.id,
                    "review_type": r.review_type,
                    "target_type": r.target_type,
                    "target_id": r.target_id,
                    "reason": r.reason,
                    "details": r.details,
                }
                for r in reviews
            ]
            return ToolResult(
                tool_name=self.name,
                success=True,
                data={"action": "resolve_review", "pending_reviews": items, "count": len(items)},
                summary=(
                    f"Found {len(items)} open knowledge review(s) needing resolution."
                    if items
                    else "No open knowledge contradictions or reviews."
                ),
            )

        denied = self._check_write_permission(db, user)
        if denied is not None:
            return denied

        if action == "capture":
            return self._handle_capture(db, user, kwargs)
        if action == "supersede":
            return self._handle_supersede(db, user, kwargs)
        if action == "archive":
            return self._handle_archive(db, user, kwargs)
        if action == "merge":
            return self._handle_merge(db, user, kwargs)
        if action == "resolve_review":
            return self._handle_resolve_review(db, user, kwargs)

        return ToolResult(
            tool_name=self.name,
            success=False,
            error=f"Unsupported manage_knowledge action '{action}'.",
        )

    def _handle_capture(self, db: Session, user: User, kwargs: dict[str, Any]) -> ToolResult:
        raw_text = (kwargs.get("text") or "").strip()
        if len(raw_text) < 2:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="'text' is required for manage_knowledge(action='capture').",
            )
        if contains_credential(raw_text):
            sanitized = redact_credentials(raw_text)
            if sanitized == "[REDACTED_CREDENTIAL]":
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error="Refused to store raw secret/credential in the knowledge base.",
                )
            raw_text = sanitized

        node_type, claim_type = _infer_node_and_claim_type(
            raw_text,
            claim_type=kwargs.get("claim_type"),
            node_type=kwargs.get("node_type"),
        )
        pillar = (kwargs.get("pillar") or "").strip().lower() or None
        folder_category = _resolve_folder_category(pillar, node_type, claim_type)
        title = (kwargs.get("title") or raw_text[:80]).strip()
        sensitivity = classify_sensitivity(raw_text, node_type)

        source = knowledge_service.register_source(
            db,
            user_id=user.id,
            source_type="user_explicit",
            source_ref=f"user_explicit:{abs(hash((title, raw_text))) & 0xFFFFFFFF:x}",
            title=title,
            content=raw_text,
            metadata={"actor": self.principal, "pillar": pillar} if pillar else {"actor": self.principal},
            sensitivity=sensitivity,
        )
        node, _ = knowledge_service.resolve_node(
            db,
            user_id=user.id,
            name=title,
            node_type=node_type,
            sensitivity=sensitivity,
        )
        metadata: dict[str, Any] = {"actor": self.principal}
        if pillar:
            metadata["pillar"] = pillar
        if kwargs.get("pinned"):
            metadata["pinned"] = True

        claim, created = knowledge_service.create_claim(
            db,
            user_id=user.id,
            node=node,
            text=raw_text,
            claim_type=claim_type,
            category=folder_category,
            confidence=0.95,
            verification_status=VerificationStatus.USER_STATED.value,
            source_id=source.id,
            sensitivity=sensitivity,
            metadata=metadata,
            extraction_method="direct_capture",
            evidence_text=raw_text,
        )
        # Synchronously index in HashEmbeddingProvider (~1 ms, zero LLM calls) so it is
        # immediately searchable on the very next turn.
        embedding_service.upsert(
            db,
            user_id=user.id,
            knowledge_type="claim",
            knowledge_id=claim.id,
            text=f"{node.canonical_name}: {claim.claim_text}",
        )
        # Queue deeper LLM graph extraction & consolidation asynchronously (non-blocking).
        job = enqueue_job(
            db,
            user_id=user.id,
            job_type=JobType.EXTRACT_KNOWLEDGE.value,
            payload={"source_id": source.id, "text": raw_text, "origin": "user"},
            idempotency_key=f"extract:{source.id}",
            priority=60,
        )
        db.commit()
        return ToolResult(
            tool_name=self.name,
            success=True,
            data={
                "action": "capture",
                "claim_id": claim.id,
                "node_id": node.id,
                "source_id": source.id,
                "job_id": job.id,
                "created": created,
                "node_type": node.node_type,
                "claim_type": claim.claim_type,
                "category": claim.category,
            },
            summary=f"Captured and indexed immediately under '{node.canonical_name}' ({claim.claim_type}).",
        )

    def _handle_supersede(self, db: Session, user: User, kwargs: dict[str, Any]) -> ToolResult:
        claim_id = (kwargs.get("claim_id") or "").strip()
        new_text = (kwargs.get("text") or "").strip()
        if not claim_id or not new_text:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Both 'claim_id' and replacement 'text' are required for action='supersede'.",
            )
        if contains_credential(new_text):
            sanitized = redact_credentials(new_text)
            if sanitized == "[REDACTED_CREDENTIAL]":
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error="Refused to store raw secret/credential in replacement claim.",
                )
            new_text = sanitized

        old = knowledge_service.get_claim(db, user.id, claim_id, principal="user")
        if old is None:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=f"Claim '{claim_id}' was not found.",
            )
        node = old.node or knowledge_service.get_node(db, user.id, old.node_id, principal="user")
        if node is None:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Parent knowledge entity for claim was not found.",
            )

        source = knowledge_service.register_source(
            db,
            user_id=user.id,
            source_type="user_explicit",
            source_ref=f"supersede:{old.id}:{abs(hash(new_text)) & 0xFFFFFFFF:x}",
            title=kwargs.get("title") or node.canonical_name,
            content=new_text,
            metadata={"supersedes_claim_id": old.id, "actor": self.principal},
            sensitivity=old.sensitivity,
        )
        new_meta = dict(old.metadata_json or {})
        if kwargs.get("pillar"):
            new_meta["pillar"] = str(kwargs["pillar"]).strip().lower()
        if kwargs.get("pinned"):
            new_meta["pinned"] = True
        claim_type = (
            kwargs["claim_type"].strip().lower()
            if kwargs.get("claim_type") and kwargs["claim_type"].strip().lower() in _VALID_CLAIM_TYPES
            else old.claim_type
        )
        new_claim, _ = knowledge_service.create_claim(
            db,
            user_id=user.id,
            node=node,
            text=new_text,
            claim_type=claim_type,
            category=old.category,
            confidence=0.95,
            verification_status=VerificationStatus.USER_STATED.value,
            source_id=source.id,
            sensitivity=old.sensitivity,
            access_level=old.access_level,
            metadata=new_meta,
            extraction_method="direct_supersede",
            evidence_text=new_text,
        )
        superseded = knowledge_service.supersede_claim(
            db,
            user.id,
            old.id,
            new_claim.id,
            reason=kwargs.get("reason") or "Updated by operator",
            actor=self.principal,
        )
        embedding_service.upsert(
            db,
            user_id=user.id,
            knowledge_type="claim",
            knowledge_id=new_claim.id,
            text=f"{node.canonical_name}: {new_claim.claim_text}",
        )
        db.commit()
        return ToolResult(
            tool_name=self.name,
            success=True,
            data={
                "action": "supersede",
                "old_claim_id": old.id,
                "new_claim_id": new_claim.id,
                "valid_until": superseded.valid_until.isoformat() if superseded and superseded.valid_until else None,
            },
            summary=f"Superseded claim '{old.id}' with updated claim under '{node.canonical_name}'.",
        )

    def _handle_archive(self, db: Session, user: User, kwargs: dict[str, Any]) -> ToolResult:
        claim_id = (kwargs.get("claim_id") or "").strip()
        node_ref = (kwargs.get("node_id") or "").strip()
        try:
            if claim_id:
                archived = knowledge_service.archive_claim(db, user.id, claim_id)
                db.commit()
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data={"action": "archive", "claim_id": archived.id},
                    summary=f"Archived claim '{archived.id}'.",
                )
            if node_ref:
                node = self._resolve_node_ref(db, user.id, node_ref)
                if node is None:
                    return ToolResult(
                        tool_name=self.name,
                        success=False,
                        error=f"Entity '{node_ref}' was not found.",
                    )
                archived_node = knowledge_service.archive_node(db, user.id, node.id)
                db.commit()
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data={"action": "archive", "node_id": archived_node.id},
                    summary=f"Archived entity '{archived_node.canonical_name}'.",
                )
        except KnowledgeError as exc:
            return ToolResult(tool_name=self.name, success=False, error=str(exc))

        return ToolResult(
            tool_name=self.name,
            success=False,
            error="Provide 'claim_id' or 'node_id' for action='archive'.",
        )

    def _handle_merge(self, db: Session, user: User, kwargs: dict[str, Any]) -> ToolResult:
        src_ref = (kwargs.get("node_id") or "").strip()
        dst_ref = (kwargs.get("target_node_id") or "").strip()
        if not src_ref or not dst_ref:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Both 'node_id' (source) and 'target_node_id' (canonical target) are required for action='merge'.",
            )
        src = self._resolve_node_ref(db, user.id, src_ref)
        dst = self._resolve_node_ref(db, user.id, dst_ref)
        if src is None or dst is None:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Source or target knowledge entity was not found.",
            )
        try:
            summary = knowledge_service.merge_nodes(
                db, user.id, src.id, dst.id, actor=self.principal
            )
            db.commit()
            return ToolResult(
                tool_name=self.name,
                success=True,
                data={"action": "merge", **summary},
                summary=(
                    f"Merged '{src.canonical_name}' into '{dst.canonical_name}' "
                    f"({summary['moved_claims']} claim(s) moved)."
                ),
            )
        except KnowledgeError as exc:
            return ToolResult(tool_name=self.name, success=False, error=str(exc))

    def _handle_resolve_review(self, db: Session, user: User, kwargs: dict[str, Any]) -> ToolResult:
        review_id = (kwargs.get("review_id") or "").strip()
        try:
            review = knowledge_service.resolve_review(
                db,
                user.id,
                review_id,
                resolution=str(kwargs.get("resolution") or "resolved"),
                winning_claim_id=kwargs.get("winning_claim_id"),
                losing_claim_id=kwargs.get("losing_claim_id"),
                note=kwargs.get("reason"),
                actor=self.principal,
            )
            db.commit()
            return ToolResult(
                tool_name=self.name,
                success=True,
                data={
                    "action": "resolve_review",
                    "review_id": review.id,
                    "status": review.status,
                },
                summary=f"Marked knowledge review '{review.id}' as {review.status}.",
            )
        except KnowledgeError as exc:
            return ToolResult(tool_name=self.name, success=False, error=str(exc))

    async def verify(self, db: Session, user: User, result: ToolResult, **kwargs: Any) -> bool:
        if not result.success or not isinstance(result.data, dict):
            return False
        action = result.data.get("action")
        if action == "capture":
            claim_id = result.data.get("claim_id")
            return bool(
                claim_id
                and db.query(KnowledgeClaim.id)
                .filter(KnowledgeClaim.id == claim_id, KnowledgeClaim.user_id == user.id)
                .first()
            )
        if action == "supersede":
            new_id = result.data.get("new_claim_id")
            return bool(
                new_id
                and db.query(KnowledgeClaim.id)
                .filter(KnowledgeClaim.id == new_id, KnowledgeClaim.user_id == user.id)
                .first()
            )
        return True


# --- Tool 3: vault_note -------------------------------------------------------


class VaultNoteParams(BaseModel):
    action: Literal["read", "upsert"] = Field(
        ...,
        description="'read' to inspect a Markdown Vault note, or 'upsert' to create/update one.",
    )
    title_or_path: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Vault note title, note ID, or storage path (e.g. 'Startup Pricing' or 'projects/startup-pricing.md').",
    )
    content: str | None = Field(
        None,
        max_length=40_000,
        description="Markdown body content for action='upsert'.",
    )
    links: list[str] | None = Field(
        None,
        description="Optional list of related entity/note titles to link as [[wikilinks]] on upsert.",
    )
    category: str | None = Field(
        None,
        max_length=60,
        description="Optional Vault folder category for new notes: projects, decisions, goals, personal, learning, general.",
    )


class VaultNoteTool(Tool):
    name = "vault_note"
    description = (
        "Read or create/update structured Markdown notes in the IRIS Knowledge Vault. "
        "Supports [[wikilinks]] to connect related notes and entities."
    )
    parameters_schema = VaultNoteParams
    risk_level = RiskLevel.ORDINARY_WRITE
    verification_strategy = VerificationStrategy.DB_CHECK
    read_only = False
    category = "knowledge"

    def __init__(self, principal: str = "iris_core", *, allow_write: bool = True) -> None:
        self.principal = principal
        self.allow_write = allow_write
        if not allow_write:
            self.risk_level = RiskLevel.READ_ONLY
            self.read_only = True
            self.description = (
                "Read-only access to Markdown notes in the IRIS Knowledge Vault. "
                "Only action='read' is permitted for this agent."
            )

    def _find_note(self, db: Session, user_id: int, title_or_path: str):
        ref = title_or_path.strip()
        by_id = markdown_sync.get_note(db, user_id, ref)
        if by_id is not None:
            return by_id
        notes = markdown_sync.list_notes(db, user_id=user_id, limit=200)
        ref_lower = ref.lower()
        for note in notes:
            if note.storage_path.lower() == ref_lower or note.title.lower() == ref_lower:
                return note
        for note in notes:
            if ref_lower in note.title.lower() or ref_lower in note.storage_path.lower():
                return note
        return None

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        action = str(kwargs["action"]).strip().lower()
        title_or_path = str(kwargs["title_or_path"]).strip()
        permission = build_permission_context(db, user.id, self.principal)

        if action == "read":
            note = self._find_note(db, user.id, title_or_path)
            if note is None:
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error=f"Vault note '{title_or_path}' was not found.",
                )
            if note.node_id:
                linked = (
                    db.query(KnowledgeNode)
                    .filter(KnowledgeNode.id == note.node_id, KnowledgeNode.user_id == user.id)
                    .first()
                )
                if linked and not permission.can_read(
                    sensitivity=linked.sensitivity,
                    access_level=linked.access_level,
                    node_type=linked.node_type,
                    node_id=linked.id,
                ):
                    record_denial(self.principal, "vault_note_read")
                    return ToolResult(
                        tool_name=self.name,
                        success=False,
                        error="Access to this Vault note is denied by principal policy.",
                    )
            loaded = markdown_sync.read_note(db, user_id=user.id, note_id=note.id)
            if not loaded:
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error=f"Could not read Vault note '{title_or_path}'.",
                )
            safe_content = redact_credentials(loaded["content"])
            return ToolResult(
                tool_name=self.name,
                success=True,
                data={
                    "action": "read",
                    "note_id": note.id,
                    "title": note.title,
                    "path": note.storage_path,
                    "content": safe_content,
                },
                summary=f"Read Vault note '{note.title}' ({note.storage_path}).",
            )

        if action == "upsert":
            if not self.allow_write or not permission.can_write():
                record_denial(self.principal, "vault_note_write")
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error=f"Principal '{self.principal}' has read-only Vault access and cannot upsert notes.",
                    summary="Vault write denied (read-only access).",
                )
            raw_content = (kwargs.get("content") or "").strip()
            if not raw_content:
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error="'content' is required for vault_note(action='upsert').",
                )
            safe_body = redact_credentials(raw_content)
            links = [str(item).strip() for item in (kwargs.get("links") or []) if str(item).strip()]
            if links:
                link_lines = "\n".join(
                    f"- [[{link}]]" for link in dict.fromkeys(links) if f"[[{link}]]" not in safe_body
                )
                if link_lines:
                    safe_body = f"{safe_body}\n\n## Links\n{link_lines}\n"

            existing = self._find_note(db, user.id, title_or_path)
            try:
                if existing is not None:
                    updated = markdown_sync.update_note(
                        db,
                        user_id=user.id,
                        note_id=existing.id,
                        content=safe_body,
                        actor=self.principal,
                    )
                    db.commit()
                    return ToolResult(
                        tool_name=self.name,
                        success=True,
                        data={
                            "action": "upsert",
                            "created": False,
                            "note_id": updated.id,
                            "title": updated.title,
                            "path": updated.storage_path,
                        },
                        summary=f"Updated Vault note '{updated.title}' ({updated.storage_path}).",
                    )
                created = markdown_sync.create_note(
                    db,
                    user_id=user.id,
                    title=title_or_path,
                    content=safe_body,
                    category=(kwargs.get("category") or "general").strip().lower(),
                )
                db.commit()
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data={
                        "action": "upsert",
                        "created": True,
                        "note_id": created.id,
                        "title": created.title,
                        "path": created.storage_path,
                    },
                    summary=f"Created Vault note '{created.title}' ({created.storage_path}).",
                )
            except MarkdownSyncError as exc:
                return ToolResult(tool_name=self.name, success=False, error=str(exc))

        return ToolResult(
            tool_name=self.name,
            success=False,
            error=f"Unsupported vault_note action '{action}'.",
        )

    async def verify(self, db: Session, user: User, result: ToolResult, **kwargs: Any) -> bool:
        if not result.success or not isinstance(result.data, dict):
            return False
        if result.data.get("action") == "read":
            return True
        note_id = result.data.get("note_id")
        return bool(note_id and markdown_sync.get_note(db, user.id, note_id) is not None)


# --- Backward-compatibility shims (NOT exposed by knowledge_tools()) ----------


class CaptureKnowledgeTool(ManageKnowledgeTool):
    """Compatibility alias forwarding to ``ManageKnowledgeTool(action='capture')``."""

    name = "capture_knowledge"

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        return await super().run(db, user, action="capture", **kwargs)


class KnowledgeOverviewTool(SearchKnowledgeTool):
    """Compatibility alias forwarding to ``SearchKnowledgeTool(query='overview')``."""

    name = "get_knowledge_overview"

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        return await super().run(db, user, query="overview", limit=kwargs.get("limit", 10))


def knowledge_tools(principal: str = "iris_core") -> list[Tool]:
    """Return the exact 3-tool Knowledge Base interface for IRIS Core and Scribe."""
    return [
        SearchKnowledgeTool(principal=principal),
        ManageKnowledgeTool(principal=principal),
        VaultNoteTool(principal=principal, allow_write=True),
    ]


def readonly_knowledge_tools(principal: str = "coworker:planner") -> list[Tool]:
    """Return read-only KB tools (`search_knowledge` + read-only `vault_note`) for Planner."""
    return [
        SearchKnowledgeTool(principal=principal),
        VaultNoteTool(principal=principal, allow_write=False),
    ]
