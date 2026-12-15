"""Single Ontology-Governed Multi-Stream Ingestion Pipeline for IRIS Brain.

ALL six IRIS input streams — Live Voice, Text Chat, Domain Tables (tasks/goals/projects),
MCP Tools, Browser Extension Capture, and Historical Chat Importer — route through
`OntologyIngestionPipeline.ingest(db, envelope)` into the unified `kb_nodes` / `kb_edges` /
`kb_episodes` graph.

Invariants:
- 100% policy-free and lossless inbound (secrets are NEVER blocked or stripped on ingest).
- Enforces `ontology.yaml` classes, domain/range edge triples, and `SUPERSEDES` acyclicity.
- Automatically resolves functional temporal conflicts (`decision`, `preference`, `priority`)
  per `(parent_key, node_type, topic_key)` via `SUPERSEDES`.
- Optional cloud LLM extraction scrubs transient secrets ONLY on the temporary prompt copy.
"""

from __future__ import annotations

import inspect
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

import numpy as np
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.mcp.bridges import attach_bridges_for_text, ensure_self_anchor
from app.mcp.invariants import (
    HUB_ANCHOR_TYPES,
    _detect_containment_cycle,
    assert_graph_invariants,
    capture_graph_stats,
)
from app.mcp.ontology import (
    IrisOntology,
    OntologyValidationError,
    OntologyValidator,
    get_default_ontology,
)
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, _sync_node_fts
from app.mcp.policy import ContextPolicyEngine
from app.mcp.reconciler import RECONCILABLE_TYPES, reconcile_candidate
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode
from app.utils.datetime import utcnow

COMPATIBLE_L1_SUPERSEDE_TYPES: frozenset[str] = frozenset(
    {"fact", "decision", "preference", "priority", "knowledge"}
)
_TYPE_SPECIFICITY: dict[str, int] = {
    "decision": 4,
    "preference": 4,
    "priority": 3,
    "knowledge": 2,
    "fact": 1,
}
_UPDATE_SUPERSEDE_MARKERS: tuple[str, ...] = (
    "switched from",
    "switch to",
    "now using",
    "now uses",
    "replaced",
    "instead of",
    "migrated to",
    "upgraded to",
    "changed to",
    "moved from",
    "no longer",
    "dropped",
    "deprecated",
    "rebranded",
)
_SHELF_NODE_TYPES: frozenset[str] = frozenset({"feature", "pillar", "topic"})
_ANCHOR_HUB_TYPES: frozenset[str] = frozenset({"project", "domain", "self"})
_NEGATION_TOKENS: frozenset[str] = frozenset(
    {"not", "never", "no", "stop", "stopped", "disabled", "avoid", "drop", "dropped"}
)

_SKELETON_TYPES = ("goal", "project", "domain", "feature", "pillar", "topic", "priority", "person", "task")
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "using", "used",
        "use", "will", "should", "must", "decided", "decision", "prefer", "always",
        "our", "your", "have", "has", "are", "was", "were", "been", "being", "about",
        "model", "version", "new", "old", "now", "over", "under", "via",
    }
)


@dataclass
class IngestEnvelope:
    source_type: str
    source_client: str = "iris"
    raw_content: str = ""
    project_hint: str | None = None
    shelf_path: list[str] | None = None
    structured_nodes: list[dict[str, Any]] | None = None
    structured_edges: list[dict[str, Any]] | None = None
    structured_meta: dict[str, Any] | None = None
    timestamp: datetime | None = None
    fingerprint: str | None = None
    fingerprint_only: bool = False
    use_llm_extractor: bool = False
    llm_extractor_fn: Callable[..., Any] | None = None
    llm_merge_fn: Callable[[str, str], str] | None = None
    record_episode: bool = True


@dataclass
class IngestResult:
    skipped_duplicate: bool = False
    episode_id: int | None = None
    project_key: str | None = None
    node_ids: list[str] = field(default_factory=list)
    nodes_by_key: dict[str, str] = field(default_factory=dict)
    edges_created: int = 0
    rejected_nodes: list[dict[str, Any]] = field(default_factory=list)
    rejected_edges: list[dict[str, Any]] = field(default_factory=list)
    superseded_node_ids: list[str] = field(default_factory=list)
    reconciliation_stats: dict[str, int] = field(
        default_factory=lambda: {
            "added": 0,
            "merged": 0,
            "updated": 0,
            "noop": 0,
            "filtered_noise": 0,
            "dropped_unanchored": 0,
        }
    )


def _subject_tokens(text_val: str) -> set[str]:
    cleaned = re.sub(r"\bv?\d+(?:\.\d+)*\b", " ", (text_val or "").lower())
    tokens = re.findall(r"[a-z]{3,}", cleaned)
    return {t for t in tokens if t not in _STOPWORDS}


def _derive_topic_key(title: str, summary: str) -> str:
    tokens = sorted(_subject_tokens(f"{title} {summary[:120]}"))
    return "-".join(tokens[:5]) if tokens else ""


def _norm_title_text(val: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (val or "").lower()).strip()


def _has_update_supersede_signal(text_val: str) -> bool:
    low = (text_val or "").lower()
    return any(marker in low for marker in _UPDATE_SUPERSEDE_MARKERS)


def _texts_contradict(a_text: str, b_text: str) -> bool:
    toks_a = set(re.findall(r"[a-z0-9]+", (a_text or "").lower()))
    toks_b = set(re.findall(r"[a-z0-9]+", (b_text or "").lower()))
    if bool(toks_a & _NEGATION_TOKENS) != bool(toks_b & _NEGATION_TOKENS):
        return True
    nums_a = set(re.findall(r"\b\d+(?:\.\d+)?\b", a_text or ""))
    nums_b = set(re.findall(r"\b\d+(?:\.\d+)?\b", b_text or ""))
    if nums_a and nums_b and nums_a != nums_b:
        return True
    return False


def _cosine_blobs(blob_a: bytes | None, blob_b: bytes | None) -> float:
    if not blob_a or not blob_b:
        return -1.0
    va = np.frombuffer(blob_a, dtype=np.float32)
    vb = np.frombuffer(blob_b, dtype=np.float32)
    if va.size == 0 or va.shape != vb.shape:
        return -1.0
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na <= 0.0 or nb <= 0.0:
        return -1.0
    return float(np.dot(va, vb) / (na * nb))


def _collect_hub_subtree_node_ids(db: Session, parent_node_id: str) -> set[str]:
    """Collect active node IDs across the owning hub + depth-2 curated shelves (up to 2 hops)."""
    parent = db.query(KBNode).filter(KBNode.id == parent_node_id).first()
    if parent is None:
        return set()

    root_ids: set[str] = {parent.id}
    # If parent is a shelf (feature/pillar/topic), climb 1 hop to include its owning hub.
    if parent.node_type in _SHELF_NODE_TYPES:
        up_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                KBEdge.relation_type != "SUPERSEDES",
                or_(KBEdge.source_node_id == parent.id, KBEdge.target_node_id == parent.id),
            )
            .all()
        )
        up_ids = {
            (e.target_node_id if e.source_node_id == parent.id else e.source_node_id)
            for e in up_edges
        }
        if up_ids:
            hubs = (
                db.query(KBNode)
                .filter(KBNode.id.in_(up_ids), KBNode.node_type.in_(_ANCHOR_HUB_TYPES))
                .all()
            )
            for h in hubs:
                root_ids.add(h.id)

    # Hop 1 from owning hub(s)
    hop1_edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.valid_to.is_(None),
            KBEdge.relation_type != "SUPERSEDES",
            or_(KBEdge.source_node_id.in_(root_ids), KBEdge.target_node_id.in_(root_ids)),
        )
        .all()
    )
    hop1_ids: set[str] = set()
    for e in hop1_edges:
        if e.source_node_id in root_ids:
            hop1_ids.add(e.target_node_id)
        if e.target_node_id in root_ids:
            hop1_ids.add(e.source_node_id)
    hop1_ids -= root_ids
    if not hop1_ids:
        return set()

    # Hop 2 through curated shelf children (feature/pillar/topic)
    shelf_ids = {
        n.id
        for n in db.query(KBNode)
        .filter(
            KBNode.id.in_(hop1_ids),
            KBNode.node_type.in_(_SHELF_NODE_TYPES),
            KBNode.status.notin_(("archived", "superseded")),
        )
        .all()
    }
    subtree_ids = set(hop1_ids)
    if shelf_ids:
        hop2_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                KBEdge.relation_type != "SUPERSEDES",
                or_(KBEdge.source_node_id.in_(shelf_ids), KBEdge.target_node_id.in_(shelf_ids)),
            )
            .all()
        )
        for e in hop2_edges:
            if e.source_node_id in shelf_ids:
                subtree_ids.add(e.target_node_id)
            if e.target_node_id in shelf_ids:
                subtree_ids.add(e.source_node_id)

    return subtree_ids - root_ids


def _would_create_cycle(
    db: Session,
    source_node_id: str,
    target_node_id: str,
    relation_type: str,
) -> bool:
    """Return True if adding (source_node_id, target_node_id, relation_type) creates a containment cycle."""
    active_nodes = (
        db.query(KBNode.id)
        .filter(KBNode.status.notin_(("archived", "superseded")))
        .all()
    )
    active_ids = {str(r[0]) for r in active_nodes}
    active_ids.add(source_node_id)
    active_ids.add(target_node_id)
    active_edges = list(db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all())
    probe = KBEdge(
        source_node_id=source_node_id,
        target_node_id=target_node_id,
        relation_type=relation_type,
        weight=1.0,
    )
    active_edges.append(probe)
    return _detect_containment_cycle(active_ids, active_edges)


def _expire_node_active_edges(db: Session, node_id: str, *, now: datetime) -> int:
    """Bi-temporally expire active non-SUPERSEDES edges incident to ``node_id`` (never db.delete)."""
    active_edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.valid_to.is_(None),
            KBEdge.relation_type != "SUPERSEDES",
            or_(KBEdge.source_node_id == node_id, KBEdge.target_node_id == node_id),
        )
        .all()
    )
    for e in active_edges:
        e.valid_to = now
    return len(active_edges)


def supersede_node(
    db: Session,
    old_key: str,
    new_key: str,
    *,
    reason: str | None = None,
    organizer: KnowledgeOrganizer | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Explicitly supersede ``old_key`` with ``new_key`` (e.g. project/entity rename or cross-type merge).

    Re-links active child/associative/execution edges from ``old_node`` onto ``new_node``
    (skipping exact duplicates and cycles, expiring old edges via ``valid_to = now``),
    marks ``old_node.status = 'superseded'``, creates ``new_node --SUPERSEDES--> old_node``,
    syncs FTS5, and validates via ``assert_graph_invariants``.
    """
    org = organizer or KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    validator = OntologyValidator(get_default_ontology())
    ts = now or utcnow()

    def _resolve(ref: str) -> KBNode | None:
        clean = (ref or "").strip()
        if not clean:
            return None
        return (
            db.query(KBNode)
            .filter(or_(KBNode.canonical_key == clean, KBNode.id == clean, KBNode.canonical_key == clean.lower()))
            .first()
        )

    old_node = _resolve(old_key)
    new_node = _resolve(new_key)
    if old_node is None:
        raise ValueError(f"Old node '{old_key}' not found.")
    if new_node is None:
        raise ValueError(f"New node '{new_key}' not found.")
    if old_node.id == new_node.id:
        raise ValueError("Cannot supersede a node with itself.")
    if not validator.check_supersedes_acyclic(db, new_node.id, old_node.id):
        raise ValueError(f"SUPERSEDES edge {new_node.canonical_key} -> {old_node.canonical_key} would create a cycle.")

    before_stats = capture_graph_stats(db)
    if old_node.node_type in HUB_ANCHOR_TYPES and new_node.node_type in HUB_ANCHOR_TYPES:
        for l2_id, hubs in before_stats.l2_project_hub_map.items():
            if old_node.id in hubs:
                hubs.add(new_node.id)

    active_edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.valid_to.is_(None),
            KBEdge.relation_type != "SUPERSEDES",
            or_(KBEdge.source_node_id == old_node.id, KBEdge.target_node_id == old_node.id),
        )
        .all()
    )

    edges_relinked = 0
    edges_expired = 0
    edges_skipped = 0

    for edge in active_edges:
        new_src = new_node.id if edge.source_node_id == old_node.id else edge.source_node_id
        new_tgt = new_node.id if edge.target_node_id == old_node.id else edge.target_node_id
        edge.valid_to = ts
        edges_expired += 1

        if new_src == new_tgt:
            edges_skipped += 1
            continue

        dup = (
            db.query(KBEdge)
            .filter(
                KBEdge.source_node_id == new_src,
                KBEdge.target_node_id == new_tgt,
                KBEdge.relation_type == edge.relation_type,
                KBEdge.valid_to.is_(None),
            )
            .first()
        )
        if dup is not None:
            dup.weight = max(float(dup.weight), float(edge.weight))
            edges_skipped += 1
            continue

        if _would_create_cycle(db, new_src, new_tgt, edge.relation_type):
            edges_skipped += 1
            continue

        meta: dict[str, Any] = {}
        try:
            meta = json.loads(edge.metadata_json or "{}")
        except Exception:
            meta = {}
        meta["relinked_from"] = old_node.canonical_key
        meta["relinked_at"] = ts.isoformat()

        db.add(
            KBEdge(
                source_node_id=new_src,
                target_node_id=new_tgt,
                relation_type=edge.relation_type,
                weight=edge.weight,
                metadata_json=json.dumps(meta, default=str),
                valid_from=ts,
            )
        )
        db.flush()
        edges_relinked += 1

    # Merge old node title & aliases into new node so historical references still resolve
    try:
        old_aliases = json.loads(old_node.aliases_json or "[]")
    except Exception:
        old_aliases = []
    try:
        new_aliases = json.loads(new_node.aliases_json or "[]")
    except Exception:
        new_aliases = []
    merged_aliases = list(dict.fromkeys([*new_aliases, old_node.title, *old_aliases]))
    new_node.aliases_json = json.dumps([a for a in merged_aliases if a])
    new_node.updated_at = ts

    # Mark old node superseded with bi-temporal metadata
    try:
        old_attrs = json.loads(old_node.attributes_json or "{}")
    except Exception:
        old_attrs = {}
    old_attrs["superseded_at"] = ts.isoformat()
    old_attrs["superseded_by"] = new_node.canonical_key
    if reason:
        old_attrs["superseded_reason"] = reason
    old_node.attributes_json = json.dumps(old_attrs, default=str)
    old_node.status = "superseded"
    old_node.importance = min(float(old_node.importance), 0.15)
    old_node.updated_at = ts

    # Create active SUPERSEDES edge: new_node --SUPERSEDES--> old_node
    existing_sup = (
        db.query(KBEdge)
        .filter(
            KBEdge.source_node_id == new_node.id,
            KBEdge.target_node_id == old_node.id,
            KBEdge.relation_type == "SUPERSEDES",
            KBEdge.valid_to.is_(None),
        )
        .first()
    )
    if existing_sup is None:
        org.link_nodes(
            db,
            new_node.id,
            old_node.id,
            "SUPERSEDES",
            weight=1.0,
            metadata={"superseded_at": ts.isoformat(), "reason": reason or ""},
        )

    db.flush()
    _sync_node_fts(db, old_node)
    _sync_node_fts(db, new_node)
    assert_graph_invariants(db, before_stats)

    return {
        "ok": True,
        "old_node_id": old_node.id,
        "old_key": old_node.canonical_key,
        "new_node_id": new_node.id,
        "new_key": new_node.canonical_key,
        "edges_expired": edges_expired,
        "edges_relinked": edges_relinked,
        "edges_skipped": edges_skipped,
        "reason": reason,
    }


def _default_relation_for(child_type: str, parent_type: str) -> str:
    if parent_type == "goal":
        return "ADVANCES"
    if parent_type == "person":
        return "ASSOCIATED_WITH"
    if parent_type == "priority":
        return "ASSOCIATED_WITH"
    if child_type == "decision":
        return "DECIDED_FOR"
    if child_type == "checkpoint":
        return "HAS_CHECKPOINT"
    if child_type == "handoff":
        return "HAS_HANDOFF"
    if child_type == "task":
        return "PART_OF"
    if child_type == "habit_pattern":
        return "OBSERVED_IN"
    if child_type == "blocker":
        return "BLOCKS"
    return "BELONGS_TO"


def load_live_skeleton(db: Session) -> list[dict[str, Any]]:
    """Load active parent hubs (`goal`, `project`, `priority`, `person`, `task`) from `kb_nodes`."""
    rows = (
        db.query(KBNode)
        .filter(KBNode.status.notin_(("superseded", "archived")), KBNode.node_type.in_(_SKELETON_TYPES))
        .order_by(KBNode.updated_at.desc())
        .all()
    )
    out: list[dict[str, Any]] = []
    for n in rows:
        try:
            aliases = json.loads(n.aliases_json or "[]")
        except Exception:
            aliases = []
        out.append(
            {
                "id": n.id,
                "canonical_key": n.canonical_key,
                "node_type": n.node_type,
                "title": n.title,
                "aliases": [str(a) for a in aliases if a],
            }
        )
    return out


class OntologyIngestionPipeline:
    """Single ontology-governed ingestion pipeline for every IRIS data stream."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        ontology: IrisOntology | None = None,
        validator: OntologyValidator | None = None,
        policy: ContextPolicyEngine | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )
        self.ontology = ontology or get_default_ontology()
        self.validator = validator or OntologyValidator(self.ontology)
        self.policy = policy or ContextPolicyEngine()

    def ingest(self, db: Session, envelope: IngestEnvelope) -> IngestResult:
        """Execute deterministic 5-step ontology-governed ingestion (caller controls commit)."""
        result = IngestResult()
        ts = envelope.timestamp or utcnow()

        # 1. Deduplicate if fingerprint already exists in kb_episodes
        if envelope.fingerprint:
            for (s_json,) in (
                db.query(KBEpisode.structured_json)
                .filter(KBEpisode.source_type == envelope.source_type)
                .all()
            ):
                try:
                    meta = json.loads(s_json or "{}")
                    if meta.get("import_fingerprint") == envelope.fingerprint:
                        result.skipped_duplicate = True
                        return result
                except Exception:
                    continue

        # 2. Ground against live graph skeleton & resolve project_hint / shelf_path
        from app.mcp.librarian import LibrarianOrchestrator

        librarian = LibrarianOrchestrator(organizer=self.organizer)
        skeleton = load_live_skeleton(db)
        matched_hubs: dict[str, KBNode] = {}
        envelope_shelf_node: KBNode | None = None

        if envelope.shelf_path:
            envelope_shelf_node = librarian.attach(
                db,
                envelope.shelf_path,
                project_hint=envelope.project_hint,
                source_client=envelope.source_client or "iris",
            )
            if envelope_shelf_node is not None:
                matched_hubs[envelope_shelf_node.canonical_key] = envelope_shelf_node
                result.nodes_by_key[envelope_shelf_node.canonical_key] = envelope_shelf_node.id
                if envelope_shelf_node.node_type == "project":
                    result.project_key = envelope_shelf_node.canonical_key

        if envelope.project_hint:
            proj_node = self.organizer.resolve_or_create_node(
                db,
                "project",
                envelope.project_hint,
                source_client=envelope.source_client,
                importance=0.85,
            )
            if envelope_shelf_node is None:
                matched_hubs[proj_node.canonical_key] = proj_node
            result.project_key = proj_node.canonical_key
            result.nodes_by_key[proj_node.canonical_key] = proj_node.id

        # Match free-form text against existing skeleton hubs (project, goal, person, priority)
        if envelope.raw_content and not envelope.structured_nodes:
            haystack = envelope.raw_content[:3000].lower()
            for hub in skeleton:
                ck = hub["canonical_key"]
                if ck == "project:general" or ck in matched_hubs:
                    continue
                slug = ck.split(":", 1)[-1]
                terms = list(dict.fromkeys([slug, hub["title"], *(hub.get("aliases") or [])]))
                if any(
                    len(str(t).strip()) >= 3
                    and re.search(rf"\b{re.escape(str(t).strip().lower())}\b", haystack)
                    for t in terms
                ):
                    node = db.query(KBNode).filter(KBNode.id == hub["id"]).first()
                    if node is not None:
                        matched_hubs[node.canonical_key] = node
                        result.nodes_by_key[node.canonical_key] = node.id
                        if result.project_key is None and node.node_type == "project":
                            result.project_key = node.canonical_key

        # 3. Record lossless raw episode in kb_episodes (policy-free)
        episode: KBEpisode | None = None
        if envelope.record_episode:
            meta = dict(envelope.structured_meta or {})
            if envelope.fingerprint:
                meta["import_fingerprint"] = envelope.fingerprint
            if envelope.fingerprint_only:
                meta["fingerprint_only"] = True
            stored_raw = (
                f"[fingerprint-only import: {meta.get('title') or envelope.source_type}]"
                if envelope.fingerprint_only
                else envelope.raw_content
            )
            episode = KBEpisode(
                source_type=envelope.source_type,
                source_client=envelope.source_client or "iris",
                project_key=result.project_key,
                raw_content=stored_raw,
                structured_json=json.dumps(meta, default=str),
                linked_node_ids_json="[]",
                created_at=ts,
            )
            db.add(episode)
            db.flush()
            result.episode_id = episode.id

        # 4. Obtain candidate nodes & edges (structured vs LLM vs deterministic heuristic)
        candidate_nodes: list[dict[str, Any]] = []
        candidate_edges: list[dict[str, Any]] = list(envelope.structured_edges or [])

        if envelope.structured_nodes is not None:
            candidate_nodes = list(envelope.structured_nodes)
        elif envelope.llm_extractor_fn is not None or envelope.use_llm_extractor:
            ext_nodes, ext_edges = self._run_llm_extractor(
                envelope.raw_content,
                skeleton,
                envelope.llm_extractor_fn,
            )
            candidate_nodes = ext_nodes
            candidate_edges.extend(ext_edges)
        elif envelope.raw_content.strip():
            candidate_nodes = self.organizer._heuristic_extract(envelope.raw_content)

        # 5. Pre-commit Ontology Validation for nodes
        resolved_nodes: dict[str, KBNode] = dict(matched_hubs)
        alias_key_map: dict[str, KBNode] = {}  # maps temp_id / explicit canonical_key -> KBNode
        for ck, n in matched_hubs.items():
            alias_key_map[ck] = n
            alias_key_map[n.id] = n

        created_child_records: list[tuple[KBNode, dict[str, Any]]] = []
        has_explicit_supersedes = any(
            str(e.get("relation_type") or e.get("relation") or "").strip().upper() == "SUPERSEDES"
            for e in candidate_edges
        )

        for idx, spec in enumerate(candidate_nodes):
            raw_type = str(spec.get("node_type") or "")
            try:
                canonical_type = self.validator.normalize_node_type(raw_type)
            except OntologyValidationError as exc:
                result.rejected_nodes.append({"spec": spec, "reason": str(exc)})
                continue

            title = str(spec.get("title") or envelope.raw_content[:140] or canonical_type).strip()
            summary = str(spec.get("summary") or title).strip()
            explicit_key = spec.get("canonical_key")

            # Pre-Dedup Layer 1 Noise Gate: reject conversational questions/filler & ephemeral schedule blocks
            # before embedding or semantic reconciliation (raw provenance stays in kb_episodes).
            from app.mcp.gateway import BRIDGE_TYPES, BrainGateway, filter_layer1_noise

            is_noise, noise_reason = filter_layer1_noise(
                canonical_type,
                title,
                summary,
                source_type=envelope.source_type,
            )
            if is_noise:
                result.reconciliation_stats["filtered_noise"] = (
                    result.reconciliation_stats.get("filtered_noise", 0) + 1
                )
                result.rejected_nodes.append(
                    {"spec": spec, "reason": f"layer1_noise:{noise_reason}"}
                )
                continue

            attrs = dict(spec.get("attributes") or {})
            if episode is not None and "episode_id" not in attrs:
                attrs["episode_id"] = episode.id

            topic_key = str(spec.get("topic_key") or attrs.get("topic_key") or "").strip().lower()
            if not topic_key and self.ontology.is_functional_by_parent_topic(canonical_type):
                topic_key = _derive_topic_key(title, summary)
            if topic_key:
                attrs["topic_key"] = topic_key

            # Cross-Project Bridge Dedup Guard: shared `tech` & `concept` nodes deduplicate GLOBALLY
            reconciled_node: KBNode | None = None
            if canonical_type in BRIDGE_TYPES:
                gw_helper = BrainGateway(organizer=self.organizer, policy=self.policy, ontology=self.ontology)
                bridge_hit = gw_helper.find_global_bridge_match(db, canonical_type, title, summary)
                if bridge_hit is not None:
                    # Merge variant title into aliases and preserve existing canonical bridge node
                    existing_aliases = []
                    try:
                        existing_aliases = json.loads(bridge_hit.aliases_json or "[]")
                    except Exception:
                        existing_aliases = []
                    incoming_aliases = [*(spec.get("aliases") or []), title]
                    merged_aliases = list(dict.fromkeys([*existing_aliases, *(a for a in incoming_aliases if a)]))
                    bridge_hit.aliases_json = json.dumps(merged_aliases)
                    bridge_hit.updated_at = ts
                    bridge_hit.last_accessed_at = ts
                    db.flush()
                    from app.mcp.organizer import _sync_node_fts

                    _sync_node_fts(db, bridge_hit)
                    reconciled_node = bridge_hit
                    result.reconciliation_stats["noop"] += 1

            # Phase 7.2 + Librarian Hot-Path Shelving:
            # Resolve deepest matching shelf (via explicit shelf_path, parent_key, or Librarian matcher)
            # BEFORE creating any new Layer 1 knowledge/decision/fact/preference/identity node.
            item_shelf_path = spec.get("shelf_path")
            spec_shelf_node: KBNode | None = None
            if isinstance(item_shelf_path, list) and item_shelf_path:
                spec_shelf_node = librarian.attach(
                    db,
                    item_shelf_path,
                    project_hint=envelope.project_hint,
                    source_client=envelope.source_client or "iris",
                )
                if spec_shelf_node is not None:
                    alias_key_map[spec_shelf_node.canonical_key] = spec_shelf_node
                    alias_key_map[spec_shelf_node.id] = spec_shelf_node
                    result.nodes_by_key[spec_shelf_node.canonical_key] = spec_shelf_node.id

            req_parent = str(spec.get("parent_key") or "").strip().lower()
            if spec_shelf_node is not None:
                parent_candidates = [spec_shelf_node]
            elif req_parent and req_parent in alias_key_map:
                parent_candidates = [alias_key_map[req_parent]]
            elif envelope_shelf_node is not None:
                parent_candidates = [envelope_shelf_node]
            else:
                parent_candidates = list(matched_hubs.values())

            # Librarian hot-path descent: if attached to a top-level project/domain hub,
            # descend to the deepest matching child shelf when content clearly matches one.
            if (
                spec_shelf_node is None
                and envelope_shelf_node is None
                and parent_candidates
                and canonical_type not in ("self", "project", "domain", "feature", "pillar", "topic")
            ):
                primary_p = parent_candidates[0]
                if primary_p.node_type in ("project", "domain"):
                    deep_shelf = librarian.attach(
                        db,
                        primary_p.canonical_key,
                        content=f"{title} {summary}",
                        source_client=envelope.source_client or "iris",
                        allow_create_domain=False,
                    )
                    if deep_shelf is not None and deep_shelf.id != primary_p.id:
                        parent_candidates = [deep_shelf]
                        alias_key_map[deep_shelf.canonical_key] = deep_shelf
                        alias_key_map[deep_shelf.id] = deep_shelf
                        result.nodes_by_key[deep_shelf.canonical_key] = deep_shelf.id

            # If no hub matched yet for fact/decision/knowledge, check Librarian life-domain matcher
            if not parent_candidates and canonical_type in ("fact", "decision", "knowledge"):
                inferred_shelf = librarian.attach(
                    db,
                    None,
                    content=f"{title} {summary} {envelope.raw_content[:300]}",
                    source_client=envelope.source_client or "iris",
                    allow_create_domain=True,
                )
                if inferred_shelf is not None:
                    parent_candidates = [inferred_shelf]
                    alias_key_map[inferred_shelf.canonical_key] = inferred_shelf
                    alias_key_map[inferred_shelf.id] = inferred_shelf
                    result.nodes_by_key[inferred_shelf.canonical_key] = inferred_shelf.id
                    matched_hubs[inferred_shelf.canonical_key] = inferred_shelf

            # User-level node types default to self:kirtan when no project hub matches
            # so repeated global preferences/identities/habits/priorities deduplicate properly.
            if not parent_candidates and canonical_type in ("preference", "identity", "habit_pattern", "priority"):
                self_anchor = ensure_self_anchor(db, self.organizer)
                parent_candidates = [self_anchor]
                alias_key_map[self_anchor.canonical_key] = self_anchor
                alias_key_map[self_anchor.id] = self_anchor

            # Hard no-orphan guard for Layer 1 fact/decision/knowledge nodes:
            # if no Tier 1 parent hub resolves and no explicit edge anchors this node,
            # keep raw text strictly in kb_episodes and do not create a DEGREE=0 star.
            if canonical_type in ("fact", "decision", "knowledge") and not parent_candidates:
                spec_refs = {
                    str(v).strip()
                    for v in (spec.get("temp_id"), spec.get("canonical_key"))
                    if v and str(v).strip()
                }
                has_explicit_edge = bool(
                    spec_refs
                    and any(
                        str(e.get("source_key") or "").strip() in spec_refs
                        or str(e.get("target_key") or "").strip() in spec_refs
                        for e in candidate_edges
                    )
                )
                if not has_explicit_edge:
                    result.reconciliation_stats["dropped_unanchored"] = (
                        result.reconciliation_stats.get("dropped_unanchored", 0) + 1
                    )
                    result.reconciliation_stats["filtered_noise"] = (
                        result.reconciliation_stats.get("filtered_noise", 0) + 1
                    )
                    result.rejected_nodes.append(
                        {"spec": spec, "reason": "unanchored_layer1_orphan"}
                    )
                    continue

            pending_cross_supersede: KBNode | None = None
            explicit_supersedes_key = str(spec.get("supersedes_key") or "").strip() or None

            if (
                reconciled_node is None
                and not has_explicit_supersedes
                and canonical_type in COMPATIBLE_L1_SUPERSEDE_TYPES
                and (parent_candidates or explicit_supersedes_key)
            ):
                search_parents = parent_candidates or [None]
                for pnode in search_parents:
                    matched_old, _sim, is_sup = self._find_cross_type_subtree_match(
                        db,
                        parent_node_id=pnode.id if pnode is not None else None,
                        node_type=canonical_type,
                        title=title,
                        summary=summary,
                        topic_key=topic_key,
                        supersedes_key=explicit_supersedes_key,
                        supersedes_topic_key=spec.get("supersedes_topic_key"),
                        cross_type_or_multihop_only=(explicit_supersedes_key is None),
                    )
                    if matched_old is not None:
                        if is_sup:
                            pending_cross_supersede = matched_old
                        else:
                            reconciled_node = self._merge_compatible_node(
                                db,
                                matched_old,
                                incoming_type=canonical_type,
                                title=title,
                                summary=summary,
                                attributes=attrs,
                                source_client=envelope.source_client or "iris",
                                timestamp=ts,
                            )
                            result.reconciliation_stats["merged"] += 1
                        break

            if (
                reconciled_node is None
                and pending_cross_supersede is None
                and not has_explicit_supersedes
                and parent_candidates
            ):
                if canonical_type in RECONCILABLE_TYPES:
                    for pnode in parent_candidates:
                        outcome = reconcile_candidate(
                            db,
                            self.organizer,
                            self.policy,
                            parent_node_id=pnode.id,
                            node_type=canonical_type,
                            title=title,
                            summary=summary,
                            topic_key=topic_key,
                            supersedes_topic_key=spec.get("supersedes_topic_key"),
                            source_client=envelope.source_client or "iris",
                            episode_id=episode.id if episode is not None else None,
                            attributes=attrs,
                            timestamp=ts,
                            use_llm_merge=envelope.use_llm_extractor,
                            llm_merge_fn=envelope.llm_merge_fn,
                        )
                        if outcome.action != "ADD" and outcome.node is not None:
                            reconciled_node = outcome.node
                            stat_map = {"MERGE": "merged", "UPDATE": "updated", "NOOP": "noop"}
                            stat_key = stat_map.get(outcome.action)
                            if stat_key:
                                result.reconciliation_stats[stat_key] += 1
                            break

                # Fallback Phase 7.1 functional sibling match (e.g. priority under a parent)
                if (
                    reconciled_node is None
                    and self.ontology.is_functional_by_parent_topic(canonical_type)
                ):
                    for pnode in parent_candidates:
                        reused = self._find_functional_sibling(
                            db,
                            parent_node_id=pnode.id,
                            node_type=canonical_type,
                            title=title,
                            summary=summary,
                            topic_key=topic_key,
                            supersedes_topic_key=spec.get("supersedes_topic_key"),
                        )
                        if reused is not None:
                            reconciled_node = self.organizer.update_node_in_place_with_history(
                                db,
                                reused,
                                title,
                                summary,
                                new_attributes=attrs,
                                source_client=envelope.source_client or "iris",
                                timestamp=ts,
                            )
                            result.reconciliation_stats["updated"] += 1
                            break

            if reconciled_node is not None:
                node = reconciled_node
            else:
                # Generate unique key for non-hub episodic items when no explicit canonical_key is supplied
                if not explicit_key and canonical_type in ("decision", "fact", "preference", "checkpoint", "handoff", "blocker"):
                    base_slug = self.validator.normalize_canonical_key(canonical_type, title[:60]).split(":", 1)[-1]
                    ep_tag = episode.id if episode is not None else int(ts.timestamp())
                    explicit_key = f"{canonical_type}:{base_slug}-{ep_tag}-{idx}"

                if "sources" not in attrs:
                    attrs["sources"] = [envelope.source_client or "iris"]

                node = self.organizer.resolve_or_create_node(
                    db,
                    canonical_type,
                    title,
                    canonical_key=explicit_key,
                    summary=summary,
                    aliases=spec.get("aliases"),
                    attributes=attrs,
                    ref_table=spec.get("ref_table"),
                    ref_id=spec.get("ref_id"),
                    sensitivity=str(spec.get("sensitivity") or "operational"),
                    importance=float(spec.get("importance", 0.75 if canonical_type in ("decision", "priority") else 0.6)),
                    status=str(spec["status"]) if spec.get("status") else None,
                    source_client=envelope.source_client or "iris",
                )
                if canonical_type in RECONCILABLE_TYPES:
                    result.reconciliation_stats["added"] += 1

                if pending_cross_supersede is not None and pending_cross_supersede.id != node.id:
                    if self.validator.check_supersedes_acyclic(db, node.id, pending_cross_supersede.id):
                        self._apply_bitemporal_supersede(
                            db,
                            old_node=pending_cross_supersede,
                            new_node=node,
                            timestamp=ts,
                            reason=spec.get("supersedes_reason") or "cross_type_semantic_update",
                        )
                        result.superseded_node_ids.append(pending_cross_supersede.id)
                        result.edges_created += 1

            resolved_nodes[node.canonical_key] = node
            alias_key_map[node.canonical_key] = node
            alias_key_map[node.id] = node
            if spec.get("temp_id"):
                alias_key_map[str(spec["temp_id"])] = node
            if spec.get("canonical_key"):
                alias_key_map[str(spec["canonical_key"])] = node
            result.nodes_by_key[node.canonical_key] = node.id
            if node.node_type == "project" and result.project_key is None:
                result.project_key = node.canonical_key
                matched_hubs[node.canonical_key] = node

            if parent_candidates:
                spec = dict(spec)
                spec["_resolved_parent_key"] = parent_candidates[0].canonical_key
            created_child_records.append((node, spec))

        # Auto-generate parent hub edges for extracted child nodes when no explicit edge was supplied
        if not candidate_edges and (matched_hubs or any(s.get("_resolved_parent_key") for _, s in created_child_records)):
            for child_node, spec in created_child_records:
                if child_node.canonical_key in matched_hubs:
                    continue
                resolved_pk = str(spec.get("_resolved_parent_key") or "").strip().lower()
                req_parent = str(spec.get("parent_key") or "").strip().lower()
                if resolved_pk and resolved_pk in alias_key_map:
                    parents = [alias_key_map[resolved_pk]]
                elif req_parent and req_parent in alias_key_map:
                    parents = [alias_key_map[req_parent]]
                else:
                    parents = list(matched_hubs.values())
                for pnode in parents:
                    if pnode.id == child_node.id:
                        continue
                    rel = str(spec.get("relation") or spec.get("relation_type") or "").strip().upper()
                    if not rel:
                        rel = _default_relation_for(child_node.node_type, pnode.node_type)
                    candidate_edges.append(
                        {
                            "source_key": child_node.id,
                            "target_key": pnode.id,
                            "relation_type": rel,
                            "supersedes_topic_key": spec.get("supersedes_topic_key"),
                        }
                    )

        # 6. Pre-commit Ontology Validation for edges + Functional Temporal SUPERSEDES
        for edge_spec in candidate_edges:
            src_ref = str(edge_spec.get("source_key") or edge_spec.get("source_id") or "")
            tgt_ref = str(edge_spec.get("target_key") or edge_spec.get("target_id") or "")
            rel = str(edge_spec.get("relation_type") or edge_spec.get("relation") or "").strip().upper()

            src_node = alias_key_map.get(src_ref) or db.query(KBNode).filter(
                or_(KBNode.id == src_ref, KBNode.canonical_key == src_ref)
            ).first()
            tgt_node = alias_key_map.get(tgt_ref) or db.query(KBNode).filter(
                or_(KBNode.id == tgt_ref, KBNode.canonical_key == tgt_ref)
            ).first()

            if src_node is None or tgt_node is None:
                result.rejected_edges.append(
                    {"edge": edge_spec, "reason": "Source or target node not found."}
                )
                continue

            valid, reason = self.validator.validate_edge(src_node.node_type, rel, tgt_node.node_type)
            if (
                not valid
                and rel == "SUPERSEDES"
                and src_node.node_type in COMPATIBLE_L1_SUPERSEDE_TYPES
                and tgt_node.node_type in COMPATIBLE_L1_SUPERSEDE_TYPES
            ):
                valid, reason = True, ""
            if not valid:
                result.rejected_edges.append({"edge": edge_spec, "reason": reason})
                continue

            if rel == "SUPERSEDES":
                if not self.validator.check_supersedes_acyclic(db, src_node.id, tgt_node.id):
                    result.rejected_edges.append(
                        {"edge": edge_spec, "reason": "SUPERSEDES edge would create a cycle."}
                    )
                    continue
                self._apply_bitemporal_supersede(
                    db,
                    old_node=tgt_node,
                    new_node=src_node,
                    timestamp=ts,
                    reason=str(edge_spec.get("reason") or "explicit_supersedes"),
                )
                result.superseded_node_ids.append(tgt_node.id)
                result.edges_created += 1
                continue

            self.organizer.link_nodes(
                db,
                src_node.id,
                tgt_node.id,
                rel,
                weight=float(edge_spec.get("weight", 1.0)),
                metadata=edge_spec.get("metadata"),
            )
            result.edges_created += 1

        # Update episode provenance links + Phase 7 self anchor, bridges, and zero-orphan execution anchoring
        self_node: KBNode | None = None
        execution_classes = self.ontology.get_classes_by_layer("execution")
        project_nodes_in_turn = [n for n in resolved_nodes.values() if n.node_type == "project"]

        if project_nodes_in_turn or any(
            n.node_type in ("identity", "preference", "habit_pattern") or n.node_type in execution_classes
            for n in resolved_nodes.values()
        ):
            self_node = ensure_self_anchor(db, self.organizer)
            resolved_nodes[self_node.canonical_key] = self_node

            for pnode in project_nodes_in_turn:
                self.organizer.link_nodes(db, self_node.id, pnode.id, "WORKS_ON", weight=1.0)

            for n in list(resolved_nodes.values()):
                if n.node_type in ("identity", "preference", "habit_pattern"):
                    self.organizer.link_nodes(db, n.id, self_node.id, "DEFINES", weight=1.0)
                elif n.node_type == "goal":
                    # Guarantee every goal is anchored to a project/domain hub or self:kirtan
                    # so goal nodes and task--ADVANCES-->goal chains are never unreachable islands.
                    if not self._has_active_hub_anchor(db, n.id):
                        target = self._resolve_goal_anchor_hub(
                            db,
                            goal_node=n,
                            project_nodes_in_turn=project_nodes_in_turn,
                            matched_hubs=matched_hubs,
                            self_node=self_node,
                        )
                        self.organizer.link_nodes(db, n.id, target.id, "TARGETS", weight=0.9)
                elif n.node_type in execution_classes:
                    # Guarantee zero floating execution orphans
                    has_any_edge = (
                        db.query(KBEdge)
                        .filter(
                            KBEdge.valid_to.is_(None),
                            or_(KBEdge.source_node_id == n.id, KBEdge.target_node_id == n.id),
                        )
                        .first()
                        is not None
                    )
                    if not has_any_edge:
                        target = project_nodes_in_turn[0] if project_nodes_in_turn else self_node
                        rel = "TARGETS" if n.node_type in ("goal", "priority", "task") else "BELONGS_TO"
                        self.organizer.link_nodes(db, n.id, target.id, rel, weight=0.9)

        # Upward bridge extraction (tech & concept) from raw_content onto parent project hub
        if project_nodes_in_turn and envelope.raw_content.strip():
            bridge_nodes = attach_bridges_for_text(
                db,
                self.organizer,
                envelope.raw_content[:3000],
                project_nodes_in_turn[0],
                source_client=envelope.source_client or "iris",
            )
            for bn in bridge_nodes:
                resolved_nodes[bn.canonical_key] = bn

        all_node_ids = list(dict.fromkeys(n.id for n in resolved_nodes.values()))
        result.node_ids = all_node_ids
        if episode is not None:
            if result.project_key and not episode.project_key:
                episode.project_key = result.project_key
            episode.linked_node_ids_json = json.dumps(all_node_ids)
            db.flush()

        return result

    def _find_cross_type_subtree_match(
        self,
        db: Session,
        *,
        parent_node_id: str | None,
        node_type: str,
        title: str,
        summary: str,
        topic_key: str,
        supersedes_key: str | None = None,
        supersedes_topic_key: str | None = None,
        cross_type_or_multihop_only: bool = False,
    ) -> tuple[KBNode | None, float, bool]:
        """Search owning hub subtree (up to 2 hops) across COMPATIBLE_L1_SUPERSEDE_TYPES.

        Returns ``(matched_node, cosine_sim, is_supersede)``.
        When ``cross_type_or_multihop_only=True``, leaves 1-hop same-type siblings to
        ``reconcile_candidate`` so existing NOOP/MERGE/source-authority/in-place history
        semantics remain 100% preserved.
        """
        if supersedes_key:
            explicit = (
                db.query(KBNode)
                .filter(
                    or_(KBNode.canonical_key == supersedes_key, KBNode.id == supersedes_key),
                    KBNode.status.notin_(("archived", "superseded")),
                )
                .first()
            )
            if explicit is not None:
                return explicit, 1.0, True

        if not parent_node_id:
            return None, 0.0, False

        direct_sibling_ids: set[str] = set()
        if cross_type_or_multihop_only:
            direct_edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    KBEdge.relation_type != "SUPERSEDES",
                    or_(KBEdge.source_node_id == parent_node_id, KBEdge.target_node_id == parent_node_id),
                )
                .all()
            )
            direct_sibling_ids = {
                (e.target_node_id if e.source_node_id == parent_node_id else e.source_node_id)
                for e in direct_edges
            }

        subtree_ids = _collect_hub_subtree_node_ids(db, parent_node_id)
        if not subtree_ids:
            return None, 0.0, False

        candidates = (
            db.query(KBNode)
            .filter(
                KBNode.id.in_(subtree_ids),
                KBNode.node_type.in_(COMPATIBLE_L1_SUPERSEDE_TYPES),
                KBNode.status.notin_(("archived", "superseded")),
            )
            .all()
        )
        if not candidates:
            return None, 0.0, False

        incoming_text = f"{title} {summary}".strip()
        norm_in_title = _norm_title_text(title)
        in_tokens = _subject_tokens(incoming_text)
        has_update_sig = _has_update_supersede_signal(incoming_text)
        typed_blob = self.organizer.embeddings.embed_text(f"{node_type} {title} {summary}")
        plain_blob = self.organizer.embeddings.embed_text(incoming_text)

        best_node: KBNode | None = None
        best_sim: float = -1.0
        best_is_supersede = False

        for old in candidates:
            if cross_type_or_multihop_only and old.node_type == node_type and old.id in direct_sibling_ids:
                continue
            try:
                old_attrs = json.loads(old.attributes_json or "{}")
            except Exception:
                old_attrs = {}
            old_topic = str(old_attrs.get("topic_key") or "").strip().lower()
            old_text = f"{old.title} {old.summary}".strip()

            # Explicit supersedes_topic_key match
            if supersedes_topic_key and old_topic and supersedes_topic_key.strip().lower() == old_topic:
                return old, 1.0, True

            old_plain_blob = self.organizer.embeddings.embed_text(old_text)
            cos = max(
                _cosine_blobs(typed_blob, old.embedding_blob),
                _cosine_blobs(plain_blob, old_plain_blob),
            )
            norm_old_title = _norm_title_text(old.title)
            exact_title = bool(norm_in_title and norm_in_title == norm_old_title)

            old_tokens = _subject_tokens(old_text)
            shared = in_tokens & old_tokens
            overlap = len(shared) / max(1, min(len(in_tokens), len(old_tokens))) if (in_tokens and old_tokens) else 0.0

            near_identical = exact_title or cos >= 0.88
            update_match = has_update_sig and (
                near_identical
                or cos >= 0.55
                or (overlap >= 0.5 and len(shared) >= 2)
                or (topic_key and old_topic and topic_key == old_topic)
            )

            if not (near_identical or update_match):
                continue

            is_sup = False
            if has_update_sig:
                is_sup = True
            elif _texts_contradict(incoming_text, old_text) and (
                (old.summary or "").strip().lower() != (summary or "").strip().lower()
            ):
                is_sup = True

            effective_score = 1.0 if exact_title else cos
            if effective_score > best_sim:
                best_sim = effective_score
                best_node = old
                best_is_supersede = is_sup

        if best_node is None:
            return None, 0.0, False
        return best_node, best_sim, best_is_supersede

    def _merge_compatible_node(
        self,
        db: Session,
        existing: KBNode,
        *,
        incoming_type: str,
        title: str,
        summary: str,
        attributes: dict[str, Any],
        source_client: str,
        timestamp: datetime,
    ) -> KBNode:
        """Merge an equivalent cross-type match in-place, preserving the higher-specificity type."""
        if _TYPE_SPECIFICITY.get(incoming_type, 0) > _TYPE_SPECIFICITY.get(existing.node_type, 0):
            existing.node_type = incoming_type

        try:
            attrs = json.loads(existing.attributes_json or "{}")
        except Exception:
            attrs = {}
        sources = list(attrs.get("sources") or [])
        for src in [existing.source_client, *(attributes.get("sources") or []), source_client]:
            if src and src not in sources:
                sources.append(src)
        attrs["sources"] = sources
        if attributes.get("episode_id") is not None:
            ep_ids = list(attrs.get("episode_ids") or [])
            if attributes["episode_id"] not in ep_ids:
                ep_ids.append(attributes["episode_id"])
            attrs["episode_ids"] = ep_ids
        existing.attributes_json = json.dumps(attrs, default=str)

        # Merge non-duplicate summary detail if incoming adds information
        old_sum = (existing.summary or "").strip()
        new_sum = (summary or "").strip()
        if new_sum and new_sum.lower() not in old_sum.lower() and old_sum.lower() not in new_sum.lower():
            existing.summary = f"{old_sum} {new_sum}".strip()
        elif len(new_sum) > len(old_sum) and old_sum.lower() in new_sum.lower():
            existing.summary = new_sum

        try:
            aliases = json.loads(existing.aliases_json or "[]")
        except Exception:
            aliases = []
        if title and title != existing.title and title not in aliases:
            aliases.append(title)
            existing.aliases_json = json.dumps(aliases)

        existing.updated_at = timestamp
        existing.last_accessed_at = timestamp
        embed_input = f"{existing.node_type} {existing.title} {existing.summary}"
        existing.embedding_blob = self.organizer.embeddings.embed_text(embed_input)
        existing.embedding_dim = self.organizer.embeddings.dim
        db.flush()
        _sync_node_fts(db, existing)
        return existing

    def _apply_bitemporal_supersede(
        self,
        db: Session,
        *,
        old_node: KBNode,
        new_node: KBNode,
        timestamp: datetime,
        reason: str | None = None,
    ) -> KBEdge:
        """Bi-temporally supersede ``old_node`` with ``new_node`` without deleting any edges."""
        try:
            old_attrs = json.loads(old_node.attributes_json or "{}")
        except Exception:
            old_attrs = {}
        old_attrs["superseded_at"] = timestamp.isoformat()
        old_attrs["superseded_by"] = new_node.canonical_key
        if reason:
            old_attrs["superseded_reason"] = reason
        old_node.attributes_json = json.dumps(old_attrs, default=str)
        old_node.status = "superseded"
        old_node.importance = min(float(old_node.importance), 0.15)
        old_node.updated_at = timestamp

        _expire_node_active_edges(db, old_node.id, now=timestamp)

        edge = self.organizer.link_nodes(
            db,
            new_node.id,
            old_node.id,
            "SUPERSEDES",
            weight=1.0,
            metadata={"superseded_at": timestamp.isoformat(), "reason": reason or ""},
        )
        db.flush()
        _sync_node_fts(db, old_node)
        _sync_node_fts(db, new_node)
        return edge

    @staticmethod
    def _has_active_hub_anchor(db: Session, node_id: str) -> bool:
        """Return True if ``node_id`` has an active edge to a project, domain, or self hub."""
        edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                KBEdge.relation_type != "SUPERSEDES",
                or_(KBEdge.source_node_id == node_id, KBEdge.target_node_id == node_id),
            )
            .all()
        )
        nbr_ids = {
            (e.target_node_id if e.source_node_id == node_id else e.source_node_id)
            for e in edges
        }
        if not nbr_ids:
            return False
        hub = (
            db.query(KBNode.id)
            .filter(
                KBNode.id.in_(nbr_ids),
                KBNode.node_type.in_(_ANCHOR_HUB_TYPES),
                KBNode.status.notin_(("archived", "superseded")),
            )
            .first()
        )
        return hub is not None

    @staticmethod
    def _resolve_goal_anchor_hub(
        db: Session,
        *,
        goal_node: KBNode,
        project_nodes_in_turn: list[KBNode],
        matched_hubs: dict[str, KBNode],
        self_node: KBNode,
    ) -> KBNode:
        """Resolve owning project/domain hub for a goal node, falling back to self:kirtan."""
        if project_nodes_in_turn:
            return project_nodes_in_turn[0]
        for h in matched_hubs.values():
            if h.node_type in ("project", "domain") and h.status not in ("archived", "superseded"):
                return h

        try:
            attrs = json.loads(goal_node.attributes_json or "{}")
        except Exception:
            attrs = {}

        # Match explicit area / project_key / domain_key or goal title against active hubs
        hints = [
            str(attrs.get("project_key") or "").strip().lower(),
            str(attrs.get("domain_key") or "").strip().lower(),
            str(attrs.get("area") or "").strip().lower(),
        ]
        hay = f"{goal_node.title} {goal_node.summary or ''}".lower()
        hubs = (
            db.query(KBNode)
            .filter(
                KBNode.node_type.in_(("project", "domain")),
                KBNode.status.notin_(("archived", "superseded")),
            )
            .all()
        )
        for hint in hints:
            if not hint:
                continue
            for h in hubs:
                if h.canonical_key.lower() == hint or h.canonical_key.lower().endswith(f":{hint}") or h.title.lower() == hint:
                    return h

        for h in hubs:
            h_title = (h.title or "").strip().lower()
            if len(h_title) >= 4 and re.search(rf"\b{re.escape(h_title)}\b", hay):
                return h

        return self_node

    def _find_functional_sibling(
        self,
        db: Session,
        *,
        parent_node_id: str,
        node_type: str,
        title: str,
        summary: str,
        topic_key: str,
        supersedes_topic_key: str | None = None,
    ) -> KBNode | None:
        """Locate an existing active sibling node of the same functional class & topic under parent."""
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
        if not sibling_ids:
            return None

        siblings = (
            db.query(KBNode)
            .filter(
                KBNode.id.in_(sibling_ids),
                KBNode.node_type == node_type,
                KBNode.status == "active",
            )
            .all()
        )
        new_tokens = _subject_tokens(f"{title} {summary}")
        for old in siblings:
            try:
                old_attrs = json.loads(old.attributes_json or "{}")
            except Exception:
                old_attrs = {}
            old_topic = str(old_attrs.get("topic_key") or "").strip().lower()
            if supersedes_topic_key and old_topic and supersedes_topic_key.strip().lower() == old_topic:
                return old
            if topic_key and old_topic and topic_key == old_topic:
                return old
            old_tokens = _subject_tokens(f"{old.title} {old.summary}")
            if new_tokens and old_tokens:
                overlap = len(new_tokens & old_tokens) / max(1, min(len(new_tokens), len(old_tokens)))
                if overlap >= 0.5 and len(new_tokens & old_tokens) >= 2:
                    return old
        return None

    def _resolve_functional_supersedes(
        self,
        db: Session,
        *,
        child_node: KBNode,
        parent_node: KBNode,
        supersedes_topic_key: str | None,
        result: IngestResult,
    ) -> None:
        """Enforce single active node per (parent, functional_class, topic_key) via SUPERSEDES."""
        try:
            child_attrs = json.loads(child_node.attributes_json or "{}")
        except Exception:
            child_attrs = {}
        topic_key = str(child_attrs.get("topic_key") or "").strip().lower()
        new_sum = (child_node.summary or "").strip().lower()
        new_tokens = _subject_tokens(f"{child_node.title} {child_node.summary}")

        edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(
                    KBEdge.target_node_id == parent_node.id,
                    KBEdge.source_node_id == parent_node.id,
                ),
            )
            .all()
        )
        sibling_ids = {
            (e.source_node_id if e.target_node_id == parent_node.id else e.source_node_id)
            for e in edges
        } - {child_node.id}
        if not sibling_ids:
            return

        siblings = (
            db.query(KBNode)
            .filter(
                KBNode.id.in_(sibling_ids),
                KBNode.node_type == child_node.node_type,
                KBNode.status != "superseded",
            )
            .all()
        )
        for old in siblings:
            if old.id in result.superseded_node_ids:
                continue
            if (old.summary or "").strip().lower() == new_sum:
                continue
            try:
                old_attrs = json.loads(old.attributes_json or "{}")
            except Exception:
                old_attrs = {}
            old_topic = str(old_attrs.get("topic_key") or "").strip().lower()

            matched = False
            if supersedes_topic_key and old_topic and supersedes_topic_key.strip().lower() == old_topic:
                matched = True
            elif topic_key and old_topic and topic_key == old_topic:
                matched = True
            else:
                old_tokens = _subject_tokens(f"{old.title} {old.summary}")
                if new_tokens and old_tokens:
                    overlap = len(new_tokens & old_tokens) / max(1, min(len(new_tokens), len(old_tokens)))
                    if overlap >= 0.5 and len(new_tokens & old_tokens) >= 2:
                        matched = True

            if matched and self.validator.check_supersedes_acyclic(db, child_node.id, old.id):
                self.organizer.supersede_node(db, old.id, child_node.id)
                result.superseded_node_ids.append(old.id)

    def _run_llm_extractor(
        self,
        raw_content: str,
        skeleton: list[dict[str, Any]],
        custom_fn: Callable[..., Any] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Run optional LLM extraction on a transiently scrubbed prompt copy ONLY."""
        scrubbed_copy, _ = self.policy.scrub_outbound_payload(raw_content)
        schema_summary = self.ontology.get_prompt_schema_summary()

        if custom_fn is not None:
            try:
                sig = inspect.signature(custom_fn)
                n_params = len(sig.parameters)
            except Exception:
                n_params = 2
            if n_params >= 3:
                out = custom_fn(scrubbed_copy, skeleton, schema_summary)
            elif n_params == 2:
                out = custom_fn(scrubbed_copy, skeleton)
            else:
                out = custom_fn(scrubbed_copy)
            if isinstance(out, dict):
                return list(out.get("nodes") or []), list(out.get("edges") or [])
            if isinstance(out, list):
                return out, []
            return [], []

        api_key = (getattr(settings, "gemini_api_key", "") or "").strip()
        if not api_key:
            return self.organizer._heuristic_extract(raw_content), []
        try:
            from google import genai

            compact_skel = [
                {"canonical_key": h["canonical_key"], "node_type": h["node_type"], "title": h["title"]}
                for h in skeleton[:30]
            ]
            client = genai.Client(api_key=api_key)
            prompt = (
                f"{schema_summary}\n"
                f"EXISTING_SKELETON: {json.dumps(compact_skel)}\n"
                "Extract JSON: {\"nodes\": [{\"node_type\": ..., \"topic_key\": ..., \"title\": ..., "
                "\"summary\": ..., \"parent_key\": ..., \"relation\": ...}]}\n\n"
                f"TEXT:\n{scrubbed_copy[:8000]}"
            )
            resp = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
            raw = (getattr(resp, "text", "") or "").strip()
            s, e = raw.find("{"), raw.rfind("}")
            if s >= 0 and e > s:
                parsed = json.loads(raw[s : e + 1])
                if isinstance(parsed, dict):
                    return list(parsed.get("nodes") or []), list(parsed.get("edges") or [])
        except Exception:
            pass
        return self.organizer._heuristic_extract(raw_content), []
