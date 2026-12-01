"""Standing Operator Profile — compact, selectively cached 4-pillar personalization layer.

Compiles active, non-superseded, high-confidence ``PREFERENCE``, ``DECISION``,
``GOAL``, and pinned claims from the Knowledge Graph grouped across the four
operator pillars:

1. **Startup (Strategic Priority)**
2. **Internship**
3. **College**
4. **Personal**

Prompt-cache discipline:
- Placed right after static system instructions and *before* per-turn volatile
  context (timestamps, RAG snippets, conversation history) so Gemini 3.8 Flash
  prefix caching remains warm across turns.
- Invalidated **only** on ``PREFERENCE``, ``DECISION``, ``GOAL``, or pinned KB
  mutations — never on ordinary task, diary, or expense writes.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.knowledge.permissions import build_permission_context, record_denial
from app.knowledge.types import (
    ClaimType,
    NodeType,
    VerificationStatus,
    contains_credential,
    max_sensitivity,
    redact_credentials,
    utcnow,
)
from app.models.knowledge import KnowledgeClaim, KnowledgeNode

STANDING_PROFILE_CLAIM_TYPES = {
    ClaimType.DECISION.value,
    "goal",
    "preference",
}
STANDING_PROFILE_NODE_TYPES = {
    NodeType.PREFERENCE.value,
    NodeType.DECISION.value,
    NodeType.GOAL.value,
}
STANDING_PROFILE_LEGACY_CATEGORIES = {
    "PREFERENCE",
    "INSTRUCTION",
    "GOAL",
    "DECISION",
    "WORK_STYLE",
    "CONSTRAINT",
}

_PILLAR_ORDER = (
    ("startup", "Startup (Strategic Priority)"),
    ("internship", "Internship"),
    ("college", "College"),
    ("personal", "Personal"),
)

_PILLAR_PATTERNS: dict[str, re.Pattern[str]] = {
    "startup": re.compile(
        r"\b(startup|lead|leads|outreach|customer|customers|revenue|pricing|icp|"
        r"investor|pitch|mvp|saas|founder|co-?founder|pipeline|b2b|agency|agencies|"
        r"sales|marketing|product|experiment|client|clients|nexus|iris\s+labs)\b",
        re.I,
    ),
    "internship": re.compile(
        r"\b(intern|internship|manager|standup|sprint|ticket|employer|mentor|"
        r"onboarding|team|colleague|code\s+review|workplace|company)\b",
        re.I,
    ),
    "college": re.compile(
        r"\b(college|university|exam|exams|semester|course|courses|assignment|"
        r"assignments|lecture|lectures|gpa|professor|thesis|lab|study|homework|"
        r"class|classes|syllabus|compiler|midterm|finals)\b",
        re.I,
    ),
}

# Process-local cache keyed by (user_id, principal, max_tokens).
_STANDING_PROFILE_CACHE: dict[tuple[int, str, int], str] = {}
_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0, "invalidations": 0}


def is_standing_profile_relevant(
    *,
    claim_type: str | None = None,
    node_type: str | None = None,
    metadata: dict[str, Any] | None = None,
    category: str | None = None,
) -> bool:
    """Return True iff a KB mutation affects the cached Standing Operator Profile."""
    if claim_type and str(claim_type).strip().lower() in STANDING_PROFILE_CLAIM_TYPES:
        return True
    if node_type and str(node_type).strip().lower() in STANDING_PROFILE_NODE_TYPES:
        return True
    meta = metadata or {}
    if meta.get("pinned"):
        return True
    legacy_cat = str(meta.get("legacy_category") or "").strip().upper()
    if legacy_cat in STANDING_PROFILE_LEGACY_CATEGORIES:
        return True
    if category and str(category).strip().lower() in {"decisions", "goals"}:
        return True
    return False


def invalidate_standing_profile_cache(user_id: int | None = None) -> None:
    """Evict cached Standing Operator Profile entries for one user or all users."""
    if user_id is None:
        if _STANDING_PROFILE_CACHE:
            _STANDING_PROFILE_CACHE.clear()
            _CACHE_STATS["invalidations"] += 1
        return
    keys = [key for key in _STANDING_PROFILE_CACHE if key[0] == user_id]
    if keys:
        for key in keys:
            _STANDING_PROFILE_CACHE.pop(key, None)
        _CACHE_STATS["invalidations"] += 1


def maybe_invalidate_standing_profile(
    user_id: int,
    *,
    claim_type: str | None = None,
    node_type: str | None = None,
    metadata: dict[str, Any] | None = None,
    category: str | None = None,
) -> bool:
    """Selectively invalidate cache ONLY for preference/decision/goal/pinned KB mutations."""
    if is_standing_profile_relevant(
        claim_type=claim_type,
        node_type=node_type,
        metadata=metadata,
        category=category,
    ):
        invalidate_standing_profile_cache(user_id)
        return True
    return False


def get_standing_profile_cache_stats() -> dict[str, int]:
    """Return cache hit/miss/invalidation metrics for diagnostics and tests."""
    return {
        "hits": _CACHE_STATS["hits"],
        "misses": _CACHE_STATS["misses"],
        "invalidations": _CACHE_STATS["invalidations"],
        "entries": len(_STANDING_PROFILE_CACHE),
    }


def _classify_pillar(claim: KnowledgeClaim, node: KnowledgeNode) -> str:
    meta = claim.metadata_json or {}
    node_meta = node.metadata_json or {}
    explicit = str(meta.get("pillar") or meta.get("area") or node_meta.get("pillar") or "").strip().lower()
    if explicit in {"startup", "internship", "college", "personal"}:
        return explicit

    haystack = " ".join(
        filter(
            None,
            [
                claim.category,
                node.canonical_name,
                claim.claim_text,
            ],
        )
    )
    for pillar in ("startup", "internship", "college"):
        if _PILLAR_PATTERNS[pillar].search(haystack):
            return pillar
    return "personal"


def _claim_label(claim: KnowledgeClaim, node: KnowledgeNode) -> str:
    meta = claim.metadata_json or {}
    if meta.get("pinned") or (node.metadata_json or {}).get("pinned"):
        return "PINNED"
    if claim.claim_type == ClaimType.DECISION.value or node.node_type == NodeType.DECISION.value:
        return "DECISION"
    if claim.claim_type == "goal" or node.node_type == NodeType.GOAL.value:
        return "GOAL"
    if node.node_type == NodeType.PREFERENCE.value:
        return "PREFERENCE"
    legacy_cat = str(meta.get("legacy_category") or "").strip().upper()
    if legacy_cat in STANDING_PROFILE_LEGACY_CATEGORIES:
        return legacy_cat
    return (claim.claim_type or "FACT").upper()


def _priority_key(claim: KnowledgeClaim, node: KnowledgeNode) -> tuple[int, int, float, float]:
    meta = claim.metadata_json or {}
    pinned = 1 if (meta.get("pinned") or (node.metadata_json or {}).get("pinned")) else 0
    verified = (
        2
        if claim.verification_status == VerificationStatus.VERIFIED.value
        else 1
        if claim.verification_status == VerificationStatus.USER_STATED.value
        else 0
    )
    updated_ts = claim.updated_at.timestamp() if claim.updated_at else 0.0
    return (pinned, verified, float(claim.confidence or 0.0), updated_ts)


def get_standing_operator_profile(
    db: Session,
    user_id: int,
    principal: str = "iris_core",
    max_tokens: int = 550,
) -> str:
    """Build (or return cached) compact Standing Operator Profile for prompt prefix injection."""
    bounded_tokens = max(120, min(int(max_tokens or 550), 1200))
    cache_key = (user_id, principal, bounded_tokens)
    cached = _STANDING_PROFILE_CACHE.get(cache_key)
    if cached is not None:
        _CACHE_STATS["hits"] += 1
        return cached

    _CACHE_STATS["misses"] += 1
    now = utcnow()
    permission = build_permission_context(db, user_id, principal)

    rows = (
        db.query(KnowledgeClaim)
        .join(KnowledgeNode, KnowledgeNode.id == KnowledgeClaim.node_id)
        .options(joinedload(KnowledgeClaim.node))
        .filter(
            KnowledgeClaim.user_id == user_id,
            KnowledgeClaim.archived_at.is_(None),
            KnowledgeClaim.superseded_by_claim_id.is_(None),
            KnowledgeClaim.verification_status != VerificationStatus.SUPERSEDED.value,
            or_(KnowledgeClaim.valid_until.is_(None), KnowledgeClaim.valid_until > now),
            KnowledgeNode.status == "active",
            KnowledgeNode.archived_at.is_(None),
        )
        .order_by(KnowledgeClaim.confidence.desc(), KnowledgeClaim.updated_at.desc())
        .limit(200)
        .all()
    )

    qualifying: list[tuple[KnowledgeClaim, KnowledgeNode]] = []
    for claim in rows:
        node = claim.node
        if node is None:
            continue
        meta = claim.metadata_json or {}
        node_meta = node.metadata_json or {}
        combined_meta = {**node_meta, **meta}
        if not is_standing_profile_relevant(
            claim_type=claim.claim_type,
            node_type=node.node_type,
            metadata=combined_meta,
            category=claim.category,
        ):
            continue

        is_pinned = bool(combined_meta.get("pinned"))
        is_stated = claim.verification_status in {
            VerificationStatus.VERIFIED.value,
            VerificationStatus.USER_STATED.value,
        }
        if not is_pinned and not is_stated and float(claim.confidence or 0.0) < 0.65:
            continue

        eff_sens = max_sensitivity(node.sensitivity, claim.sensitivity)
        if not permission.can_read(
            node_id=node.id,
            claim_id=claim.id,
            node_type=node.node_type,
            category=claim.category,
            sensitivity=eff_sens,
            access_level=claim.access_level,
        ) or not permission.can_read(
            node_id=node.id,
            node_type=node.node_type,
            category=claim.category,
            sensitivity=node.sensitivity,
            access_level=node.access_level,
        ):
            record_denial(principal, "standing_profile_permission")
            continue

        qualifying.append((claim, node))

    if not qualifying:
        _STANDING_PROFILE_CACHE[cache_key] = ""
        return ""

    qualifying.sort(key=lambda pair: _priority_key(pair[0], pair[1]), reverse=True)

    buckets: dict[str, list[str]] = {key: [] for key, _ in _PILLAR_ORDER}
    seen_texts: set[str] = set()

    for claim, node in qualifying:
        raw_text = (claim.claim_text or "").strip()
        if not raw_text:
            continue
        if contains_credential(raw_text):
            sanitized = redact_credentials(raw_text)
            if sanitized == "[REDACTED_CREDENTIAL]":
                continue
            raw_text = sanitized
        norm = " ".join(raw_text.lower().split())
        if norm in seen_texts:
            continue
        seen_texts.add(norm)

        pillar = _classify_pillar(claim, node)
        label = _claim_label(claim, node)
        # Keep each bullet concise so all 4 pillars stay within budget
        snippet = raw_text if len(raw_text) <= 180 else raw_text[:177] + "..."
        buckets[pillar].append(f"- [{label}] {snippet}")

    char_budget = bounded_tokens * 4
    header = "STANDING OPERATOR PROFILE (active preferences, decisions & 4-pillar priorities):"
    lines = [header]
    used = len(header)

    for pillar_key, pillar_title in _PILLAR_ORDER:
        items = buckets[pillar_key]
        if not items:
            continue
        section_header = f"{pillar_title}:"
        if used + len(section_header) + 2 > char_budget:
            break
        lines.append(section_header)
        used += len(section_header) + 1
        for bullet in items[:6]:
            if used + len(bullet) + 1 > char_budget:
                break
            lines.append(bullet)
            used += len(bullet) + 1

    rendered = "\n".join(lines) if len(lines) > 1 else ""
    _STANDING_PROFILE_CACHE[cache_key] = rendered
    return rendered
