"""3-Stage Multi-Source Semantic Deduplication & Reconciliation Gate for IRIS Brain.

Called inside `OntologyIngestionPipeline.ingest(...)` BEFORE creating any new Tier 2
`knowledge`, `decision`, `fact`, `preference`, or `identity` node:

- Stage 1: Exact hub & alias resolution (handled upstream by KnowledgeOrganizer).
- Stage 2: Parent-scoped cosine similarity lookup (`find_semantic_candidates`) using
  `sqlite-vec` `vec_distance_cosine` with automatic pure-NumPy float32 fallback.
- Stage 3: 4-Way Reconciliation Engine (`reconcile_candidate`) with Source Authority:
  `NOOP` | `MERGE` | `UPDATE` | `ADD`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import numpy as np
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.mcp.organizer import KnowledgeOrganizer, _sqlite_vec_available, _sync_node_fts
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBNode
from app.utils.datetime import utcnow

RECONCILABLE_TYPES = frozenset({"knowledge", "decision", "fact", "preference", "identity"})
_COMPATIBLE_GROUPS: dict[str, set[str]] = {
    "fact": {"fact", "knowledge", "decision"},
    "knowledge": {"fact", "knowledge", "decision"},
    "decision": {"decision", "fact", "knowledge"},
    "preference": {"preference", "identity"},
    "identity": {"identity", "preference"},
}

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "using", "used",
        "use", "will", "should", "must", "decided", "decision", "prefer", "always",
        "our", "your", "have", "has", "are", "was", "were", "been", "being", "about",
        "over", "under", "via", "also", "very", "just", "more", "most", "some", "such",
    }
)

_CONTRADICTION_MARKERS = (
    "switched from",
    "switch to",
    "instead of",
    "replaced",
    "dropped",
    "paused",
    "sleeping",
    "unfinalized",
    "not finalized",
    "no longer",
    "deprecated",
    "migrated to",
    "upgraded to",
    "now uses",
    "changed to",
    "moved from",
)

_CODEBASE_MARKERS = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".sql",
    ".yaml",
    "backend/",
    "frontend/",
    "brain-ui/",
    "src/",
    "module",
    "endpoint",
    "schema",
    "table",
    "implemented",
    "worker",
    "pipeline",
    "sqlite",
    "fastapi",
    "codebase",
    "function",
    "class ",
)

_VERSION_RE = re.compile(r"\bv?\d+(?:\.\d+)*\b")

# Explicit Source Authority Tiers (higher = more authoritative)
# Lifecycle / Intent / Preference: iris_voice / iris_chat > antigravity / mcp > browser_capture > history_import
_LIFECYCLE_AUTHORITY: dict[str, int] = {
    "iris_voice": 4,
    "iris_chat": 4,
    "iris": 4,
    "brain_ui": 4,
    "antigravity": 3,
    "mcp": 3,
    "mcp_checkpoint": 3,
    "mcp_handoff": 3,
    "mcp_memory": 3,
    "browser_capture": 2,
    "chatgpt_browser": 2,
    "gemini_browser": 2,
    "claude_browser": 2,
    "clipboard": 2,
    "history_import": 1,
    "chatgpt_import": 1,
    "gemini_import": 1,
}

# Codebase / Implementation Fact: antigravity / mcp_checkpoint > iris_chat / iris_voice > browser_capture > history_import
_CODEBASE_AUTHORITY: dict[str, int] = {
    "antigravity": 4,
    "mcp_checkpoint": 4,
    "mcp": 4,
    "mcp_handoff": 4,
    "mcp_memory": 4,
    "iris_chat": 3,
    "iris_voice": 3,
    "iris": 3,
    "brain_ui": 3,
    "browser_capture": 2,
    "chatgpt_browser": 2,
    "gemini_browser": 2,
    "claude_browser": 2,
    "clipboard": 2,
    "history_import": 1,
    "chatgpt_import": 1,
    "gemini_import": 1,
}


@dataclass
class SemanticCandidate:
    node: KBNode
    similarity: float


@dataclass
class ReconciliationOutcome:
    action: str  # "NOOP" | "MERGE" | "UPDATE" | "ADD"
    node: KBNode | None
    similarity: float = 0.0
    reason: str = ""


def _loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _content_tokens(text_val: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9_./-]{3,}", (text_val or "").lower())
    return {t for t in tokens if t not in _STOPWORDS}


def _split_sentences(text_val: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", (text_val or "").strip()) if p.strip()]
    return parts


def classify_authority_domain(node_type: str, text_val: str) -> str:
    """Determine whether a candidate belongs to 'codebase' or 'lifecycle' authority rules."""
    low = (text_val or "").lower()
    if node_type in ("preference", "identity", "priority"):
        return "lifecycle"
    if any(m in low for m in _CODEBASE_MARKERS):
        return "codebase"
    return "lifecycle"


def get_source_authority(source_client: str, domain: str) -> int:
    """Resolve numeric authority rank for a source_client under 'codebase' or 'lifecycle' domain."""
    client = (source_client or "iris").strip().lower()
    table = _CODEBASE_AUTHORITY if domain == "codebase" else _LIFECYCLE_AUTHORITY
    if client in table:
        return table[client]
    if "antigravity" in client or "mcp" in client:
        return table["antigravity"]
    if "voice" in client or "chat" in client or client.startswith("iris"):
        return table["iris_chat"]
    if "browser" in client or "clipboard" in client:
        return table["browser_capture"]
    if "import" in client:
        return table["history_import"]
    return 2


def compatible_node_types(node_type: str) -> set[str]:
    nt = (node_type or "fact").strip().lower()
    return set(_COMPATIBLE_GROUPS.get(nt, {nt}))


def find_semantic_candidates(
    db: Session,
    *,
    parent_node_id: str,
    candidate_embedding: bytes,
    compatible_types: set[str],
    limit: int = 3,
    embedding_dim: int = 768,
) -> list[SemanticCandidate]:
    """Stage 2: Parent-scoped cosine similarity lookup via sqlite-vec (with NumPy fallback)."""
    edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.valid_to.is_(None),
            or_(
                KBEdge.target_node_id == parent_node_id,
                KBEdge.source_node_id == parent_node_id,
            ),
        )
        .all()
    )
    sibling_ids = {
        (e.source_node_id if e.target_node_id == parent_node_id else e.target_node_id)
        for e in edges
    }
    sibling_ids.discard(parent_node_id)
    if not sibling_ids:
        return []

    siblings = (
        db.query(KBNode)
        .filter(
            KBNode.id.in_(sibling_ids),
            KBNode.node_type.in_(compatible_types),
            KBNode.status.in_(("active", "tentative", "sleeping")),
        )
        .all()
    )
    if not siblings:
        return []

    siblings_by_id = {n.id: n for n in siblings}
    scored: list[SemanticCandidate] = []

    used_sqlite_vec = False
    if _sqlite_vec_available(db):
        try:
            # Query cosine distance on embedded siblings using sqlite-vec
            placeholders = ", ".join(f":id_{i}" for i in range(len(siblings)))
            params: dict[str, Any] = {"qvec": candidate_embedding, "dim": embedding_dim}
            for i, s in enumerate(siblings):
                params[f"id_{i}"] = s.id
            rows = db.execute(
                text(
                    f"SELECT id, vec_distance_cosine(embedding_blob, :qvec) AS dist "
                    f"FROM kb_nodes "
                    f"WHERE id IN ({placeholders}) AND embedding_blob IS NOT NULL AND embedding_dim = :dim"
                ),
                params,
            ).fetchall()
            for nid, dist in rows:
                if dist is not None and str(nid) in siblings_by_id:
                    sim = max(0.0, min(1.0, 1.0 - float(dist)))
                    scored.append(SemanticCandidate(node=siblings_by_id[str(nid)], similarity=sim))
            used_sqlite_vec = True
        except Exception:
            used_sqlite_vec = False

    if not used_sqlite_vec:
        q_vec = np.frombuffer(candidate_embedding, dtype=np.float32)
        q_norm = float(np.linalg.norm(q_vec))
        for n in siblings:
            if n.embedding_blob and n.embedding_dim == embedding_dim and q_norm > 0:
                n_vec = np.frombuffer(n.embedding_blob, dtype=np.float32)
                n_norm = float(np.linalg.norm(n_vec))
                if n_norm > 0:
                    sim = float(np.dot(q_vec, n_vec) / (q_norm * n_norm))
                    scored.append(SemanticCandidate(node=n, similarity=max(0.0, min(1.0, sim))))

    scored.sort(key=lambda c: c.similarity, reverse=True)
    return scored[: max(1, limit)]


def _merge_summaries_offline(
    existing_summary: str,
    incoming_summary: str,
    *,
    incoming_source: str,
    incoming_is_lower_authority: bool,
) -> str:
    """Deterministic sentence-level deduplicated merge respecting source authority."""
    e_sents = _split_sentences(existing_summary)
    i_sents = _split_sentences(incoming_summary)

    seen_norm = {re.sub(r"\W+", " ", s.lower()).strip() for s in e_sents}
    merged = list(e_sents)
    added: list[str] = []
    for s in i_sents:
        sn = re.sub(r"\W+", " ", s.lower()).strip()
        if not sn or sn in seen_norm:
            continue
        # Skip if >85% of sentence tokens already appear in existing summary
        s_toks = _content_tokens(s)
        e_toks = _content_tokens(existing_summary)
        if s_toks and len(s_toks - e_toks) / max(1, len(s_toks)) < 0.15:
            continue
        added.append(s)
        seen_norm.add(sn)

    if not added:
        return existing_summary.strip()

    if incoming_is_lower_authority:
        # Preserve authoritative spec verbatim first; append lower-authority rationale cleanly
        note = " ".join(added)
        return f"{' '.join(merged)} [Context from {incoming_source}: {note}]".strip()

    return " ".join([*merged, *added]).strip()


def _optional_llm_merge_summary(
    existing_summary: str,
    incoming_summary: str,
    *,
    policy: ContextPolicyEngine,
    llm_merge_fn: Callable[[str, str], str] | None = None,
) -> str | None:
    """Optional concise 2-sentence merge synthesis on transiently scrubbed prompt copies ONLY."""
    scrubbed_existing, _ = policy.scrub_outbound_payload(existing_summary)
    scrubbed_incoming, _ = policy.scrub_outbound_payload(incoming_summary)

    if llm_merge_fn is not None:
        try:
            out = llm_merge_fn(str(scrubbed_existing), str(scrubbed_incoming))
            if isinstance(out, str) and out.strip():
                return out.strip()
        except Exception:
            return None
        return None

    api_key = (getattr(settings, "gemini_api_key", "") or "").strip()
    if not api_key:
        return None
    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        prompt = (
            "Synthesize these two complementary knowledge notes into ONE crisp, factual, "
            "2-sentence summary preserving all distinct technical and product details.\n\n"
            f"EXISTING:\n{scrubbed_existing}\n\n"
            f"INCOMING:\n{scrubbed_incoming}"
        )
        resp = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
        raw = (getattr(resp, "text", "") or "").strip()
        if raw:
            return raw
    except Exception:
        return None
    return None


def reconcile_candidate(
    db: Session,
    organizer: KnowledgeOrganizer,
    policy: ContextPolicyEngine,
    *,
    parent_node_id: str,
    node_type: str,
    title: str,
    summary: str,
    topic_key: str = "",
    supersedes_topic_key: str | None = None,
    source_client: str = "iris",
    episode_id: int | None = None,
    attributes: dict[str, Any] | None = None,
    timestamp: datetime | None = None,
    use_llm_merge: bool = False,
    llm_merge_fn: Callable[[str, str], str] | None = None,
) -> ReconciliationOutcome:
    """Stage 2 + Stage 3: Evaluate a Tier 2 candidate against parent-scoped siblings (NOOP|MERGE|UPDATE|ADD)."""
    nt = (node_type or "fact").strip().lower()
    if nt not in RECONCILABLE_TYPES:
        return ReconciliationOutcome(action="ADD", node=None, reason="non_reconcilable_type")

    now = timestamp or utcnow()
    cand_text = f"{title} {summary}".strip()
    embed_input = f"{nt} {title} {summary}"
    cand_blob = organizer.embeddings.embed_text(embed_input)

    candidates = find_semantic_candidates(
        db,
        parent_node_id=parent_node_id,
        candidate_embedding=cand_blob,
        compatible_types=compatible_node_types(nt),
        limit=3,
        embedding_dim=organizer.embeddings.dim,
    )
    if not candidates:
        return ReconciliationOutcome(action="ADD", node=None, reason="no_siblings")

    # Prefer explicit topic_key / supersedes_topic_key match if present among siblings
    best = candidates[0]
    topic_matched = False
    if topic_key or supersedes_topic_key:
        for cand in candidates:
            c_attrs = _loads_safe(cand.node.attributes_json, {})
            c_topic = str(c_attrs.get("topic_key") or "").strip().lower()
            if supersedes_topic_key and c_topic and supersedes_topic_key.strip().lower() == c_topic:
                best = cand
                topic_matched = True
                break
            if topic_key and c_topic and topic_key.strip().lower() == c_topic:
                best = cand
                topic_matched = True
                break

    existing = best.node
    sim = best.similarity
    existing_text = f"{existing.title} {existing.summary}".strip()

    cand_toks = _content_tokens(cand_text)
    exist_toks = _content_tokens(existing_text)
    overlap_toks = cand_toks & exist_toks
    new_toks = cand_toks - exist_toks
    overlap_ratio = len(overlap_toks) / max(1, min(len(cand_toks), len(exist_toks))) if cand_toks and exist_toks else 0.0

    # Contradiction / version-bump detection
    low_cand = cand_text.lower()
    has_contradiction_marker = any(m in low_cand for m in _CONTRADICTION_MARKERS)
    cand_versions = set(_VERSION_RE.findall(low_cand))
    exist_versions = set(_VERSION_RE.findall(existing_text.lower()))
    version_changed = bool(cand_versions and exist_versions and cand_versions != exist_versions)
    is_contradictory = has_contradiction_marker or version_changed
    exact_same_text = (
        title.strip().lower() == existing.title.strip().lower()
        and summary.strip().lower() == (existing.summary or "").strip().lower()
    )
    subsumed = (
        exact_same_text
        or (bool(cand_toks) and len(new_toks) == 0 and not is_contradictory)
    )

    # Source Authority check
    domain = classify_authority_domain(nt, f"{existing_text} {cand_text}")
    existing_auth = get_source_authority(existing.source_client, domain)
    incoming_auth = get_source_authority(source_client, domain)
    incoming_is_lower = incoming_auth < existing_auth

    def _record_source_provenance(target_node: KBNode) -> None:
        attrs = _loads_safe(target_node.attributes_json, {})
        sources = list(attrs.get("sources") or [])
        if target_node.source_client and target_node.source_client not in sources:
            sources.append(target_node.source_client)
        if source_client and source_client not in sources:
            sources.append(source_client)
        attrs["sources"] = sources
        if episode_id is not None:
            ep_ids = list(attrs.get("source_episode_ids") or [])
            if episode_id not in ep_ids:
                ep_ids.append(episode_id)
            attrs["source_episode_ids"] = ep_ids
        target_node.attributes_json = json.dumps(attrs, default=str)

    # 1. UPDATE path: same topic_key OR high subject overlap with explicit contradiction/newer version
    if (topic_matched or (is_contradictory and (sim >= 0.55 or overlap_ratio >= 0.45))) and not subsumed:
        if not incoming_is_lower:
            merged_attrs = dict(attributes or {})
            existing_attrs = _loads_safe(existing.attributes_json, {})
            prev_sources = list(existing_attrs.get("sources") or [])
            merged_attrs["sources"] = list(
                dict.fromkeys([*prev_sources, existing.source_client, source_client])
            )
            updated = organizer.update_node_in_place_with_history(
                db,
                existing,
                title,
                summary,
                new_attributes=merged_attrs,
                source_client=source_client,
                timestamp=now,
                reason=f"Updated in-place from {source_client} (sim={sim:.2f})",
            )
            return ReconciliationOutcome(action="UPDATE", node=updated, similarity=sim, reason="topic_or_contradiction_update")
        else:
            # Lower-authority source (e.g. browser_capture) MUST NOT silently overwrite verified codebase spec!
            if not new_toks:
                _record_source_provenance(existing)
                existing.updated_at = now
                db.flush()
                _sync_node_fts(db, existing)
                return ReconciliationOutcome(action="NOOP", node=existing, similarity=sim, reason="lower_authority_noop")
            merged_summary = _merge_summaries_offline(
                existing.summary or "",
                summary,
                incoming_source=source_client,
                incoming_is_lower_authority=True,
            )
            if merged_summary == (existing.summary or "").strip():
                _record_source_provenance(existing)
                existing.updated_at = now
                db.flush()
                _sync_node_fts(db, existing)
                return ReconciliationOutcome(action="NOOP", node=existing, similarity=sim, reason="lower_authority_subsumed")
            _record_source_provenance(existing)
            # Keep existing.title and existing.source_client intact (authoritative)
            updated = organizer.update_node_in_place_with_history(
                db,
                existing,
                existing.title,
                merged_summary,
                source_client=existing.source_client,
                timestamp=now,
                reason=f"Appended lower-authority context from {source_client} without overwriting verified spec",
            )
            return ReconciliationOutcome(action="MERGE", node=updated, similarity=sim, reason="lower_authority_append_merge")

    # 2. NOOP path: similarity >= 0.88 OR candidate is semantically subsumed
    if sim >= 0.88 or (subsumed and (sim >= 0.58 or overlap_ratio >= 0.7)):
        _record_source_provenance(existing)
        existing.updated_at = now
        existing.last_accessed_at = now
        db.flush()
        _sync_node_fts(db, existing)
        return ReconciliationOutcome(action="NOOP", node=existing, similarity=sim, reason="duplicate_or_subsumed")

    # 3. MERGE path: 0.72 <= similarity < 0.88 (or cross-source complementary sibling sharing strong subject anchor)
    same_title_prefix = (
        existing.title.strip().lower()[:24] == title.strip().lower()[:24]
        and len(title.strip()) >= 12
    )
    cross_source_complementary = (
        source_client != existing.source_client
        and (same_title_prefix or (len(overlap_toks) >= 3 and sim >= 0.52))
        and bool(new_toks)
    )
    if (0.72 <= sim < 0.88) or cross_source_complementary:
        merged_summary: str | None = None
        if use_llm_merge or llm_merge_fn is not None:
            merged_summary = _optional_llm_merge_summary(
                existing.summary or "",
                summary,
                policy=policy,
                llm_merge_fn=llm_merge_fn,
            )
        if not merged_summary:
            merged_summary = _merge_summaries_offline(
                existing.summary or "",
                summary,
                incoming_source=source_client,
                incoming_is_lower_authority=incoming_is_lower,
            )

        if merged_summary == (existing.summary or "").strip():
            _record_source_provenance(existing)
            existing.updated_at = now
            db.flush()
            _sync_node_fts(db, existing)
            return ReconciliationOutcome(action="NOOP", node=existing, similarity=sim, reason="merge_no_new_info")

        _record_source_provenance(existing)
        # Preserve higher-authority source_client as primary owner
        winning_client = existing.source_client if incoming_is_lower else source_client
        updated = organizer.update_node_in_place_with_history(
            db,
            existing,
            existing.title,
            merged_summary,
            source_client=winning_client,
            timestamp=now,
            reason=f"Merged complementary details from {source_client} (sim={sim:.2f})",
        )
        return ReconciliationOutcome(action="MERGE", node=updated, similarity=sim, reason="semantic_merge")

    # 4. ADD path: genuinely distinct knowledge (similarity < 0.72)
    return ReconciliationOutcome(action="ADD", node=None, similarity=sim, reason="distinct_knowledge")
