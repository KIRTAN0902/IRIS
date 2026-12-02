"""Non-destructive interoperability migration from ``ai_memories``.

The legacy memory subsystem remains fully operational. This module copies active
memories into the knowledge model, preserving source attribution and the
legacy memory id. It never updates or deletes ``ai_memories`` rows, so a
controlled rollout is reversible by simply stopping the migration.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.knowledge.embeddings import embedding_service
from app.knowledge.service import knowledge_service
from app.knowledge.types import (
    ClaimType,
    NodeType,
    VerificationStatus,
    classify_sensitivity,
    contains_credential,
    redact_credentials,
)
from app.models.ai_memory import AIMemory
from app.models.knowledge import KnowledgeClaim, KnowledgeSource

logger = get_logger("iris.knowledge.migration")

_CATEGORY_NODE_TYPE = {
    "PREFERENCE": NodeType.PREFERENCE.value,
    "INSTRUCTION": NodeType.PREFERENCE.value,
    "WORK_STYLE": NodeType.PREFERENCE.value,
    "ROUTINE": NodeType.PREFERENCE.value,
    "DECISION": NodeType.DECISION.value,
    "GOAL": NodeType.GOAL.value,
    "PROJECT": NodeType.PROJECT.value,
    "PEOPLE": NodeType.PERSON.value,
    "CONSTRAINT": NodeType.CONCEPT.value,
    "FACT": NodeType.TOPIC.value,
    "GENERAL": NodeType.TOPIC.value,
}

_CATEGORY_CLAIM_TYPE = {
    "DECISION": ClaimType.DECISION.value,
    "GOAL": ClaimType.FACT.value,
    "PREFERENCE": ClaimType.FACT.value,
    "INSTRUCTION": ClaimType.FACT.value,
    "WORK_STYLE": ClaimType.FACT.value,
    "ROUTINE": ClaimType.FACT.value,
    "PROJECT": ClaimType.FACT.value,
    "PEOPLE": ClaimType.FACT.value,
    "CONSTRAINT": ClaimType.FACT.value,
    "FACT": ClaimType.FACT.value,
    "GENERAL": ClaimType.OBSERVATION.value,
}

_CATEGORY_FOLDER = {
    "PREFERENCE": "personal",
    "INSTRUCTION": "personal",
    "WORK_STYLE": "personal",
    "ROUTINE": "personal",
    "DECISION": "decisions",
    "GOAL": "goals",
    "PROJECT": "projects",
    "PEOPLE": "personal",
    "CONSTRAINT": "learning",
    "FACT": "learning",
    "GENERAL": "general",
}


def sync_memory_to_knowledge(
    db: Session,
    memory: AIMemory,
    *,
    commit: bool = False,
) -> KnowledgeClaim | None:
    """Synchronously mirror a single ``AIMemory`` row into the Knowledge Graph.

    Runs in ~5 ms with zero LLM calls and indexes the claim immediately in
    ``HashEmbeddingProvider`` so ``search_knowledge`` and the Standing Operator
    Profile reflect the write on the very next turn.
    """
    raw_content = (memory.content or "").strip()
    if not raw_content:
        return None
    if contains_credential(raw_content):
        sanitized = redact_credentials(raw_content)
        if sanitized == "[REDACTED_CREDENTIAL]":
            return None
        raw_content = sanitized

    cat_upper = str(memory.category or "GENERAL").strip().upper()
    node_type = _CATEGORY_NODE_TYPE.get(cat_upper, NodeType.TOPIC.value)
    claim_type = _CATEGORY_CLAIM_TYPE.get(cat_upper, ClaimType.FACT.value)
    folder_category = _CATEGORY_FOLDER.get(cat_upper, "general")
    node_name = (memory.key or f"{cat_upper.title()}: {raw_content[:60]}").strip()
    sensitivity = classify_sensitivity(raw_content, node_type)
    source_ref = f"memory:{memory.id}"

    # Check whether this memory was already mirrored into Knowledge.
    existing_sources = (
        db.query(KnowledgeSource)
        .filter(
            KnowledgeSource.user_id == memory.user_id,
            KnowledgeSource.source_type == "legacy_memory",
            KnowledgeSource.source_ref == source_ref,
        )
        .all()
    )
    existing_source_ids = [s.id for s in existing_sources]
    existing_active_claims: list[KnowledgeClaim] = []
    if existing_source_ids:
        existing_active_claims = (
            db.query(KnowledgeClaim)
            .filter(
                KnowledgeClaim.user_id == memory.user_id,
                KnowledgeClaim.source_id.in_(existing_source_ids),
                KnowledgeClaim.archived_at.is_(None),
                KnowledgeClaim.valid_until.is_(None),
            )
            .all()
        )
        for existing_claim in existing_active_claims:
            if existing_claim.claim_text.strip() == raw_content:
                existing_claim.confidence = float(memory.confidence or existing_claim.confidence)
                embedding_service.upsert(
                    db,
                    user_id=memory.user_id,
                    knowledge_type="claim",
                    knowledge_id=existing_claim.id,
                    text=f"{node_name}: {existing_claim.claim_text}",
                )
                if commit:
                    db.commit()
                return existing_claim

    source = knowledge_service.register_source(
        db,
        user_id=memory.user_id,
        source_type="legacy_memory",
        source_ref=source_ref,
        title=(memory.key or raw_content[:80]),
        content=raw_content,
        conversation_id=memory.conversation_id,
        metadata={
            "legacy_memory_id": memory.id,
            "legacy_source": memory.source,
            "legacy_category": cat_upper,
            "migrated": True,
        },
        sensitivity=sensitivity,
    )
    node, _ = knowledge_service.resolve_node(
        db,
        user_id=memory.user_id,
        name=node_name,
        node_type=node_type,
        sensitivity=sensitivity,
    )
    claim, _ = knowledge_service.create_claim(
        db,
        user_id=memory.user_id,
        node=node,
        text=raw_content,
        claim_type=claim_type,
        category=folder_category,
        confidence=float(memory.confidence or 0.8),
        verification_status=VerificationStatus.USER_STATED.value,
        source_id=source.id,
        sensitivity=sensitivity,
        metadata={
            "legacy_memory_id": memory.id,
            "legacy_category": cat_upper,
            "legacy_key": memory.key,
            "importance": float(memory.importance or 0.5),
            "pinned": bool(
                (memory.importance or 0.0) >= 0.85
                and cat_upper in {"PREFERENCE", "INSTRUCTION", "GOAL", "DECISION", "WORK_STYLE", "CONSTRAINT"}
            ),
            "migrated": True,
        },
        extraction_method="memory_bridge",
        evidence_text=raw_content,
    )
    # Supersede older active claim from the same legacy memory id if content changed.
    for old_claim in existing_active_claims:
        if old_claim.id != claim.id:
            knowledge_service.supersede_claim(
                db,
                memory.user_id,
                old_claim.id,
                claim.id,
                reason="legacy_memory_updated",
                actor="iris",
            )
    embedding_service.upsert(
        db,
        user_id=memory.user_id,
        knowledge_type="claim",
        knowledge_id=claim.id,
        text=f"{node.canonical_name}: {claim.claim_text}",
    )
    if commit:
        db.commit()
    return claim


def archive_knowledge_for_memory(
    db: Session,
    *,
    user_id: int,
    memory_id: int,
) -> int:
    """Archive any mirrored Knowledge claims tied to a deleted legacy ``AIMemory``."""
    source_ref = f"memory:{memory_id}"
    source_ids = [
        row[0]
        for row in db.query(KnowledgeSource.id)
        .filter(
            KnowledgeSource.user_id == user_id,
            KnowledgeSource.source_type == "legacy_memory",
            KnowledgeSource.source_ref == source_ref,
        )
        .all()
    ]
    if not source_ids:
        return 0
    claims = (
        db.query(KnowledgeClaim)
        .filter(
            KnowledgeClaim.user_id == user_id,
            KnowledgeClaim.source_id.in_(source_ids),
            KnowledgeClaim.archived_at.is_(None),
        )
        .all()
    )
    archived = 0
    for claim in claims:
        knowledge_service.archive_claim(db, user_id, claim.id)
        archived += 1
    return archived


_MIGRATED_USERS: set[tuple[int, int]] = set()


def reset_migration_cache(user_id: int | None = None) -> None:
    """Clear the per-process migration short-circuit cache."""
    if user_id is None:
        _MIGRATED_USERS.clear()
    else:
        for key in [k for k in _MIGRATED_USERS if k[1] == user_id]:
            _MIGRATED_USERS.discard(key)


def ensure_memories_migrated_to_knowledge(
    db: Session,
    *,
    user_id: int,
    limit: int = 200,
) -> int:
    """Idempotently mirror any unmigrated active ``AIMemory`` rows into Knowledge.

    Short-circuits in O(1) once a user's legacy memories have been verified for the
    current DB bind, and only loads full ``AIMemory`` rows for unmigrated IDs.
    """
    try:
        bind_key = id(db.get_bind())
    except Exception:
        bind_key = 0
    cache_key = (bind_key, user_id)
    if cache_key in _MIGRATED_USERS:
        return 0

    memory_id_rows = (
        db.query(AIMemory.id)
        .filter(AIMemory.user_id == user_id, AIMemory.is_active.is_(True))
        .order_by(AIMemory.importance.desc(), AIMemory.updated_at.desc())
        .limit(max(1, min(limit, 500)))
        .all()
    )
    if not memory_id_rows:
        _MIGRATED_USERS.add(cache_key)
        return 0

    memory_ids = [row[0] for row in memory_id_rows]
    expected_refs = {f"memory:{mid}" for mid in memory_ids}
    existing_refs = {
        row[0]
        for row in db.query(KnowledgeSource.source_ref)
        .filter(
            KnowledgeSource.user_id == user_id,
            KnowledgeSource.source_type == "legacy_memory",
            KnowledgeSource.source_ref.in_(expected_refs),
        )
        .all()
    }
    missing_ids = [mid for mid in memory_ids if f"memory:{mid}" not in existing_refs]
    if not missing_ids:
        _MIGRATED_USERS.add(cache_key)
        return 0

    missing = (
        db.query(AIMemory)
        .filter(AIMemory.user_id == user_id, AIMemory.id.in_(missing_ids))
        .all()
    )
    migrated = 0
    for mem in missing:
        try:
            if sync_memory_to_knowledge(db, mem, commit=False) is not None:
                migrated += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "ensure_memories_migrated_skipped memory_id=%s error_type=%s",
                mem.id,
                type(exc).__name__,
            )
    if migrated:
        db.flush()
    _MIGRATED_USERS.add(cache_key)
    return migrated


def migrate_memories_to_knowledge(
    db: Session, *, user_id: int, dry_run: bool = False, limit: int = 500
) -> dict[str, Any]:
    memories = (
        db.query(AIMemory)
        .filter(AIMemory.user_id == user_id, AIMemory.is_active.is_(True))
        .order_by(AIMemory.importance.desc(), AIMemory.created_at.asc())
        .limit(max(1, min(limit, 2000)))
        .all()
    )
    migrated = 0
    skipped = 0
    failed = 0
    pending: list[AIMemory] = []
    items: list[dict[str, Any]] = []
    for memory in memories:
        source_ref = f"memory:{memory.id}"
        existing = (
            db.query(KnowledgeSource)
            .filter(
                KnowledgeSource.user_id == user_id,
                KnowledgeSource.source_type == "legacy_memory",
                KnowledgeSource.source_ref == source_ref,
            )
            .first()
        )
        if existing is not None:
            skipped += 1
            continue
        pending.append(memory)
        items.append(
            {
                "memory_id": memory.id,
                "category": memory.category,
                "key": memory.key,
                "content": memory.content[:2000],
                "importance": memory.importance,
                "confidence": memory.confidence,
                "source": memory.source,
            }
        )

    if dry_run:
        return {
            "dry_run": True,
            "memories_considered": len(memories),
            "would_migrate": len(items),
            "already_migrated": skipped,
            "items": items[:50],
        }

    for memory in pending:
        try:
            if sync_memory_to_knowledge(db, memory, commit=False) is not None:
                migrated += 1
        except Exception as exc:  # noqa: BLE001 - one bad memory must not stop the batch
            logger.warning(
                "knowledge_memory_migration_failed memory_id=%s error_type=%s",
                memory.id,
                type(exc).__name__,
            )
            failed += 1

    db.commit()
    from sqlalchemy import func

    legacy_claims = (
        db.query(func.count(KnowledgeClaim.id))
        .filter(KnowledgeClaim.user_id == user_id)
        .scalar()
        or 0
    )
    logger.info(
        "knowledge_memory_migration_complete user_id=%s migrated=%s skipped=%s failed=%s",
        user_id,
        migrated,
        skipped,
        failed,
    )
    return {
        "dry_run": False,
        "memories_considered": len(memories),
        "migrated": migrated,
        "already_migrated": skipped,
        "failed": failed,
        "knowledge_records_present": legacy_claims,
        "legacy_memory_modified": False,
    }

