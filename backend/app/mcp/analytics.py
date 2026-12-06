"""Lightweight Pure-Python Graph Analytics for IRIS Brain Observatory.

Provides deterministic Brandes' Betweenness Centrality, Weighted Label Propagation
Community Detection, and automatic topical cluster labeling in < 10 ms with zero
external dependencies.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any


def build_undirected_adjacency(
    node_ids: list[str],
    edges: list[tuple[str, str, float]],
) -> dict[str, dict[str, float]]:
    adj: dict[str, dict[str, float]] = {nid: {} for nid in node_ids}
    for src, tgt, w in edges:
        if src == tgt or src not in adj or tgt not in adj:
            continue
        weight = max(0.1, float(w or 1.0))
        adj[src][tgt] = max(adj[src].get(tgt, 0.0), weight)
        adj[tgt][src] = max(adj[tgt].get(src, 0.0), weight)
    return adj


def compute_betweenness_centrality(
    node_ids: list[str],
    adj: dict[str, dict[str, float]],
) -> dict[str, float]:
    """Exact Brandes' algorithm for unweighted undirected graphs, normalized to [0.0, 1.0]."""
    cb: dict[str, float] = {nid: 0.0 for nid in node_ids}
    n = len(node_ids)
    if n <= 2:
        return cb

    for s in node_ids:
        stack: list[str] = []
        pred: dict[str, list[str]] = {v: [] for v in node_ids}
        sigma: dict[str, float] = {v: 0.0 for v in node_ids}
        sigma[s] = 1.0
        dist: dict[str, int] = {v: -1 for v in node_ids}
        dist[s] = 0
        q: deque[str] = deque([s])

        while q:
            v = q.popleft()
            stack.append(v)
            dv = dist[v]
            for w in adj.get(v, ()):
                if dist[w] < 0:
                    q.append(w)
                    dist[w] = dv + 1
                if dist[w] == dv + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)

        delta: dict[str, float] = {v: 0.0 for v in node_ids}
        while stack:
            w = stack.pop()
            sw = sigma[w]
            if sw > 0:
                coeff = (1.0 + delta[w]) / sw
                for v in pred[w]:
                    delta[v] += sigma[v] * coeff
            if w != s:
                cb[w] += delta[w]

    # Undirected graph divides by 2; normalize by max score so top bridge is cleanly scaled
    for v in cb:
        cb[v] *= 0.5
    max_val = max(cb.values()) if cb else 0.0
    if max_val > 1e-9:
        for v in cb:
            cb[v] = round(cb[v] / max_val, 4)
    return cb


def detect_communities(
    nodes_meta: list[dict[str, Any]],
    adj: dict[str, dict[str, float]],
    betweenness: dict[str, float],
    *,
    max_iter: int = 20,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """Deterministic Weighted Label Propagation + automatic topical cluster labeling."""
    if not nodes_meta:
        return {}, []

    # Sort deterministically by (degree DESC, id ASC) so high-degree hubs seed stable labels
    ordered_ids = sorted(
        [n["id"] for n in nodes_meta],
        key=lambda nid: (-len(adj.get(nid, {})), nid),
    )
    meta_by_id = {n["id"]: n for n in nodes_meta}

    labels: dict[str, str] = {nid: nid for nid in ordered_ids}
    for _ in range(max_iter):
        changed = False
        for nid in ordered_ids:
            neighbors = adj.get(nid, {})
            if not neighbors:
                continue
            scores: dict[str, float] = defaultdict(float)
            for nb, w in neighbors.items():
                # Give slight gravity preference to project/self hubs so clusters stay coherent
                nb_type = meta_by_id[nb]["node_type"]
                hub_bonus = 1.35 if nb_type in ("project", "self") else 1.0
                scores[labels[nb]] += w * hub_bonus
            best_label = max(scores.items(), key=lambda kv: (kv[1], kv[0]))[0]
            if best_label != labels[nid]:
                labels[nid] = best_label
                changed = True
        if not changed:
            break

    # Group nodes by raw label
    groups: dict[str, list[str]] = defaultdict(list)
    for nid, lbl in labels.items():
        groups[lbl].append(nid)

    # Order communities by size DESC, then deterministic key
    sorted_groups = sorted(groups.values(), key=lambda g: (-len(g), min(g)))

    node_to_comm: dict[str, int] = {}
    communities_out: list[dict[str, Any]] = []

    type_priority = {
        "project": 5,
        "self": 4,
        "concept": 3,
        "tech": 2,
        "identity": 2,
    }

    for idx, member_ids in enumerate(sorted_groups, start=1):
        for nid in member_ids:
            node_to_comm[nid] = idx

        ranked = sorted(
            member_ids,
            key=lambda nid: (
                type_priority.get(meta_by_id[nid]["node_type"], 1),
                betweenness.get(nid, 0.0),
                len(adj.get(nid, {})),
                meta_by_id[nid]["title"],
            ),
            reverse=True,
        )
        top_titles: list[str] = []
        for nid in ranked:
            t = str(meta_by_id[nid]["title"]).strip()
            if t and t not in top_titles:
                top_titles.append(t)
            if len(top_titles) >= 2:
                break

        prefix = f"{idx:02d}"
        label_name = f"{prefix} · {' & '.join(top_titles)}" if top_titles else f"{prefix} · Cluster"

        top_concepts = [
            meta_by_id[nid]["title"]
            for nid in ranked
            if meta_by_id[nid]["node_type"] in ("concept", "tech", "project", "identity")
        ][:4]

        communities_out.append(
            {
                "id": idx,
                "label": label_name,
                "node_count": len(member_ids),
                "top_concepts": top_concepts,
            }
        )

    return node_to_comm, communities_out
