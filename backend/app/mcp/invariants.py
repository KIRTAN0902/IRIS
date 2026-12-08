"""Transactional Graph Invariant Gate for IRIS Brain.

Captures pre-mutation graph stats and verifies post-mutation invariants inside
``begin_immediate_write(db)`` before commit so any structural regression
automatically rolls back the SQLite transaction.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models.knowledge_brain import KBEdge, KBNode

LAYER2_EXECUTION_TYPES: frozenset[str] = frozenset(
    {"checkpoint", "handoff", "priority", "goal", "task", "blocker"}
)
L2_ANCHORED_TYPES: frozenset[str] = frozenset({"checkpoint", "handoff", "priority"})
HUB_ANCHOR_TYPES: frozenset[str] = frozenset({"project", "domain"})

_FORWARD_CONTAINMENT: frozenset[str] = frozenset(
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
_REVERSE_CONTAINMENT: frozenset[str] = frozenset(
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


class GraphInvariantViolation(RuntimeError):
    """Raised when a graph mutation violates structural invariants."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = list(violations)
        super().__init__(f"Graph invariant violation(s): {'; '.join(self.violations)}")


@dataclass
class GraphStats:
    degree_zero_ids: set[str] = field(default_factory=set)
    unreachable_ids: set[str] = field(default_factory=set)
    l2_project_hub_map: dict[str, set[str]] = field(default_factory=dict)
    has_containment_cycle: bool = False


def _detect_containment_cycle(
    node_ids: set[str],
    edges: list[KBEdge],
) -> bool:
    """Return True if active containment edges form a directed cycle."""
    children_map: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        if e.source_node_id not in node_ids or e.target_node_id not in node_ids:
            continue
        if e.relation_type in _FORWARD_CONTAINMENT:
            children_map[e.source_node_id].append(e.target_node_id)
        elif e.relation_type in _REVERSE_CONTAINMENT:
            children_map[e.target_node_id].append(e.source_node_id)

    # 0 = unvisited, 1 = visiting, 2 = visited
    state: dict[str, int] = {}
    for start in node_ids:
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            curr, idx = stack[-1]
            nbrs = children_map.get(curr, [])
            if idx < len(nbrs):
                stack[-1] = (curr, idx + 1)
                nxt = nbrs[idx]
                nxt_state = state.get(nxt, 0)
                if nxt_state == 1:
                    return True
                if nxt_state == 0:
                    state[nxt] = 1
                    stack.append((nxt, 0))
            else:
                state[curr] = 2
                stack.pop()
    return False


def capture_graph_stats(db: Session) -> GraphStats:
    """Snapshot active Layer-1/2 connectivity, reachability from self:kirtan, and acyclicity."""
    db.flush()
    active_nodes = (
        db.query(KBNode)
        .filter(KBNode.status.notin_(("archived", "superseded")))
        .all()
    )
    nodes_by_id = {n.id: n for n in active_nodes}
    active_ids = set(nodes_by_id.keys())

    active_edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()

    adj: dict[str, set[str]] = defaultdict(set)
    for e in active_edges:
        if e.source_node_id in active_ids and e.target_node_id in active_ids:
            adj[e.source_node_id].add(e.target_node_id)
            adj[e.target_node_id].add(e.source_node_id)

    # 1. Active Layer-1 nodes with degree == 0
    degree_zero_ids = {
        n.id
        for n in active_nodes
        if n.node_type not in LAYER2_EXECUTION_TYPES
        and n.node_type != "self"
        and len(adj.get(n.id, ())) == 0
    }

    # 2. Unreachable active nodes from self:kirtan across all active edges
    self_node = next((n for n in active_nodes if n.canonical_key == "self:kirtan"), None)
    unreachable_ids: set[str] = set()
    if self_node is not None:
        visited: set[str] = {self_node.id}
        q: deque[str] = deque([self_node.id])
        while q:
            curr = q.popleft()
            for nxt in adj.get(curr, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)
        unreachable_ids = active_ids - visited

    # 3. Direct project/domain hub anchors for Layer-2 checkpoint/handoff/priority
    l2_project_hub_map: dict[str, set[str]] = {}
    for n in active_nodes:
        if n.node_type in L2_ANCHORED_TYPES:
            hubs = {
                nbr_id
                for nbr_id in adj.get(n.id, ())
                if nodes_by_id[nbr_id].node_type in HUB_ANCHOR_TYPES
            }
            l2_project_hub_map[n.id] = hubs

    # 4. Containment cycle check
    has_cycle = _detect_containment_cycle(active_ids, active_edges)

    return GraphStats(
        degree_zero_ids=degree_zero_ids,
        unreachable_ids=unreachable_ids,
        l2_project_hub_map=l2_project_hub_map,
        has_containment_cycle=has_cycle,
    )


def assert_graph_invariants(
    db: Session,
    before: GraphStats,
    *,
    allow_new_nodes: bool = True,
) -> None:
    """Verify no structural regressions occurred relative to ``before``."""
    after = capture_graph_stats(db)
    violations: list[str] = []

    new_orphans = sorted(after.degree_zero_ids - before.degree_zero_ids)
    if new_orphans:
        violations.append(f"new Layer-1 degree-0 orphans: {', '.join(new_orphans[:8])}")

    new_unreachable = sorted(after.unreachable_ids - before.unreachable_ids)
    if new_unreachable:
        violations.append(f"new unreachable island nodes: {', '.join(new_unreachable[:8])}")

    if after.has_containment_cycle:
        violations.append("containment cycle detected")

    lost_l2: list[str] = []
    for nid, prev_hubs in before.l2_project_hub_map.items():
        if not prev_hubs:
            continue
        if nid in after.l2_project_hub_map:
            if not (after.l2_project_hub_map[nid] & prev_hubs):
                lost_l2.append(nid)
    if lost_l2:
        violations.append(f"Layer-2 hub anchor lost: {', '.join(sorted(lost_l2)[:8])}")

    if not allow_new_nodes and len(after.l2_project_hub_map) > len(before.l2_project_hub_map):
        violations.append("unexpected new Layer-2 nodes created")

    if violations:
        raise GraphInvariantViolation(violations)
