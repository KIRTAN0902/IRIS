"""Emergent-Depth Knowledge Graph & Librarian Memory Orchestrator for IRIS Brain.

Replaces rigid flat starbursts with an emergent-depth, librarian-managed knowledge
hierarchy with ZERO hardcoded max-tier limits:
- Separates structural Shelves (Containment Tree/DAG) from Cross-Links (Associative Web).
- Computes per-node `depth` and `shelf_path` dynamically via BFS from `self:kirtan` (depth 0).
- Provides 4 Librarian shelving moves: ATTACH, CREATE_SHELF, CROSS_LINK, SPLIT_SHELF.
- Enforces containment acyclicity, parent-scoped shelf deduplication, sleeping/archived
  status preservation, and reversible Undo snapshots in `kb_memory_plans`.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict, deque
from typing import Any, Callable, Literal
from uuid import uuid4

import numpy as np
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.mcp.bridges import ensure_self_anchor
from app.mcp.organizer import (
    EmbeddingService,
    KnowledgeOrganizer,
    _json_loads_safe,
    _slugify,
    _sync_node_fts,
    normalize_canonical_key,
)
from app.models.knowledge_brain import KBEdge, KBNode
from app.utils.datetime import utcnow

# ---------------------------------------------------------------------------
# Edge Taxonomy & Structural Shelf Types
# ---------------------------------------------------------------------------

SHELF_TYPES: frozenset[str] = frozenset({"self", "project", "domain", "feature", "pillar", "topic"})
ASSOCIATIVE_NODE_TYPES: frozenset[str] = frozenset({"tech", "concept"})

# Forward containment edges: source = parent, target = child
FORWARD_CONTAINMENT_RELATIONS: frozenset[str] = frozenset(
    {
        "OWNS_PROJECT",
        "HAS_PROJECT",
        "WORKS_ON",
        "HAS_DOMAIN",
        "CONTAINS",
        "HAS_FEATURE",
        "HAS_PILLAR",
        "HAS_SUBTOPIC",
        "HAS_DETAIL",
        "HAS_DECISION",
        "HAS_PREFERENCE",
        "HAS_HABIT",
        "HAS_FACT",
        "HAS_KNOWLEDGE",
        "KNOWS_ABOUT",
    }
)

# Legacy reverse containment edges: source = child, target = parent
REVERSE_CONTAINMENT_RELATIONS: frozenset[str] = frozenset(
    {
        "BELONGS_TO",
        "PART_OF",
        "DECIDED_FOR",
        "DEFINES",
        "OBSERVED_IN",
        "HAS_CHECKPOINT",
        "HAS_HANDOFF",
        "TARGETS",
        "ADVANCES",
    }
)

CONTAINMENT_RELATIONS: frozenset[str] = FORWARD_CONTAINMENT_RELATIONS | REVERSE_CONTAINMENT_RELATIONS

ASSOCIATIVE_RELATIONS: frozenset[str] = frozenset(
    {
        "USES_TECH",
        "APPLIES_CONCEPT",
        "RELATES_TO",
        "DEPENDS_ON",
        "SHARED_WITH",
        "ASSOCIATED_WITH",
        "BLOCKS",
        "DERIVED_FROM",
        "SUPERSEDES",
    }
)

_GENERIC_SHELF_NOUNS: frozenset[str] = frozenset(
    {
        "pipeline",
        "module",
        "modules",
        "system",
        "service",
        "services",
        "engine",
        "layer",
        "wing",
        "hub",
        "workouts",
        "workout",
        "training",
        "stack",
        "core",
        "api",
        "ui",
        "feature",
        "pillar",
        "topic",
        "domain",
        "area",
        "subsystem",
        "component",
        "components",
        "architecture",
        "workflow",
    }
)

_CLUSTER_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "using", "used",
        "use", "will", "should", "must", "have", "has", "are", "was", "were", "been",
        "about", "over", "under", "via", "when", "where", "which", "only", "also",
        "note", "fact", "decision", "knowledge", "project", "iris", "kirtan", "system",
        "based", "local", "default", "current", "active", "mode", "data", "all",
    }
)

# Deterministic life-domain signatures for hot-path domain minting
_LIFE_DOMAIN_SIGNATURES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "health-fitness",
        "Health & Fitness",
        (
            "gym", "workout", "workouts", "forearm", "forearms", "wrist roller",
            "yoga", "cardio", "bench press", "deadlift", "squat", "bicep", "tricep",
            "protein", "creatine", "stretching", "calisthenics", "running", "fitness",
            "nutrition", "sleep schedule", "hypertrophy", "mobility",
        ),
    ),
    (
        "academics",
        "Academics & Study",
        (
            "exam", "semester", "coursework", "lecture", "assignment", "professor",
            "university", "college", "syllabus", "midterm", "thesis", "gpa", "study plan",
        ),
    ),
    (
        "music",
        "Music & Audio",
        (
            "guitar", "piano", "chord", "chords", "melody", "tempo", "playlist",
            "songwriting", "scales", "metronome", "ukulele", "drums",
        ),
    ),
    (
        "finance",
        "Personal Finance",
        (
            "budget", "savings", "investment", "portfolio", "mutual fund", "stocks",
            "expenses", "tax", "sip", "emergency fund",
        ),
    ),
    (
        "reading-learning",
        "Reading & Learning",
        (
            "book", "books", "reading list", "chapter", "podcast", "newsletter",
            "philosophy", "biography", "essay",
        ),
    ),
)

# Deterministic topic buckets for SPLIT_SHELF offline clustering
_SPLIT_BUCKETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Voice & Audio",
        (
            "voice", "audio", "audioworklet", "tts", "stt", "kokoro", "whisper",
            "microphone", "mic", "ring-buffer", "ring buffer", "pcm", "speech",
            "gemini live", "barge-in", "vad", "wake word", "playback",
        ),
    ),
    (
        "Brain & Memory",
        (
            "brain", "memory", "graph", "ontology", "fts5", "embedding", "vector",
            "sqlite-vec", "mcp", "handoff", "checkpoint", "consolidat", "librarian",
            "reconcil", "knowledge", "ingestion", "gateway", "policy", "egress",
        ),
    ),
    (
        "Backend API & Data",
        (
            "fastapi", "endpoint", "route", "router", "database", "sqlite", "postgres",
            "sqlalchemy", "schema", "migration", "backup", "wal", "webhook", "auth",
            "jwt", "session", "middleware", "server", "uvicorn", "rest", "graphql",
        ),
    ),
    (
        "Frontend & UI",
        (
            "react", "vite", "tailwind", "three.js", "threejs", "canvas", "webgl",
            "component", "ui", "frontend", "css", "layout", "inspector", "electron",
            "desktop", "extension", "browser", "theme", "dark mode", "observatory",
        ),
    ),
    (
        "Agent & Tools",
        (
            "agent", "tool", "tools", "planner", "orchestrat", "skill", "prompt",
            "llm", "gemini", "model", "router", "intent", "subagent", "workflow",
            "autonomy", "daemon", "reminder", "nudge", "briefing",
        ),
    ),
    (
        "Testing & DevOps",
        (
            "pytest", "test", "tests", "ci", "cd", "docker", "deploy", "build",
            "lint", "audit", "benchmark", "latency", "telemetry", "monitor", "script",
        ),
    ),
    (
        "Gym & Training",
        (
            "gym", "workout", "forearm", "wrist", "bench", "squat", "deadlift",
            "hypertrophy", "reps", "sets", "pullup", "pushup", "strength", "lift",
        ),
    ),
    (
        "Yoga & Mobility",
        (
            "yoga", "stretch", "mobility", "flexibility", "breathwork", "meditation",
            "posture", "recovery", "foam roll",
        ),
    ),
    (
        "Nutrition & Recovery",
        (
            "protein", "calorie", "diet", "meal", "creatine", "hydration", "sleep",
            "macros", "supplement", "water",
        ),
    ),
)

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


# ---------------------------------------------------------------------------
# Edge Role & Direction Helpers
# ---------------------------------------------------------------------------


def classify_edge_role(relation_type: str) -> Literal["containment", "associative"]:
    """Classify an edge relation as structural containment vs. associative cross-link."""
    rel = (relation_type or "").strip().upper()
    if rel in CONTAINMENT_RELATIONS:
        return "containment"
    return "associative"


def resolve_containment_direction(
    edge: KBEdge,
    nodes_by_id: dict[str, KBNode],
) -> tuple[str, str] | None:
    """Return ``(parent_id, child_id)`` for a containment edge, or ``None`` for associative edges."""
    rel = (edge.relation_type or "").strip().upper()
    if rel not in CONTAINMENT_RELATIONS:
        return None

    src = nodes_by_id.get(edge.source_node_id)
    tgt = nodes_by_id.get(edge.target_node_id)
    if src is None or tgt is None or src.id == tgt.id:
        return None

    if rel in FORWARD_CONTAINMENT_RELATIONS:
        parent_id, child_id = src.id, tgt.id
    else:
        # Legacy reverse relations: e.g. decision --DECIDED_FOR--> project
        parent_id, child_id = tgt.id, src.id
        # Handle occasional forward usage where source is a structural shelf and target is a leaf
        if src.node_type in SHELF_TYPES and tgt.node_type not in SHELF_TYPES:
            parent_id, child_id = src.id, tgt.id

    # Root self anchor is never a child of another node
    if nodes_by_id[child_id].node_type == "self":
        if nodes_by_id[parent_id].node_type != "self":
            parent_id, child_id = child_id, parent_id
        else:
            return None

    return parent_id, child_id


def containment_relation_for(parent_type: str, child_type: str) -> str:
    """Pick the cleanest forward containment relation for ``parent -> child``."""
    ct = (child_type or "").strip().lower()
    pt = (parent_type or "").strip().lower()
    if ct == "project":
        return "WORKS_ON" if pt == "self" else "HAS_PROJECT"
    if ct == "domain":
        return "HAS_DOMAIN"
    if ct == "feature":
        return "HAS_FEATURE"
    if ct == "pillar":
        return "HAS_PILLAR"
    if ct == "topic":
        return "HAS_SUBTOPIC"
    if ct == "decision":
        return "HAS_DECISION"
    if ct == "preference":
        return "HAS_PREFERENCE"
    if ct == "habit_pattern":
        return "HAS_HABIT"
    if ct == "fact":
        return "HAS_FACT"
    if ct == "knowledge":
        return "HAS_KNOWLEDGE"
    return "CONTAINS"


# ---------------------------------------------------------------------------
# Dynamic Depth Engine & Cycle Guard
# ---------------------------------------------------------------------------


def compute_graph_depths(
    db: Session,
    *,
    include_archived: bool = False,
    include_superseded: bool = False,
) -> dict[str, dict[str, Any]]:
    """Compute emergent depth & shelf_path dynamically via BFS from ``self:kirtan`` (depth=0).

    - Zero hardcoded max-tier limit: depths grow organically (0, 1, 2, 3, 4, 5, ...).
    - Containment edges drive the primary BFS tree so associative cross-links
      (``USES_TECH``, ``APPLIES_CONCEPT``, etc.) never short-circuit containment paths.
    - Associative bridge nodes (``tech``, ``concept``) receive display depth
      ``min(owning_shelf_depth) + 1`` so they orbit their shallowest owning shelf cleanly.
    """
    q = db.query(KBNode)
    if not include_archived:
        q = q.filter(KBNode.status != "archived")
    if not include_superseded:
        q = q.filter(KBNode.status != "superseded")
    nodes = q.all()
    if not nodes:
        return {}

    nodes_by_id: dict[str, KBNode] = {n.id: n for n in nodes}
    node_ids = set(nodes_by_id.keys())

    edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.valid_to.is_(None),
            KBEdge.source_node_id.in_(node_ids),
            KBEdge.target_node_id.in_(node_ids),
        )
        .all()
    )

    children_of: dict[str, list[str]] = defaultdict(list)
    parents_of: dict[str, list[str]] = defaultdict(list)
    assoc_neighbors: dict[str, list[str]] = defaultdict(list)

    for e in edges:
        pair = resolve_containment_direction(e, nodes_by_id)
        if pair is not None:
            pid, cid = pair
            if cid not in children_of[pid]:
                children_of[pid].append(cid)
            if pid not in parents_of[cid]:
                parents_of[cid].append(pid)
        else:
            assoc_neighbors[e.source_node_id].append(e.target_node_id)
            assoc_neighbors[e.target_node_id].append(e.source_node_id)

    # Sort children deterministically by canonical_key for stable BFS paths
    for pid in children_of:
        children_of[pid].sort(key=lambda cid: nodes_by_id[cid].canonical_key)

    depths: dict[str, int] = {}
    paths: dict[str, list[str]] = {}
    parent_map: dict[str, str | None] = {}
    primary_hub: dict[str, str | None] = {}

    roots = [n for n in nodes if n.canonical_key == "self:kirtan" or n.node_type == "self"]
    roots.sort(key=lambda n: (0 if n.canonical_key == "self:kirtan" else 1, n.canonical_key))

    queue: deque[str] = deque()
    for r in roots:
        depths[r.id] = 0
        paths[r.id] = [r.title]
        parent_map[r.id] = None
        primary_hub[r.id] = None
        queue.append(r.id)

    # Primary BFS strictly over containment edges
    while queue:
        curr_id = queue.popleft()
        curr_depth = depths[curr_id]
        curr_path = paths[curr_id]
        curr_node = nodes_by_id[curr_id]
        inherited_hub = (
            curr_node.canonical_key
            if curr_node.node_type in ("project", "domain")
            else primary_hub.get(curr_id)
        )
        for cid in children_of.get(curr_id, ()):
            if cid in depths:
                continue
            child_node = nodes_by_id[cid]
            depths[cid] = curr_depth + 1
            paths[cid] = [*curr_path, child_node.title]
            parent_map[cid] = curr_id
            primary_hub[cid] = (
                child_node.canonical_key
                if child_node.node_type in ("project", "domain")
                else inherited_hub
            )
            queue.append(cid)

    # Fallback BFS for unanchored top-level hubs (e.g. minimal DBs without self:kirtan)
    unvisited_hubs = [
        n
        for n in nodes
        if n.id not in depths
        and n.node_type in ("project", "domain", "feature", "pillar", "topic")
        and not any(pid in nodes_by_id for pid in parents_of.get(n.id, ()))
    ]
    unvisited_hubs.sort(key=lambda n: n.canonical_key)
    for hub in unvisited_hubs:
        depths[hub.id] = 1
        paths[hub.id] = [hub.title]
        parent_map[hub.id] = None
        primary_hub[hub.id] = hub.canonical_key if hub.node_type in ("project", "domain") else None
        queue.append(hub.id)
        while queue:
            curr_id = queue.popleft()
            curr_depth = depths[curr_id]
            curr_path = paths[curr_id]
            curr_node = nodes_by_id[curr_id]
            inherited_hub = (
                curr_node.canonical_key
                if curr_node.node_type in ("project", "domain")
                else primary_hub.get(curr_id)
            )
            for cid in children_of.get(curr_id, ()):
                if cid in depths:
                    continue
                child_node = nodes_by_id[cid]
                depths[cid] = curr_depth + 1
                paths[cid] = [*curr_path, child_node.title]
                parent_map[cid] = curr_id
                primary_hub[cid] = (
                    child_node.canonical_key
                    if child_node.node_type in ("project", "domain")
                    else inherited_hub
                )
                queue.append(cid)

    # Associative bridge nodes (`tech`, `concept`) and other associatively linked nodes:
    # display depth = min(owning_shelf_depth) + 1 without short-circuiting containment paths.
    remaining = [n for n in nodes if n.id not in depths]
    remaining.sort(key=lambda n: n.canonical_key)
    for n in remaining:
        owner_candidates = [
            nb_id
            for nb_id in assoc_neighbors.get(n.id, ())
            if nb_id in depths
        ]
        if owner_candidates:
            owner_candidates.sort(key=lambda oid: (depths[oid], nodes_by_id[oid].canonical_key))
            best_owner = owner_candidates[0]
            depths[n.id] = depths[best_owner] + 1
            paths[n.id] = [*paths[best_owner], n.title]
            parent_map[n.id] = best_owner
            # Shared across multiple distinct top-level hubs -> primary_hub = None (bridge)
            distinct_hubs = {
                primary_hub.get(oid)
                for oid in owner_candidates
                if primary_hub.get(oid) is not None
            }
            primary_hub[n.id] = next(iter(distinct_hubs)) if len(distinct_hubs) == 1 else None
        else:
            depths[n.id] = 1 if n.node_type in SHELF_TYPES else 2
            paths[n.id] = [n.title]
            parent_map[n.id] = None
            primary_hub[n.id] = None

    # Build final result map
    out: dict[str, dict[str, Any]] = {}
    for n in nodes:
        is_shelf = n.node_type in SHELF_TYPES or bool(children_of.get(n.id))
        out[n.id] = {
            "depth": int(depths.get(n.id, 1)),
            "shelf_path": list(paths.get(n.id, [n.title])),
            "parent_id": parent_map.get(n.id),
            "is_shelf": is_shelf,
            "primary_hub_key": primary_hub.get(n.id),
        }
    return out


def would_create_cycle(db: Session, parent_id: str, child_id: str) -> bool:
    """Return True if adding containment edge ``parent_id -> child_id`` would create a cycle."""
    if not parent_id or not child_id:
        return False
    if parent_id == child_id:
        return True

    active_nodes = (
        db.query(KBNode)
        .filter(KBNode.status.notin_(("archived", "superseded")))
        .all()
    )
    nodes_by_id = {n.id: n for n in active_nodes}
    if parent_id not in nodes_by_id or child_id not in nodes_by_id:
        return False

    edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()
    children_of: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        pair = resolve_containment_direction(e, nodes_by_id)
        if pair is not None:
            pid, cid = pair
            children_of[pid].add(cid)

    # Check if parent_id is reachable downstream from child_id
    visited: set[str] = {child_id}
    queue: deque[str] = deque([child_id])
    while queue:
        curr = queue.popleft()
        for nxt in children_of.get(curr, ()):
            if nxt == parent_id:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


# ---------------------------------------------------------------------------
# Compact Library Catalog Builder
# ---------------------------------------------------------------------------


def build_library_catalog(db: Session, *, max_chars: int = 3200) -> str:
    """Build a compact indented tree of active + sleeping structural shelves.

    Strictly omits ``archived``/``superseded`` nodes and leaf clutter, staying
    within ``max_chars`` (~800 tokens by default).
    """
    depth_info = compute_graph_depths(db, include_archived=False, include_superseded=False)
    if not depth_info:
        return "(empty library)"

    nodes = (
        db.query(KBNode)
        .filter(KBNode.status.notin_(("archived", "superseded")))
        .all()
    )
    nodes_by_id = {n.id: n for n in nodes}
    edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()

    shelf_children: dict[str, list[str]] = defaultdict(list)
    direct_leaf_count: dict[str, int] = defaultdict(int)

    for e in edges:
        pair = resolve_containment_direction(e, nodes_by_id)
        if pair is None:
            continue
        pid, cid = pair
        child = nodes_by_id[cid]
        if child.node_type in SHELF_TYPES:
            if cid not in shelf_children[pid]:
                shelf_children[pid].append(cid)
        elif child.node_type not in ASSOCIATIVE_NODE_TYPES:
            direct_leaf_count[pid] += 1

    for pid in shelf_children:
        shelf_children[pid].sort(
            key=lambda cid: (
                0 if nodes_by_id[cid].status != "sleeping" else 1,
                nodes_by_id[cid].canonical_key,
            )
        )

    shelves = [n for n in nodes if n.node_type in SHELF_TYPES]
    if not shelves:
        return "(no shelves)"

    # Find tree roots (depth 0 or shelves whose parent is not a shelf)
    roots = [
        n
        for n in shelves
        if depth_info.get(n.id, {}).get("depth", 1) == 0
        or depth_info.get(n.id, {}).get("parent_id") not in nodes_by_id
    ]
    roots.sort(key=lambda n: (depth_info.get(n.id, {}).get("depth", 1), n.canonical_key))

    lines: list[str] = []
    visited: set[str] = set()

    def _walk(nid: str, indent: int) -> None:
        if nid in visited:
            return
        visited.add(nid)
        n = nodes_by_id[nid]
        d = depth_info.get(nid, {}).get("depth", indent)
        leaves = direct_leaf_count.get(nid, 0)
        pad = "  " * indent
        lines.append(f'{pad}- [d{d}] {n.canonical_key} "{n.title}" ({n.status}, leaves={leaves})')
        for cid in shelf_children.get(nid, ()):
            _walk(cid, indent + 1)

    for r in roots:
        _walk(r.id, 0)

    catalog = "\n".join(lines)
    if len(catalog) > max_chars:
        suffix = "\n... (catalog truncated)"
        catalog = catalog[: max(0, max_chars - len(suffix))].rstrip() + suffix
    return catalog


# ---------------------------------------------------------------------------
# Similarity & Clustering Helpers
# ---------------------------------------------------------------------------


def _cosine_sim(a: bytes | None, b: bytes | None) -> float:
    if not a or not b:
        return 0.0
    va = np.frombuffer(a, dtype=np.float32)
    vb = np.frombuffer(b, dtype=np.float32)
    if va.size == 0 or va.shape != vb.shape:
        return 0.0
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def _norm_tokens(text_val: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{2,}", (text_val or "").lower())}


def _titles_near_duplicate(
    title_a: str,
    title_b: str,
    aliases_b: list[str],
    vec_a: bytes | None,
    vec_b: bytes | None,
    *,
    similarity_threshold: float = 0.80,
) -> bool:
    """Check if two sibling shelf titles are canonical/alias/semantic near-duplicates."""
    slug_a = _slugify(title_a)
    slug_b = _slugify(title_b)
    if slug_a == slug_b:
        return True
    alias_slugs = {_slugify(str(al)) for al in aliases_b if al}
    if slug_a in alias_slugs:
        return True

    # Embedding cosine gate
    if _cosine_sim(vec_a, vec_b) >= similarity_threshold:
        return True

    # Deterministic token-subset / generic-shelf-noun gate (e.g. "Voice" vs "Voice Pipeline")
    toks_a = _norm_tokens(title_a)
    toks_b = _norm_tokens(title_b)
    if toks_a and toks_b:
        smaller, larger = (toks_a, toks_b) if len(toks_a) <= len(toks_b) else (toks_b, toks_a)
        if smaller <= larger:
            extra = larger - smaller
            if not extra or (extra <= _GENERIC_SHELF_NOUNS):
                return True
        # Core-token equality after stripping generic shelf nouns
        core_a = toks_a - _GENERIC_SHELF_NOUNS
        core_b = toks_b - _GENERIC_SHELF_NOUNS
        if core_a and core_b and core_a == core_b:
            return True

    return False


def _detect_life_domain(text_val: str) -> tuple[str, str] | None:
    """Return ``(slug, title)`` if text strongly indicates a personal life domain."""
    low = (text_val or "").lower()
    if not low.strip():
        return None
    best: tuple[int, str, str] | None = None
    for slug, title, keywords in _LIFE_DOMAIN_SIGNATURES:
        hits = sum(
            1
            for kw in keywords
            if re.search(rf"\b{re.escape(kw)}\b", low)
        )
        if hits >= 1 and (best is None or hits > best[0]):
            best = (hits, slug, title)
    if best is None:
        return None
    return best[1], best[2]


# ---------------------------------------------------------------------------
# LibrarianOrchestrator
# ---------------------------------------------------------------------------


class LibrarianOrchestrator:
    """Emergent-depth Librarian managing shelves, cross-links, splits, and recursive retrieval."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        llm_librarian: Callable[..., Any] | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )
        self.llm_librarian = llm_librarian

    # ------------------------------------------------------------------
    # Internal Resolution Helpers
    # ------------------------------------------------------------------

    def _resolve_node_ref(self, db: Session, ref: str | KBNode) -> KBNode | None:
        if isinstance(ref, KBNode):
            return ref
        clean = (ref or "").strip()
        if not clean:
            return None
        node = (
            db.query(KBNode)
            .filter(or_(KBNode.id == clean, KBNode.canonical_key == clean, KBNode.canonical_key == clean.lower()))
            .first()
        )
        if node is not None:
            return node
        # Try shelf types by title / normalized key
        for st in ("project", "domain", "feature", "pillar", "topic", "self"):
            ck = normalize_canonical_key(st, clean)
            hit = (
                db.query(KBNode)
                .filter(KBNode.canonical_key == ck, KBNode.status.notin_(("archived", "superseded")))
                .first()
            )
            if hit is not None:
                return hit
        # Exact case-insensitive title match among shelves
        low = clean.lower()
        shelves = (
            db.query(KBNode)
            .filter(KBNode.node_type.in_(SHELF_TYPES), KBNode.status.notin_(("archived", "superseded")))
            .all()
        )
        for s in shelves:
            if (s.title or "").strip().lower() == low:
                return s
            aliases = _json_loads_safe(s.aliases_json, [])
            if any(str(a).strip().lower() == low for a in aliases):
                return s
        return None

    def _direct_child_shelves(self, db: Session, parent_id: str) -> list[KBNode]:
        active_nodes = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")))
            .all()
        )
        nodes_by_id = {n.id: n for n in active_nodes}
        edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(KBEdge.source_node_id == parent_id, KBEdge.target_node_id == parent_id),
            )
            .all()
        )
        out: list[KBNode] = []
        seen: set[str] = set()
        for e in edges:
            pair = resolve_containment_direction(e, nodes_by_id)
            if pair is None:
                continue
            pid, cid = pair
            if pid == parent_id and cid not in seen:
                child = nodes_by_id[cid]
                if child.node_type in SHELF_TYPES:
                    seen.add(cid)
                    out.append(child)
        return out

    def _descendant_shelves(self, db: Session, root_id: str) -> list[tuple[KBNode, int]]:
        """Return all descendant shelves under ``root_id`` with their relative depth."""
        active_nodes = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")))
            .all()
        )
        nodes_by_id = {n.id: n for n in active_nodes}
        edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()
        children_of: dict[str, list[str]] = defaultdict(list)
        for e in edges:
            pair = resolve_containment_direction(e, nodes_by_id)
            if pair is not None:
                pid, cid = pair
                if nodes_by_id[cid].node_type in SHELF_TYPES:
                    children_of[pid].append(cid)

        result: list[tuple[KBNode, int]] = []
        visited: set[str] = {root_id}
        q: deque[tuple[str, int]] = deque([(root_id, 0)])
        while q:
            curr, rel_d = q.popleft()
            for cid in children_of.get(curr, ()):
                if cid in visited:
                    continue
                visited.add(cid)
                result.append((nodes_by_id[cid], rel_d + 1))
                q.append((cid, rel_d + 1))
        return result

    # ------------------------------------------------------------------
    # Move 2: CREATE_SHELF
    # ------------------------------------------------------------------

    def create_shelf(
        self,
        db: Session,
        parent_key_or_id: str | KBNode | None,
        title: str,
        *,
        shelf_type: str = "topic",
        summary: str = "",
        aliases: list[str] | None = None,
        source_client: str = "librarian",
        similarity_threshold: float = 0.80,
        auto_created: bool = True,
    ) -> KBNode:
        """Create or deduplicate an intermediate structural shelf at any depth.

        - Enforces parent-scoped canonical alias + cosine similarity dedup (>= 0.80).
        - Enforces containment cycle guard via ``would_create_cycle``.
        - Strictly preserves the parent shelf's ``status`` (never wakes sleeping hubs).
        """
        st = (shelf_type or "topic").strip().lower()
        if st not in ("domain", "feature", "pillar", "topic", "project"):
            st = "topic"

        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Shelf title cannot be empty.")

        if parent_key_or_id is None or (
            isinstance(parent_key_or_id, str) and parent_key_or_id.strip().lower() in ("self", "self:kirtan")
        ):
            parent = ensure_self_anchor(db, self.organizer)
        else:
            parent = self._resolve_node_ref(db, parent_key_or_id)
            if parent is None:
                raise ValueError(f"Parent shelf '{parent_key_or_id}' not found.")

        parent_original_status = parent.status

        # Mandatory parent-scoped shelf dedup gate
        cand_vec = self.organizer.embeddings.embed_text(clean_title)
        siblings = self._direct_child_shelves(db, parent.id)
        for sib in siblings:
            sib_aliases = _json_loads_safe(sib.aliases_json, [])
            sib_vec = sib.embedding_blob or self.organizer.embeddings.embed_text(sib.title)
            if _titles_near_duplicate(
                clean_title,
                sib.title,
                sib_aliases,
                cand_vec,
                sib_vec,
                similarity_threshold=similarity_threshold,
            ):
                # Merge incoming title as alias on the existing shelf without waking sleeping parent
                merged_aliases = list(dict.fromkeys([*sib_aliases, clean_title, *(aliases or [])]))
                sib.aliases_json = json.dumps(merged_aliases)
                sib.updated_at = utcnow()
                db.flush()
                _sync_node_fts(db, sib)
                parent.status = parent_original_status
                return sib

        # Build parent-scoped canonical key so e.g. feature:iris-backend-api != feature:netr-backend-api
        title_slug = _slugify(clean_title)
        if st in ("project", "domain") or parent.node_type == "self":
            ckey = f"{st}:{title_slug}"
        else:
            parent_slug = parent.canonical_key.split(":", 1)[-1]
            if title_slug.startswith(f"{parent_slug}-") or title_slug == parent_slug:
                ckey = f"{st}:{title_slug}"
            else:
                ckey = f"{st}:{parent_slug}-{title_slug}"

        # Check if node already exists globally under this exact canonical key
        existing_global = db.query(KBNode).filter(KBNode.canonical_key == ckey).first()
        if existing_global is not None:
            if would_create_cycle(db, parent.id, existing_global.id):
                raise ValueError(
                    f"Containment cycle detected: cannot link '{parent.canonical_key}' -> '{existing_global.canonical_key}'."
                )
            rel = containment_relation_for(parent.node_type, existing_global.node_type)
            self.organizer.link_nodes(db, parent.id, existing_global.id, rel, weight=1.0)
            parent.status = parent_original_status
            return existing_global

        attrs: dict[str, Any] = {"auto_created_shelf": bool(auto_created)}
        shelf = self.organizer.resolve_or_create_node(
            db,
            st,
            clean_title,
            canonical_key=ckey,
            summary=summary or f"{clean_title} ({st} under {parent.title})",
            aliases=list(dict.fromkeys([clean_title, *(aliases or [])])),
            attributes=attrs,
            importance=0.82 if st in ("project", "domain") else 0.72,
            status="active",
            source_client=source_client,
        )

        if would_create_cycle(db, parent.id, shelf.id):
            raise ValueError(
                f"Containment cycle detected: cannot link '{parent.canonical_key}' -> '{shelf.canonical_key}'."
            )

        rel = containment_relation_for(parent.node_type, shelf.node_type)
        self.organizer.link_nodes(db, parent.id, shelf.id, rel, weight=1.0)
        parent.status = parent_original_status
        db.flush()
        return shelf

    # ------------------------------------------------------------------
    # Move 1: ATTACH
    # ------------------------------------------------------------------

    def attach(
        self,
        db: Session,
        parent_key_or_path: str | list[str] | None = None,
        *,
        content: str = "",
        project_hint: str | None = None,
        source_client: str = "librarian",
        allow_create_domain: bool = True,
    ) -> KBNode | None:
        """Resolve the deepest matching shelf in the catalog (or walk/create a shelf_path)."""
        # Case A: Explicit shelf_path list e.g. ["IRIS", "Voice Pipeline", "AudioWorklet"]
        if isinstance(parent_key_or_path, list):
            clean_segments = [str(seg).strip() for seg in parent_key_or_path if str(seg).strip()]
            if not clean_segments:
                return None
            curr: KBNode = ensure_self_anchor(db, self.organizer)
            for idx, seg in enumerate(clean_segments):
                if idx == 0 and seg.lower() in ("kirtan", "self", "self:kirtan"):
                    continue
                # First try matching an existing direct child shelf or global top-level hub
                matched: KBNode | None = None
                if curr.node_type == "self":
                    matched = self._resolve_node_ref(db, seg)
                if matched is None:
                    for sib in self._direct_child_shelves(db, curr.id):
                        sib_aliases = _json_loads_safe(sib.aliases_json, [])
                        if _titles_near_duplicate(
                            seg,
                            sib.title,
                            sib_aliases,
                            self.organizer.embeddings.embed_text(seg),
                            sib.embedding_blob,
                        ):
                            matched = sib
                            break
                if matched is not None:
                    # Ensure containment link exists without creating a cycle
                    if matched.id != curr.id and not would_create_cycle(db, curr.id, matched.id):
                        rel = containment_relation_for(curr.node_type, matched.node_type)
                        self.organizer.link_nodes(db, curr.id, matched.id, rel, weight=1.0)
                    curr = matched
                else:
                    # Infer appropriate shelf type dynamically by parent type
                    if curr.node_type == "self":
                        st = "project" if (project_hint and _slugify(project_hint) == _slugify(seg)) else "domain"
                    elif curr.node_type == "project":
                        st = "feature"
                    elif curr.node_type == "domain":
                        st = "pillar"
                    else:
                        st = "topic"
                    curr = self.create_shelf(
                        db,
                        curr,
                        seg,
                        shelf_type=st,
                        source_client=source_client,
                    )
            return curr

        # Case B: Explicit string key/title -> resolve and descend to deepest matching child shelf
        anchor: KBNode | None = None
        if isinstance(parent_key_or_path, str) and parent_key_or_path.strip():
            anchor = self._resolve_node_ref(db, parent_key_or_path)
        elif project_hint and project_hint.strip():
            anchor = self._resolve_node_ref(db, project_hint)

        content_low = (content or "").lower()
        content_tokens = _norm_tokens(content_low)

        if anchor is not None:
            if not content_low.strip():
                return anchor
            descendants = self._descendant_shelves(db, anchor.id)
            best_shelf = anchor
            best_score = 0.0
            best_rel_depth = 0
            for shelf, rel_d in descendants:
                if shelf.status in ("archived", "superseded"):
                    continue
                score = self._shelf_match_score(shelf, content_low, content_tokens)
                # Prefer deeper shelf on ties or meaningful matches (>= 1.0)
                if score >= 1.0 and (
                    score > best_score + 0.15 or (abs(score - best_score) <= 0.15 and rel_d > best_rel_depth)
                ):
                    best_score = score
                    best_rel_depth = rel_d
                    best_shelf = shelf
            return best_shelf

        # Case C: No explicit parent -> search all active shelves (prefer deepest match)
        if content_low.strip():
            depth_info = compute_graph_depths(db)
            active_shelves = (
                db.query(KBNode)
                .filter(
                    KBNode.node_type.in_(("project", "domain", "feature", "pillar", "topic")),
                    KBNode.status.notin_(("archived", "superseded")),
                )
                .all()
            )
            best_shelf = None
            best_score = 0.0
            best_depth = -1
            for shelf in active_shelves:
                score = self._shelf_match_score(shelf, content_low, content_tokens)
                d = depth_info.get(shelf.id, {}).get("depth", 1)
                if score >= 1.0 and (
                    score > best_score + 0.15 or (abs(score - best_score) <= 0.15 and d > best_depth)
                ):
                    best_score = score
                    best_depth = d
                    best_shelf = shelf
            if best_shelf is not None:
                return best_shelf

            # Auto-mint life domain when clear life-domain intent is detected
            if allow_create_domain:
                dom = _detect_life_domain(content)
                if dom is not None:
                    _slug, dom_title = dom
                    return self.create_shelf(
                        db,
                        "self:kirtan",
                        dom_title,
                        shelf_type="domain",
                        source_client=source_client,
                    )

        return None

    @staticmethod
    def _shelf_match_score(shelf: KBNode, content_low: str, content_tokens: set[str]) -> float:
        """Fast deterministic match score between a shelf and incoming text."""
        aliases = _json_loads_safe(shelf.aliases_json, [])
        terms = [shelf.title, *(str(a) for a in aliases if a)]
        score = 0.0
        for term in terms:
            t_low = (term or "").strip().lower()
            if len(t_low) < 3:
                continue
            if re.search(rf"\b{re.escape(t_low)}\b", content_low):
                # Multi-word exact phrase match gets strong score
                score = max(score, 2.5 if " " in t_low else 1.8)
            else:
                t_toks = _norm_tokens(t_low) - _GENERIC_SHELF_NOUNS
                if t_toks:
                    overlap = t_toks & content_tokens
                    if overlap:
                        ratio = len(overlap) / len(t_toks)
                        if ratio >= 0.5 and len(overlap) >= 1:
                            # Require at least one substantive token >= 4 chars
                            if any(len(tok) >= 4 for tok in overlap):
                                score = max(score, 1.0 + ratio)
        return score

    # ------------------------------------------------------------------
    # Move 3: CROSS_LINK
    # ------------------------------------------------------------------

    def cross_link(
        self,
        db: Session,
        satellite_node: KBNode | str,
        owning_shelf_key_or_id: str | KBNode,
        *,
        relation_type: str = "USES_TECH",
        satellite_type: str = "tech",
        weight: float = 1.0,
        source_client: str = "librarian",
    ) -> tuple[KBNode, KBEdge]:
        """Attach a shared ``tech`` or ``concept`` satellite to a specific shelf via an associative edge."""
        rel = (relation_type or "USES_TECH").strip().upper()
        if rel not in ("USES_TECH", "APPLIES_CONCEPT", "RELATES_TO", "DEPENDS_ON", "SHARED_WITH"):
            rel = "USES_TECH" if satellite_type == "tech" else "APPLIES_CONCEPT"

        shelf = self._resolve_node_ref(db, owning_shelf_key_or_id)
        if shelf is None:
            raise ValueError(f"Owning shelf '{owning_shelf_key_or_id}' not found.")
        shelf_original_status = shelf.status

        if isinstance(satellite_node, KBNode):
            sat = satellite_node
        else:
            sat_str = str(satellite_node).strip()
            sat_type = satellite_type
            if ":" in sat_str and sat_str.split(":", 1)[0].lower() in ("tech", "concept"):
                sat_type = sat_str.split(":", 1)[0].lower()
                sat_title = sat_str.split(":", 1)[1].replace("-", " ").strip()
                sat_key = normalize_canonical_key(sat_type, sat_str)
            else:
                sat_title = sat_str
                sat_key = normalize_canonical_key(sat_type, sat_str)

            sat = (
                db.query(KBNode)
                .filter(KBNode.canonical_key == sat_key, KBNode.status.notin_(("archived", "superseded")))
                .first()
            )
            if sat is None:
                sat = self.organizer.resolve_or_create_node(
                    db,
                    sat_type,
                    sat_title,
                    canonical_key=sat_key,
                    summary=f"{sat_title} ({sat_type})",
                    importance=0.65,
                    source_client=source_client,
                )

        edge = self.organizer.link_nodes(db, shelf.id, sat.id, rel, weight=weight)
        shelf.status = shelf_original_status
        db.flush()
        return sat, edge

    # ------------------------------------------------------------------
    # Move 4: SPLIT_SHELF + Mandatory Undo Snapshot
    # ------------------------------------------------------------------

    def split_shelf(
        self,
        db: Session,
        crowded_hub_key: str | KBNode,
        *,
        max_direct_leaves: int = 8,
        dry_run: bool = True,
        llm_namer: Callable[[str, list[str]], str] | None = None,
        source_client: str = "librarian",
    ) -> dict[str, Any]:
        """Split an overcrowded hub (> max_direct_leaves) into 2-5 coherent child shelves.

        - Preserves ``sleeping`` and ``archived`` hubs strictly (never wakes or mutates them).
        - In ``dry_run=True``: returns exact proposed plan with ZERO DB mutations.
        - In ``dry_run=False``: persists a full Undo snapshot in ``kb_memory_plans``
          (``kind="undo"``) before mutating any nodes/edges, and returns ``undo_token``.
        """
        hub = self._resolve_node_ref(db, crowded_hub_key)
        if hub is None:
            return {"ok": False, "error": f"Hub '{crowded_hub_key}' not found."}

        if hub.status in ("sleeping", "archived", "superseded"):
            return {
                "ok": True,
                "hub_key": hub.canonical_key,
                "skipped": True,
                "reason": f"hub_status_{hub.status}",
                "needs_split": False,
                "dry_run": dry_run,
            }

        active_nodes = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")))
            .all()
        )
        nodes_by_id = {n.id: n for n in active_nodes}

        hub_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(KBEdge.source_node_id == hub.id, KBEdge.target_node_id == hub.id),
            )
            .all()
        )

        direct_leaves: list[tuple[KBNode, KBEdge]] = []
        direct_satellites: list[tuple[KBNode, KBEdge]] = []
        seen_leaves: set[str] = set()
        seen_sats: set[str] = set()

        for e in hub_edges:
            pair = resolve_containment_direction(e, nodes_by_id)
            if pair is not None:
                pid, cid = pair
                if pid == hub.id and cid not in seen_leaves:
                    child = nodes_by_id[cid]
                    if child.node_type not in SHELF_TYPES and child.node_type not in ASSOCIATIVE_NODE_TYPES:
                        seen_leaves.add(cid)
                        direct_leaves.append((child, e))
            else:
                other_id = e.target_node_id if e.source_node_id == hub.id else e.source_node_id
                other = nodes_by_id.get(other_id)
                if (
                    other is not None
                    and other.node_type in ASSOCIATIVE_NODE_TYPES
                    and e.relation_type in ("USES_TECH", "APPLIES_CONCEPT")
                    and other_id not in seen_sats
                ):
                    seen_sats.add(other_id)
                    direct_satellites.append((other, e))

        if len(direct_leaves) <= max_direct_leaves:
            return {
                "ok": True,
                "hub_key": hub.canonical_key,
                "hub_title": hub.title,
                "needs_split": False,
                "direct_leaf_count": len(direct_leaves),
                "max_direct_leaves": max_direct_leaves,
                "dry_run": dry_run,
                "proposed_shelves": [],
            }

        # Cluster direct leaves into 2-5 coherent groups
        clusters = self._cluster_leaves(hub.title, [n for n, _ in direct_leaves], llm_namer=llm_namer)
        leaf_edge_by_id = {n.id: e for n, e in direct_leaves}

        child_shelf_type = (
            "feature"
            if hub.node_type == "project"
            else ("pillar" if hub.node_type == "domain" else "topic")
        )

        # Match direct tech/concept satellites to the best cluster(s)
        sat_assignments: dict[str, list[tuple[KBNode, KBEdge]]] = defaultdict(list)
        for sat, sat_edge in direct_satellites:
            sat_toks = _norm_tokens(f"{sat.title} {sat.canonical_key.split(':', 1)[-1]}")
            best_cluster_name: str | None = None
            best_hits = 0
            for cname, members in clusters:
                member_text = " ".join(f"{m.title} {m.summary or ''}" for m in members).lower()
                member_toks = _norm_tokens(member_text)
                hits = len(sat_toks & member_toks)
                if sat.title.lower() in member_text:
                    hits += 3
                if hits > best_hits:
                    best_hits = hits
                    best_cluster_name = cname
            if best_cluster_name is not None and best_hits > 0:
                sat_assignments[best_cluster_name].append((sat, sat_edge))

        proposed_shelves: list[dict[str, Any]] = []
        for cname, members in clusters:
            proposed_shelves.append(
                {
                    "title": cname,
                    "shelf_type": child_shelf_type,
                    "leaf_ids": [m.id for m in members],
                    "leaf_titles": [m.title for m in members],
                    "cross_links": [
                        {"node_id": s.id, "canonical_key": s.canonical_key, "relation_type": se.relation_type}
                        for s, se in sat_assignments.get(cname, [])
                    ],
                }
            )

        if dry_run:
            return {
                "ok": True,
                "hub_key": hub.canonical_key,
                "hub_title": hub.title,
                "needs_split": True,
                "direct_leaf_count": len(direct_leaves),
                "max_direct_leaves": max_direct_leaves,
                "dry_run": True,
                "proposed_shelves": proposed_shelves,
            }

        # Apply mode: capture full rollback snapshot BEFORE mutating any rows
        undo_token = f"libundo-{uuid4().hex[:12]}"
        removed_edges_snapshot: list[dict[str, Any]] = []
        created_shelf_ids: list[str] = []
        created_edge_ids: list[str] = []
        leaves_moved = 0
        cross_links_moved = 0

        existing_shelf_ids_before = {s.id for s in self._direct_child_shelves(db, hub.id)}

        for cname, members in clusters:
            shelf = self.create_shelf(
                db,
                hub,
                cname,
                shelf_type=child_shelf_type,
                source_client=source_client,
                auto_created=True,
            )
            if shelf.id not in existing_shelf_ids_before and shelf.id not in created_shelf_ids:
                created_shelf_ids.append(shelf.id)
                # Record parent->shelf edge for undo cleanup
                p_edge = (
                    db.query(KBEdge)
                    .filter(
                        KBEdge.source_node_id == hub.id,
                        KBEdge.target_node_id == shelf.id,
                        KBEdge.valid_to.is_(None),
                    )
                    .first()
                )
                if p_edge is not None:
                    created_edge_ids.append(p_edge.id)

            for m in members:
                old_edge = leaf_edge_by_id.get(m.id)
                if old_edge is not None:
                    removed_edges_snapshot.append(self._serialize_edge_for_undo(old_edge))
                    db.delete(old_edge)
                    db.flush()
                new_rel = containment_relation_for(shelf.node_type, m.node_type)
                new_edge = self.organizer.link_nodes(db, shelf.id, m.id, new_rel, weight=1.0)
                created_edge_ids.append(new_edge.id)
                leaves_moved += 1

            for sat, old_sat_edge in sat_assignments.get(cname, []):
                removed_edges_snapshot.append(self._serialize_edge_for_undo(old_sat_edge))
                db.delete(old_sat_edge)
                db.flush()
                _s, new_sat_edge = self.cross_link(
                    db,
                    sat,
                    shelf,
                    relation_type=old_sat_edge.relation_type,
                    source_client=source_client,
                )
                created_edge_ids.append(new_sat_edge.id)
                cross_links_moved += 1

        # Persist Undo snapshot into kb_memory_plans (kind="undo")
        undo_payload = {
            "type": "librarian_split_shelf",
            "hub_id": hub.id,
            "hub_key": hub.canonical_key,
            "created_shelf_ids": created_shelf_ids,
            "created_edge_ids": created_edge_ids,
            "removed_edges": removed_edges_snapshot,
        }
        self._save_undo_snapshot(db, undo_token, undo_payload)

        return {
            "ok": True,
            "hub_key": hub.canonical_key,
            "hub_title": hub.title,
            "needs_split": True,
            "dry_run": False,
            "applied": True,
            "undo_token": undo_token,
            "shelves_created": created_shelf_ids,
            "leaves_moved": leaves_moved,
            "cross_links_moved": cross_links_moved,
            "proposed_shelves": proposed_shelves,
        }

    def _cluster_leaves(
        self,
        hub_title: str,
        leaves: list[KBNode],
        *,
        llm_namer: Callable[[str, list[str]], str] | None = None,
    ) -> list[tuple[str, list[KBNode]]]:
        """Deterministically group leaves into 2-5 coherent shelves."""
        bucketed: dict[str, list[KBNode]] = defaultdict(list)
        unassigned: list[KBNode] = []

        for leaf in leaves:
            hay = f"{leaf.title} {leaf.summary or ''}".lower()
            best_bucket: str | None = None
            best_hits = 0
            for bname, keywords in _SPLIT_BUCKETS:
                hits = sum(1 for kw in keywords if kw in hay)
                if hits > best_hits:
                    best_hits = hits
                    best_bucket = bname
            if best_bucket is not None and best_hits > 0:
                bucketed[best_bucket].append(leaf)
            else:
                unassigned.append(leaf)

        # Cluster unassigned leaves via greedy cosine similarity
        if unassigned:
            embed_clusters: list[list[KBNode]] = []
            for leaf in unassigned:
                lvec = leaf.embedding_blob or self.organizer.embeddings.embed_text(
                    f"{leaf.title} {leaf.summary or ''}"
                )
                placed = False
                best_idx = -1
                best_sim = 0.0
                for idx, grp in enumerate(embed_clusters):
                    rep = grp[0]
                    rvec = rep.embedding_blob or self.organizer.embeddings.embed_text(
                        f"{rep.title} {rep.summary or ''}"
                    )
                    sim = _cosine_sim(lvec, rvec)
                    if sim >= 0.28 and sim > best_sim:
                        best_sim = sim
                        best_idx = idx
                if best_idx >= 0:
                    embed_clusters[best_idx].append(leaf)
                    placed = True
                if not placed:
                    embed_clusters.append([leaf])

            for idx, grp in enumerate(embed_clusters, start=1):
                name = self._derive_cluster_title(grp, fallback=f"General Topics {idx}")
                bucketed[name].extend(grp)

        # Ensure between 2 and 5 clusters
        items = sorted(bucketed.items(), key=lambda kv: (-len(kv[1]), kv[0]))

        # If everything landed in 1 bucket, bisect deterministically by node_type or midpoint
        if len(items) == 1 and len(items[0][1]) >= 4:
            all_members = items[0][1]
            decisions = [m for m in all_members if m.node_type == "decision"]
            others = [m for m in all_members if m.node_type != "decision"]
            if decisions and others:
                items = [(f"{items[0][0]} Decisions", decisions), (items[0][0], others)]
            else:
                mid = len(all_members) // 2
                items = [
                    (f"{items[0][0]} Core", all_members[:mid]),
                    (f"{items[0][0]} Details", all_members[mid:]),
                ]

        # Cap at 5 clusters by merging smallest tail buckets into "Core & Notes"
        if len(items) > 5:
            top4 = list(items[:4])
            tail_nodes: list[KBNode] = []
            for _, members in items[4:]:
                tail_nodes.extend(members)
            top4.append(("Core & Notes", tail_nodes))
            items = top4

        # Optional LLM namer refinement
        refined: list[tuple[str, list[KBNode]]] = []
        used_names: set[str] = set()
        for cname, members in items:
            final_name = cname
            if llm_namer is not None:
                try:
                    suggested = str(llm_namer(hub_title, [m.title for m in members]) or "").strip()
                    if suggested:
                        final_name = suggested[:80]
                except Exception:
                    pass
            base = final_name
            suffix = 2
            while final_name.lower() in used_names:
                final_name = f"{base} {suffix}"
                suffix += 1
            used_names.add(final_name.lower())
            refined.append((final_name, members))

        return refined

    @staticmethod
    def _derive_cluster_title(members: list[KBNode], *, fallback: str = "General Notes") -> str:
        counts: Counter[str] = Counter()
        for m in members:
            toks = re.findall(r"[a-z]{3,}", f"{m.title} {m.summary or ''}".lower())
            for t in toks:
                if t not in _CLUSTER_STOPWORDS:
                    counts[t] += 1
        top = [w.capitalize() for w, _ in counts.most_common(2)]
        return " & ".join(top) if top else fallback

    @staticmethod
    def _serialize_edge_for_undo(edge: KBEdge) -> dict[str, Any]:
        return {
            "id": edge.id,
            "source_node_id": edge.source_node_id,
            "target_node_id": edge.target_node_id,
            "relation_type": edge.relation_type,
            "weight": float(edge.weight),
            "metadata_json": edge.metadata_json or "{}",
            "valid_from": edge.valid_from.isoformat() if edge.valid_from else None,
            "valid_to": edge.valid_to.isoformat() if edge.valid_to else None,
        }

    @staticmethod
    def _save_undo_snapshot(db: Session, token_id: str, payload: dict[str, Any], ttl_seconds: float = 86400.0) -> None:
        now = time.time()
        db.execute(_CREATE_PLANS_TABLE_SQL)
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO kb_memory_plans
                    (token_id, kind, payload_json, created_at, expires_at)
                VALUES (:tid, 'undo', :payload, :created_at, :expires_at)
                """
            ),
            {
                "tid": token_id,
                "payload": json.dumps(payload, default=str),
                "created_at": now,
                "expires_at": now + ttl_seconds,
            },
        )
        db.flush()

    def revert_reorganization(self, db: Session, undo_token: str) -> dict[str, Any]:
        """Revert a previously applied ``SPLIT_SHELF`` using its ``kb_memory_plans`` Undo snapshot."""
        db.execute(_CREATE_PLANS_TABLE_SQL)
        row = db.execute(
            text("SELECT payload_json FROM kb_memory_plans WHERE token_id = :tid AND kind = 'undo'"),
            {"tid": undo_token},
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Undo token '{undo_token}' not found or expired."}

        payload = _json_loads_safe(row[0], {})
        created_edge_ids = list(payload.get("created_edge_ids") or [])
        created_shelf_ids = list(payload.get("created_shelf_ids") or [])
        removed_edges = list(payload.get("removed_edges") or [])

        # 1. Delete edges created during reorganization
        if created_edge_ids:
            db.query(KBEdge).filter(KBEdge.id.in_(created_edge_ids)).delete(synchronize_session=False)
            db.flush()

        # 2. Delete newly created shelves (and their FTS5 entries)
        shelves_removed = 0
        for sid in created_shelf_ids:
            shelf = db.query(KBNode).filter(KBNode.id == sid).first()
            if shelf is not None:
                db.delete(shelf)
                shelves_removed += 1
            try:
                db.execute(text("DELETE FROM kb_nodes_fts WHERE node_id = :nid"), {"nid": sid})
            except Exception:
                pass
        db.flush()

        # 3. Restore original edges verbatim
        edges_restored = 0
        for ed in removed_edges:
            exists = db.query(KBEdge).filter(KBEdge.id == ed["id"]).first()
            if exists is not None:
                continue
            restored = KBEdge(
                id=ed["id"],
                source_node_id=ed["source_node_id"],
                target_node_id=ed["target_node_id"],
                relation_type=ed["relation_type"],
                weight=float(ed.get("weight", 1.0)),
                metadata_json=ed.get("metadata_json") or "{}",
                valid_from=utcnow(),
                valid_to=None,
            )
            db.add(restored)
            edges_restored += 1

        db.execute(
            text("DELETE FROM kb_memory_plans WHERE token_id = :tid AND kind = 'undo'"),
            {"tid": undo_token},
        )
        db.flush()
        return {
            "ok": True,
            "reverted": True,
            "undo_token": undo_token,
            "shelves_removed": shelves_removed,
            "edges_restored": edges_restored,
        }

    # ------------------------------------------------------------------
    # Cold-Path Maintenance Helpers (Pass E)
    # ------------------------------------------------------------------

    def find_crowded_hubs(self, db: Session, *, max_direct_leaves: int = 8) -> list[tuple[KBNode, int]]:
        """Find active structural hubs with > max_direct_leaves direct non-shelf leaf children."""
        active_nodes = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")))
            .all()
        )
        nodes_by_id = {n.id: n for n in active_nodes}
        edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()

        leaf_counts: dict[str, set[str]] = defaultdict(set)
        for e in edges:
            pair = resolve_containment_direction(e, nodes_by_id)
            if pair is None:
                continue
            pid, cid = pair
            parent = nodes_by_id[pid]
            child = nodes_by_id[cid]
            if (
                parent.node_type in ("project", "domain", "feature", "pillar", "topic")
                and parent.status == "active"
                and child.node_type not in SHELF_TYPES
                and child.node_type not in ASSOCIATIVE_NODE_TYPES
            ):
                leaf_counts[pid].add(cid)

        crowded = [
            (nodes_by_id[pid], len(cids))
            for pid, cids in leaf_counts.items()
            if len(cids) > max_direct_leaves
        ]
        crowded.sort(key=lambda t: (-t[1], t[0].canonical_key))
        return crowded

    def detect_redundant_chains(self, db: Session) -> list[dict[str, Any]]:
        """Detect redundant single-child auto-created wrapper shelves (A -> B -> C, depth >= 3)."""
        depth_info = compute_graph_depths(db)
        active_nodes = (
            db.query(KBNode)
            .filter(KBNode.status.notin_(("archived", "superseded")))
            .all()
        )
        nodes_by_id = {n.id: n for n in active_nodes}
        edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()

        children_of: dict[str, list[str]] = defaultdict(list)
        for e in edges:
            pair = resolve_containment_direction(e, nodes_by_id)
            if pair is not None:
                pid, cid = pair
                if cid not in children_of[pid]:
                    children_of[pid].append(cid)

        redundant: list[dict[str, Any]] = []
        for n in active_nodes:
            if n.node_type not in ("feature", "pillar", "topic") or n.status != "active":
                continue
            d = depth_info.get(n.id, {}).get("depth", 0)
            if d < 3:
                continue
            attrs = _json_loads_safe(n.attributes_json, {})
            if attrs.get("pinned") or not attrs.get("auto_created_shelf", False):
                continue
            kids = children_of.get(n.id, [])
            if len(kids) == 1:
                parent_id = depth_info.get(n.id, {}).get("parent_id")
                parent_title = nodes_by_id[parent_id].title if parent_id in nodes_by_id else "?"
                child_title = nodes_by_id[kids[0]].title if kids[0] in nodes_by_id else "?"
                redundant.append(
                    {
                        "node_id": n.id,
                        "canonical_key": n.canonical_key,
                        "title": n.title,
                        "depth": d,
                        "chain": f"{parent_title} -> {n.title} -> {child_title}",
                    }
                )
        return redundant

    # ------------------------------------------------------------------
    # Multi-Hop Recursive Subtree Traversal (for Gateway & Context Packs)
    # ------------------------------------------------------------------

    def collect_recursive_subtree(
        self,
        db: Session,
        hub_id: str,
        *,
        max_depth: int = 5,
        allow_sleeping: bool = False,
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        """Recursively traverse containment edges down from ``hub_id`` (up to ``max_depth``)
        and collect each shelf's associative ``tech``/``concept`` satellites and leaf items.
        """
        q = db.query(KBNode).filter(KBNode.status.notin_(("archived", "superseded")))
        active_nodes = q.all()
        nodes_by_id = {n.id: n for n in active_nodes}
        hub = nodes_by_id.get(hub_id)
        if hub is None:
            return {"hub": None, "nodes": [], "edges": [], "shelf_groups": []}

        edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()
        children_of: dict[str, list[tuple[str, KBEdge]]] = defaultdict(list)
        assoc_of: dict[str, list[tuple[str, KBEdge]]] = defaultdict(list)

        for e in edges:
            pair = resolve_containment_direction(e, nodes_by_id)
            if pair is not None:
                pid, cid = pair
                children_of[pid].append((cid, e))
            else:
                if e.source_node_id in nodes_by_id and e.target_node_id in nodes_by_id:
                    assoc_of[e.source_node_id].append((e.target_node_id, e))
                    assoc_of[e.target_node_id].append((e.source_node_id, e))

        visited_nodes: dict[str, tuple[KBNode, int]] = {hub.id: (hub, 0)}
        collected_edges: list[KBEdge] = []
        seen_edge_ids: set[str] = set()
        shelf_groups: list[dict[str, Any]] = []

        # BFS down containment tree
        bfs: deque[tuple[str, int, list[str]]] = deque([(hub.id, 0, [hub.title])])
        while bfs:
            curr_id, rel_depth, path = bfs.popleft()
            curr_node = nodes_by_id[curr_id]

            group_tech: list[KBNode] = []
            group_concepts: list[KBNode] = []
            group_items: list[KBNode] = []

            # Collect associative satellites linked directly to this shelf
            for nb_id, ae in assoc_of.get(curr_id, ()):
                nb = nodes_by_id.get(nb_id)
                if nb is None or nb.node_type == "self":
                    continue
                if nb.status == "sleeping" and not allow_sleeping:
                    continue
                if nb.sensitivity == "secret" and not include_secrets:
                    continue
                if nb.node_type in ASSOCIATIVE_NODE_TYPES:
                    if nb.id not in visited_nodes:
                        visited_nodes[nb.id] = (nb, rel_depth + 1)
                    if ae.id not in seen_edge_ids:
                        seen_edge_ids.add(ae.id)
                        collected_edges.append(ae)
                    if nb.node_type == "tech":
                        group_tech.append(nb)
                    else:
                        group_concepts.append(nb)

            if rel_depth < max_depth:
                for cid, ce in children_of.get(curr_id, ()):
                    child = nodes_by_id.get(cid)
                    if child is None or child.node_type == "self":
                        continue
                    if child.status == "sleeping" and not allow_sleeping:
                        continue
                    if child.sensitivity == "secret" and not include_secrets:
                        continue
                    if ce.id not in seen_edge_ids:
                        seen_edge_ids.add(ce.id)
                        collected_edges.append(ce)
                    if cid not in visited_nodes:
                        visited_nodes[cid] = (child, rel_depth + 1)
                        if child.node_type in SHELF_TYPES:
                            bfs.append((cid, rel_depth + 1, [*path, child.title]))
                        else:
                            group_items.append(child)
                    elif child.node_type not in SHELF_TYPES:
                        group_items.append(child)

            if curr_node.node_type in SHELF_TYPES and (group_tech or group_concepts or group_items or curr_id == hub.id):
                shelf_groups.append(
                    {
                        "shelf_id": curr_node.id,
                        "canonical_key": curr_node.canonical_key,
                        "title": curr_node.title,
                        "shelf_path": path,
                        "path_label": " → ".join(path),
                        "rel_depth": rel_depth,
                        "tech": [{"id": t.id, "canonical_key": t.canonical_key, "title": t.title} for t in group_tech],
                        "concepts": [{"id": c.id, "canonical_key": c.canonical_key, "title": c.title} for c in group_concepts],
                        "items": [
                            {
                                "id": it.id,
                                "canonical_key": it.canonical_key,
                                "node_type": it.node_type,
                                "title": it.title,
                                "summary": it.summary or "",
                            }
                            for it in group_items
                        ],
                    }
                )

        return {
            "hub": hub,
            "nodes": list(visited_nodes.values()),
            "edges": collected_edges,
            "shelf_groups": shelf_groups,
        }
