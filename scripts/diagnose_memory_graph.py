"""Read-only Forensic Diagnostic Script for IRIS Brain Memory Graph.

Safely snapshots live `backend/iris.db` and the newest `backend/backups/iris_pre_librarian_*.db`
via the SQLite Online Backup API into a temporary directory, then performs:
  1. SQL-level orphan, dangling-edge, and disconnected-component detection
  2. Exact `/api/brain/graph` serialization simulation (default UI parameters)
  3. Per-star before/after diff against the pre-librarian backup
  4. Inspection of `kb_memory_plans`, duplicate/contradiction candidates, and offline retrieval checks

Usage:
    backend\\.venv\\Scripts\\python.exe scripts\\diagnose_memory_graph.py
    backend\\.venv\\Scripts\\python.exe scripts\\diagnose_memory_graph.py --json-out <path>
    backend\\.venv\\Scripts\\python.exe scripts\\diagnose_memory_graph.py --eval-retrieval
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.routes.brain import get_brain_graph
from app.mcp.librarian import classify_edge_role, compute_graph_depths
from app.mcp.ontology import get_default_ontology

DEFAULT_LIVE_DB = BACKEND_DIR / "iris.db"
DEFAULT_BACKUPS_DIR = BACKEND_DIR / "backups"


def snapshot_sqlite_readonly(src_path: Path, dst_path: Path) -> None:
    """Copy a SQLite DB into dst_path via the Online Backup API without mutating src_path."""
    # Try URI mode=ro first; if WAL files require shm access, fall back to query_only=ON.
    try:
        src_conn = sqlite3.connect(f"file:{src_path.resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        src_conn = sqlite3.connect(str(src_path.resolve()))
        src_conn.execute("PRAGMA query_only = ON;")
    dst_conn = sqlite3.connect(str(dst_path.resolve()))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def find_newest_pre_librarian_backup(backups_dir: Path) -> Path | None:
    if not backups_dir.is_dir():
        return None
    candidates = sorted(
        backups_dir.glob("iris_pre_librarian_*.db"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def load_raw_graph(db_path: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        nodes: dict[str, dict[str, Any]] = {}
        for row in conn.execute(
            """
            SELECT id, node_type, canonical_key, title, summary, status,
                   sensitivity, importance, source_client, created_at, updated_at
            FROM kb_nodes
            """
        ):
            nodes[row["id"]] = dict(row)

        edges: list[dict[str, Any]] = []
        for row in conn.execute(
            """
            SELECT id, source_node_id, target_node_id, relation_type,
                   weight, valid_from, valid_to
            FROM kb_edges
            """
        ):
            edges.append(dict(row))
        return nodes, edges
    finally:
        conn.close()


def load_memory_plans(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "kb_memory_plans" not in tables:
            return []
        cols = [r[1] for r in conn.execute("PRAGMA table_info(kb_memory_plans)").fetchall()]
        safe_cols = [c for c in cols if c not in ("before_snapshot_json", "after_snapshot_json", "plan_json")]
        order_col = "created_at" if "created_at" in cols else cols[0]
        rows = conn.execute(
            f"SELECT {', '.join(safe_cols)} FROM kb_memory_plans ORDER BY {order_col} DESC LIMIT 25"
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def bfs_reachable(
    root_ids: list[str],
    adj: dict[str, set[str]],
) -> set[str]:
    visited: set[str] = set()
    q: deque[str] = deque()
    for r in root_ids:
        if r not in visited:
            visited.add(r)
            q.append(r)
    while q:
        curr = q.popleft()
        for nb in adj.get(curr, ()):
            if nb not in visited:
                visited.add(nb)
                q.append(nb)
    return visited


def find_components(node_ids: set[str], adj: dict[str, set[str]]) -> list[list[str]]:
    seen: set[str] = set()
    comps: list[list[str]] = []
    for nid in sorted(node_ids):
        if nid in seen:
            continue
        comp = sorted(bfs_reachable([nid], adj) & node_ids)
        seen.update(comp)
        comps.append(comp)
    comps.sort(key=len, reverse=True)
    return comps


def format_edge_list(
    node_id: str,
    edges: list[dict[str, Any]],
    nodes_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in edges:
        if e["source_node_id"] == node_id:
            direction = "OUT"
            other_id = e["target_node_id"]
        elif e["target_node_id"] == node_id:
            direction = "IN"
            other_id = e["source_node_id"]
        else:
            continue
        other = nodes_map.get(other_id)
        out.append(
            {
                "edge_id": e["id"][:8],
                "direction": direction,
                "relation_type": e["relation_type"],
                "edge_role": classify_edge_role(e["relation_type"]),
                "valid_to": e["valid_to"],
                "other_id": other_id[:8],
                "other_key": other["canonical_key"] if other else "<MISSING>",
                "other_type": other["node_type"] if other else "<MISSING>",
                "other_status": other["status"] if other else "<MISSING>",
            }
        )
    return out


def make_sqlalchemy_session(db_path: Path):
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    engine = create_engine(
        "sqlite://",
        creator=lambda: sqlite3.connect(uri, uri=True),
        future=True,
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal()


def run_offline_retrieval_eval(db_path: Path) -> list[dict[str, Any]]:
    """Run 10 representative offline queries via BrainGateway.query (0 LLM calls)."""
    from app.mcp.gateway import BrainGateway
    from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer

    queries = [
        ("project_brief_iris", "IRIS voice assistant architecture backend frontend", "iris"),
        ("project_brief_netr", "NETR radar tracking system", "netr"),
        ("cross_project_tech", "FastAPI SQLite React TypeScript", None),
        ("life_fitness", "workout gym fitness health routine", None),
        ("preferences", "Kirtan preferences communication style TTS", None),
        ("exact_identifier", "librarian_reshelve_db split_shelf", None),
        ("sleeping_isolation", "sleeping paused archived projects", None),
        ("multi_hop_feature", "memory graph knowledge brain MCP", "iris"),
        ("tts_voice_change", "Edge TTS Gemini TTS Kokoro voice", "iris"),
        ("identity_self", "Who is Kirtan goals priorities", None),
    ]
    engine, db = make_sqlalchemy_session(db_path)
    results: list[dict[str, Any]] = []
    try:
        organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        gateway = BrainGateway(organizer=organizer)
        for label, q_text, proj in queries:
            try:
                res = gateway.query(db, query=q_text, project_key=proj, limit=8).to_dict()
                nodes = res.get("nodes") or []
                results.append(
                    {
                        "label": label,
                        "query": q_text,
                        "project": proj,
                        "intent": res.get("intent"),
                        "hit_count": len(nodes),
                        "sleeping_omitted": res.get("sleeping_omitted") or [],
                        "top_hits": [
                            {
                                "key": n.get("canonical_key"),
                                "type": n.get("node_type"),
                                "status": n.get("status"),
                                "title": (n.get("title") or "")[:60],
                                "score": round(float(n.get("score", 0.0)), 4)
                                if n.get("score") is not None
                                else None,
                            }
                            for n in nodes[:5]
                        ],
                    }
                )
            except Exception as exc:
                results.append({"label": label, "query": q_text, "error": str(exc)})
    finally:
        db.close()
        engine.dispose()
    return results


def find_duplicate_and_conflict_candidates(
    nodes: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    active = [n for n in nodes.values() if n["status"] not in ("archived", "superseded")]
    by_norm_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n in active:
        norm = " ".join((n["title"] or "").lower().split())
        if len(norm) >= 4:
            by_norm_title[norm].append(n)
    dup_titles = {
        t: [
            {"id": n["id"][:8], "key": n["canonical_key"], "type": n["node_type"], "status": n["status"]}
            for n in lst
        ]
        for t, lst in by_norm_title.items()
        if len(lst) > 1
    }

    # Check known contradiction keywords (e.g. NETRA vs NETR, TTS engines)
    tts_nodes = [
        {"id": n["id"][:8], "key": n["canonical_key"], "type": n["node_type"], "status": n["status"], "title": n["title"][:80]}
        for n in active
        if any(k in ((n["title"] or "") + " " + (n["summary"] or "")).lower() for k in ("edge tts", "gemini tts", "kokoro", "tts"))
    ]
    netr_nodes = [
        {"id": n["id"][:8], "key": n["canonical_key"], "type": n["node_type"], "status": n["status"], "title": n["title"][:80]}
        for n in active
        if any(k in ((n["canonical_key"] or "") + " " + (n["title"] or "")).lower() for k in ("netra", "netr"))
    ]
    superseded_nodes = [
        {"id": n["id"][:8], "key": n["canonical_key"], "type": n["node_type"], "title": n["title"][:80]}
        for n in nodes.values()
        if n["status"] == "superseded"
    ]
    return {
        "duplicate_normalized_titles": dup_titles,
        "tts_active_nodes": tts_nodes,
        "netr_netra_active_nodes": netr_nodes,
        "superseded_node_count": len(superseded_nodes),
    }


def analyze(live_db: Path, backup_db: Path | None, eval_retrieval: bool = False) -> dict[str, Any]:
    ontology = get_default_ontology()
    knowledge_classes = set(ontology.get_classes_by_layer("knowledge"))
    execution_classes = set(ontology.get_classes_by_layer("execution"))

    with tempfile.TemporaryDirectory(prefix="iris_diag_") as tmpdir:
        tmp = Path(tmpdir)
        live_snap = tmp / "live_snapshot.db"
        snapshot_sqlite_readonly(live_db, live_snap)

        backup_snap: Path | None = None
        if backup_db and backup_db.is_file():
            backup_snap = tmp / "backup_snapshot.db"
            snapshot_sqlite_readonly(backup_db, backup_snap)

        live_nodes, live_edges = load_raw_graph(live_snap)
        backup_nodes, backup_edges = load_raw_graph(backup_snap) if backup_snap else ({}, [])
        plans = load_memory_plans(live_snap)

        # Simulate /api/brain/graph with default parameters (what brain-ui calls)
        engine, db = make_sqlalchemy_session(live_snap)
        try:
            api_graph = get_brain_graph(
                include_superseded=False,
                include_execution=False,
                include_sleeping=True,
                expand_project_execution=None,
                project=None,
                node_types=None,
                limit=800,
                db=db,
            )
            api_graph_with_exec = get_brain_graph(
                include_superseded=False,
                include_execution=True,
                include_sleeping=True,
                expand_project_execution=None,
                project=None,
                node_types=None,
                limit=800,
                db=db,
            )
            depth_map = compute_graph_depths(db, include_archived=False, include_superseded=False)
            fts_count = db.execute(text("SELECT COUNT(*) FROM kb_nodes_fts")).scalar()
            episode_count = db.execute(text("SELECT COUNT(*) FROM kb_episodes")).scalar()
        finally:
            db.close()
            engine.dispose()

        # --- SQL-level analysis (non-archived, non-superseded) ---
        live_visible_sql_ids = {
            nid for nid, n in live_nodes.items() if n["status"] not in ("archived", "superseded")
        }
        live_l1_sql_ids = {
            nid for nid in live_visible_sql_ids if live_nodes[nid]["node_type"] in knowledge_classes
        }

        active_edges_sql = [e for e in live_edges if e["valid_to"] is None]
        expired_edges_sql = [e for e in live_edges if e["valid_to"] is not None]

        # Build SQL adjacency on active edges between non-archived/non-superseded nodes
        adj_sql_all: dict[str, set[str]] = defaultdict(set)
        adj_sql_l1: dict[str, set[str]] = defaultdict(set)
        adj_sql_containment: dict[str, set[str]] = defaultdict(set)
        edges_by_node_active: dict[str, list[dict[str, Any]]] = defaultdict(list)
        edges_by_node_expired: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for e in active_edges_sql:
            s, t = e["source_node_id"], e["target_node_id"]
            edges_by_node_active[s].append(e)
            edges_by_node_active[t].append(e)
            if s in live_visible_sql_ids and t in live_visible_sql_ids:
                adj_sql_all[s].add(t)
                adj_sql_all[t].add(s)
                if classify_edge_role(e["relation_type"]) == "containment":
                    adj_sql_containment[s].add(t)
                    adj_sql_containment[t].add(s)
            if s in live_l1_sql_ids and t in live_l1_sql_ids:
                adj_sql_l1[s].add(t)
                adj_sql_l1[t].add(s)

        for e in expired_edges_sql:
            edges_by_node_expired[e["source_node_id"]].append(e)
            edges_by_node_expired[e["target_node_id"]].append(e)

        # Backup edges by node (active only)
        backup_edges_by_node_active: dict[str, list[dict[str, Any]]] = defaultdict(list)
        backup_edges_by_key_active: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in backup_edges:
            if e["valid_to"] is None:
                s, t = e["source_node_id"], e["target_node_id"]
                backup_edges_by_node_active[s].append(e)
                backup_edges_by_node_active[t].append(e)
                if s in backup_nodes:
                    backup_edges_by_key_active[backup_nodes[s]["canonical_key"]].append(e)
                if t in backup_nodes:
                    backup_edges_by_key_active[backup_nodes[t]["canonical_key"]].append(e)

        self_ids = [
            nid for nid, n in live_nodes.items()
            if n["canonical_key"] == "self:kirtan" or n["node_type"] == "self"
        ]
        reachable_sql_all = bfs_reachable(self_ids, adj_sql_all)
        reachable_sql_l1 = bfs_reachable(self_ids, adj_sql_l1)
        reachable_sql_containment = bfs_reachable(self_ids, adj_sql_containment)

        sql_degree0_all = sorted(
            nid for nid in live_visible_sql_ids if len(adj_sql_all.get(nid, set())) == 0
        )
        sql_unreachable_all = sorted(live_visible_sql_ids - reachable_sql_all)
        sql_unreachable_l1 = sorted(live_l1_sql_ids - reachable_sql_l1)
        sql_components_all = find_components(live_visible_sql_ids, adj_sql_all)
        sql_components_l1 = find_components(live_l1_sql_ids, adj_sql_l1)

        # --- API-level analysis (/api/brain/graph default) ---
        api_nodes = {n["id"]: n for n in api_graph["nodes"]}
        api_edges = api_graph["edges"]
        api_adj_all: dict[str, set[str]] = defaultdict(set)
        api_adj_active_only: dict[str, set[str]] = defaultdict(set)
        api_edges_by_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in api_edges:
            s, t = e["source"], e["target"]
            api_edges_by_node[s].append(e)
            api_edges_by_node[t].append(e)
            api_adj_all[s].add(t)
            api_adj_all[t].add(s)
            if e.get("valid_to") is None:
                api_adj_active_only[s].add(t)
                api_adj_active_only[t].add(s)

        api_degree0 = sorted(nid for nid in api_nodes if len(api_adj_all.get(nid, set())) == 0)
        api_active_degree0 = sorted(nid for nid in api_nodes if len(api_adj_active_only.get(nid, set())) == 0)
        api_reachable = bfs_reachable(self_ids, api_adj_all)
        api_unreachable = sorted(set(api_nodes.keys()) - api_reachable)
        api_expired_edges_leaked = [e for e in api_edges if e.get("valid_to") is not None]

        # Also check nodes that ONLY have associative edges in API (no containment edge!)
        api_only_associative = []
        for nid, n in api_nodes.items():
            if n["node_type"] == "self":
                continue
            elist = api_edges_by_node.get(nid, [])
            if elist and all(e.get("edge_role") == "associative" for e in elist):
                api_only_associative.append(nid)

        # Union of ALL problematic/lone/disconnected/visually-detached stars across SQL and API
        flagged_ids = sorted(
            set(sql_degree0_all)
            | set(sql_unreachable_all)
            | set(sql_unreachable_l1)
            | set(api_degree0)
            | set(api_active_degree0)
            | set(api_unreachable)
            | set(api_only_associative)
        )

        # Edge diff between pre_librarian backup and live DB
        backup_edge_sigs = {
            (
                backup_nodes[e["source_node_id"]]["canonical_key"] if e["source_node_id"] in backup_nodes else e["source_node_id"],
                e["relation_type"],
                backup_nodes[e["target_node_id"]]["canonical_key"] if e["target_node_id"] in backup_nodes else e["target_node_id"],
                e["valid_to"] is None,
            )
            for e in backup_edges
        }
        live_edge_sigs = {
            (
                live_nodes[e["source_node_id"]]["canonical_key"] if e["source_node_id"] in live_nodes else e["source_node_id"],
                e["relation_type"],
                live_nodes[e["target_node_id"]]["canonical_key"] if e["target_node_id"] in live_nodes else e["target_node_id"],
                e["valid_to"] is None,
            )
            for e in live_edges
        }
        added_edges_since_backup = sorted(live_edge_sigs - backup_edge_sigs)
        removed_edges_since_backup = sorted(backup_edge_sigs - live_edge_sigs)

        per_star_rows: list[dict[str, Any]] = []
        root_cause_counts: Counter[str] = Counter()

        for nid in flagged_ids:
            n = live_nodes[nid]
            layer = ontology.get_layer(n["node_type"])
            active_e = format_edge_list(nid, edges_by_node_active.get(nid, []), live_nodes)
            expired_e = format_edge_list(nid, edges_by_node_expired.get(nid, []), live_nodes)
            before_e = (
                format_edge_list(nid, backup_edges_by_node_active.get(nid, []), backup_nodes)
                if nid in backup_nodes
                else []
            )
            api_e = api_edges_by_node.get(nid, [])
            api_e_active = [e for e in api_e if e.get("valid_to") is None]
            api_e_expired = [e for e in api_e if e.get("valid_to") is not None]
            api_node_obj = api_nodes.get(nid)

            existed_before = nid in backup_nodes
            had_active_before = len(before_e) > 0
            active_to_visible_now = [
                e for e in active_e if e["other_status"] not in ("archived", "superseded", "<MISSING>")
            ]

            # Categorize root cause
            if not active_to_visible_now and expired_e and had_active_before:
                cause = "expired_without_replacement"
            elif not active_to_visible_now and not existed_before:
                cause = "new_node_unlinked"
            elif not active_to_visible_now and not had_active_before:
                if layer == "execution":
                    cause = "pre_existing_orphan_layer2"
                else:
                    cause = "pre_existing_orphan_layer1"
            elif not active_to_visible_now and active_e:
                cause = "dangling_only_archived_or_superseded_neighbors"
            elif nid in api_nodes and len(api_e) == 0 and len(active_to_visible_now) > 0:
                cause = "edges_filtered_out_by_api_layer1_filter"
            elif nid in api_nodes and len(api_e_active) == 0 and len(api_e_expired) > 0:
                cause = "only_expired_edges_leaked_in_api"
            elif nid not in reachable_sql_all and len(active_to_visible_now) > 0:
                cause = "disconnected_island_in_sql"
            elif nid in live_l1_sql_ids and nid not in reachable_sql_l1 and nid in reachable_sql_all:
                cause = "connected_only_via_layer2_execution_bridge"
            elif nid in api_nodes and nid not in api_reachable:
                cause = "disconnected_island_in_api"
            elif nid in api_only_associative:
                had_containment_before = any(e["edge_role"] == "containment" for e in before_e)
                before_neighbors = {e["other_key"] for e in before_e}
                now_neighbors = {e["other_key"] for e in active_to_visible_now}
                if had_containment_before:
                    cause = "demoted_from_containment_to_associative"
                elif before_neighbors != now_neighbors:
                    cause = "associative_only_relinked_by_librarian_ui_invisible"
                else:
                    cause = "associative_only_no_containment_ui_invisible"
            else:
                cause = "other_anomaly"

            root_cause_counts[cause] += 1
            per_star_rows.append(
                {
                    "id_short": nid[:8],
                    "id": nid,
                    "canonical_key": n["canonical_key"],
                    "title": n["title"],
                    "node_type": n["node_type"],
                    "layer": layer,
                    "status": n["status"],
                    "source_client": n["source_client"],
                    "existed_before": existed_before,
                    "in_api_graph_default": nid in api_nodes,
                    "api_depth": api_node_obj.get("depth") if api_node_obj else None,
                    "api_tier": api_node_obj.get("tier") if api_node_obj else None,
                    "api_primary_project_key": api_node_obj.get("primary_project_key") if api_node_obj else None,
                    "edges_before_count": len(before_e),
                    "edges_before": before_e,
                    "active_edges_sql_count": len(active_e),
                    "active_edges_visible_sql_count": len(active_to_visible_now),
                    "active_edges_sql": active_e,
                    "expired_edges_sql_count": len(expired_e),
                    "expired_edges_sql": expired_e,
                    "api_visible_edges_count": len(api_e),
                    "api_visible_active_edges_count": len(api_e_active),
                    "api_visible_expired_edges_count": len(api_e_expired),
                    "reachable_sql_all": nid in reachable_sql_all,
                    "reachable_sql_l1": nid in reachable_sql_l1,
                    "reachable_sql_containment": nid in reachable_sql_containment,
                    "reachable_api": nid in api_reachable,
                    "exact_root_cause": cause,
                }
            )

        # Also check before/after counts
        before_active_edges = [e for e in backup_edges if e["valid_to"] is None]
        before_visible_ids = {
            nid for nid, n in backup_nodes.items() if n["status"] not in ("archived", "superseded")
        }
        before_adj: dict[str, set[str]] = defaultdict(set)
        for e in before_active_edges:
            s, t = e["source_node_id"], e["target_node_id"]
            if s in before_visible_ids and t in before_visible_ids:
                before_adj[s].add(t)
                before_adj[t].add(s)
        before_deg0 = [nid for nid in before_visible_ids if len(before_adj.get(nid, set())) == 0]
        before_self_ids = [
            nid for nid, n in backup_nodes.items()
            if n["canonical_key"] == "self:kirtan" or n["node_type"] == "self"
        ]
        before_unreachable = sorted(before_visible_ids - bfs_reachable(before_self_ids, before_adj))

        # Check newly created nodes & newly expired edges since pre_librarian
        new_node_ids = sorted(set(live_nodes.keys()) - set(backup_nodes.keys()))
        new_nodes_summary = [
            {
                "id_short": nid[:8],
                "canonical_key": live_nodes[nid]["canonical_key"],
                "node_type": live_nodes[nid]["node_type"],
                "title": live_nodes[nid]["title"],
                "status": live_nodes[nid]["status"],
                "active_edges": len(edges_by_node_active.get(nid, [])),
            }
            for nid in new_node_ids
        ]

        # Check nodes that LOST all active edges or became unreachable since pre_librarian
        newly_expired_edge_count = len(expired_edges_sql) - len(
            [e for e in backup_edges if e["valid_to"] is not None]
        )

        # Depth histogram in live
        depth_hist = Counter(info["depth"] for info in depth_map.values())

        # Check disconnected islands in detail
        islands_sql_all = [
            [
                {
                    "id_short": nid[:8],
                    "key": live_nodes[nid]["canonical_key"],
                    "type": live_nodes[nid]["node_type"],
                    "layer": ontology.get_layer(live_nodes[nid]["node_type"]),
                }
                for nid in comp
            ]
            for comp in sql_components_all
            if not any(nid in self_ids for nid in comp) and len(comp) > 1
        ]
        islands_sql_l1 = [
            [
                {
                    "id_short": nid[:8],
                    "key": live_nodes[nid]["canonical_key"],
                    "type": live_nodes[nid]["node_type"],
                }
                for nid in comp
            ]
            for comp in sql_components_l1
            if not any(nid in self_ids for nid in comp) and len(comp) > 1
        ]

        # Node type / status breakdown
        status_counts = Counter(n["status"] for n in live_nodes.values())
        type_counts = Counter(
            n["node_type"] for n in live_nodes.values() if n["status"] not in ("archived", "superseded")
        )
        edge_rel_active = Counter(e["relation_type"] for e in active_edges_sql)
        edge_rel_expired = Counter(e["relation_type"] for e in expired_edges_sql)

        dup_conflicts = find_duplicate_and_conflict_candidates(live_nodes)
        retrieval_eval = run_offline_retrieval_eval(live_snap) if eval_retrieval else []

        return {
            "meta": {
                "live_db": str(live_db),
                "backup_db": str(backup_db) if backup_db else None,
                "live_total_nodes": len(live_nodes),
                "live_visible_sql_nodes": len(live_visible_sql_ids),
                "live_l1_sql_nodes": len(live_l1_sql_ids),
                "live_fts_nodes": fts_count,
                "live_episodes": episode_count,
                "live_status_counts": dict(status_counts),
                "live_active_type_counts": dict(type_counts),
                "live_total_edges": len(live_edges),
                "live_active_edges": len(active_edges_sql),
                "live_expired_edges": len(expired_edges_sql),
                "newly_expired_edges_since_backup": newly_expired_edge_count,
                "live_edge_relations_active": dict(edge_rel_active),
                "live_edge_relations_expired": dict(edge_rel_expired),
                "depth_histogram": dict(sorted(depth_hist.items())),
                "backup_total_nodes": len(backup_nodes),
                "backup_visible_sql_nodes": len(before_visible_ids),
                "backup_active_edges": len(before_active_edges),
                "backup_degree0_count": len(before_deg0),
                "backup_unreachable_count": len(before_unreachable),
            },
            "summary_counts": {
                "sql_degree0_all_non_archived": len(sql_degree0_all),
                "sql_unreachable_from_self_all": len(sql_unreachable_all),
                "sql_unreachable_from_self_l1": len(sql_unreachable_l1),
                "sql_unreachable_containment_only": len(live_visible_sql_ids - reachable_sql_containment),
                "api_default_total_nodes": len(api_nodes),
                "api_default_total_edges": len(api_edges),
                "api_default_expired_edges_leaked": len(api_expired_edges_leaked),
                "api_default_degree0_nodes": len(api_degree0),
                "api_default_active_degree0_nodes": len(api_active_degree0),
                "api_default_unreachable_nodes": len(api_unreachable),
                "api_default_only_associative_nodes": len(api_only_associative),
                "api_with_exec_total_nodes": len(api_graph_with_exec["nodes"]),
                "api_with_exec_total_edges": len(api_graph_with_exec["edges"]),
                "total_flagged_stars": len(per_star_rows),
                "root_cause_breakdown": dict(root_cause_counts),
            },
            "new_nodes_since_backup": new_nodes_summary,
            "added_edges_since_backup": [
                {"source": s, "relation": r, "target": t, "active": a}
                for s, r, t, a in added_edges_since_backup
            ],
            "removed_edges_since_backup": [
                {"source": s, "relation": r, "target": t, "active": a}
                for s, r, t, a in removed_edges_since_backup
            ],
            "islands_sql_all": islands_sql_all,
            "islands_sql_l1": islands_sql_l1,
            "api_only_associative_keys": [
                {
                    "id_short": nid[:8],
                    "key": api_nodes[nid]["canonical_key"],
                    "type": api_nodes[nid]["node_type"],
                    "depth": api_nodes[nid]["depth"],
                    "edge_count": len(api_edges_by_node[nid]),
                }
                for nid in api_only_associative
            ],
            "memory_plans": plans,
            "duplicates_and_conflicts": dup_conflicts,
            "per_star_forensics": per_star_rows,
            "retrieval_eval": retrieval_eval,
        }


def print_summary(report: dict[str, Any]) -> None:
    m = report["meta"]
    s = report["summary_counts"]
    print("=" * 78)
    print("IRIS MEMORY GRAPH FORENSIC DIAGNOSTIC (READ-ONLY SNAPSHOT)")
    print("=" * 78)
    print(f"Live DB   : {m['live_db']}")
    print(f"Backup DB : {m['backup_db']}")
    print(
        f"Nodes     : total={m['live_total_nodes']} | non-archived/non-superseded={m['live_visible_sql_nodes']} "
        f"(L1={m['live_l1_sql_nodes']}) | FTS={m['live_fts_nodes']} | Episodes={m['live_episodes']}"
    )
    print(
        f"Edges     : total={m['live_total_edges']} | active={m['live_active_edges']} "
        f"| expired={m['live_expired_edges']} (newly expired since backup: {m['newly_expired_edges_since_backup']})"
    )
    print(f"Depths    : {m['depth_histogram']}")
    print(f"Statuses  : {m['live_status_counts']}")
    print("-" * 78)
    print(f"Backup baseline : degree0={m['backup_degree0_count']} | unreachable_from_self={m['backup_unreachable_count']}")
    print(f"Live SQL (all)  : degree0={s['sql_degree0_all_non_archived']} | unreachable_from_self={s['sql_unreachable_from_self_all']}")
    print(f"Live SQL (L1)   : unreachable_from_self_L1={s['sql_unreachable_from_self_l1']}")
    print(f"Live SQL (cont) : unreachable_containment_only={s['sql_unreachable_containment_only']}")
    print(
        f"API /brain/graph: nodes={s['api_default_total_nodes']} | edges={s['api_default_total_edges']} "
        f"(EXPIRED LEAKED={s['api_default_expired_edges_leaked']})"
    )
    print(
        f"API lone stars  : degree0={s['api_default_degree0_nodes']} | active_degree0={s['api_default_active_degree0_nodes']} "
        f"| unreachable={s['api_default_unreachable_nodes']} | associative_only={s['api_default_only_associative_nodes']}"
    )
    print(f"Root causes     : {s['root_cause_breakdown']}")
    print("-" * 78)
    print(f"New nodes since backup ({len(report['new_nodes_since_backup'])}):")
    for nn in report["new_nodes_since_backup"]:
        print(f"  + [{nn['node_type']}] {nn['canonical_key']} \"{nn['title']}\" (active_edges={nn['active_edges']})")
    print("-" * 78)
    print(f"FLAGGED STARS ({len(report['per_star_forensics'])}):")
    for row in report["per_star_forensics"]:
        before_str = ", ".join(f"{e['direction']}:{e['relation_type']}->{e['other_key']}" for e in row["edges_before"][:3])
        act_str = ", ".join(f"{e['direction']}:{e['relation_type']}->{e['other_key']}" for e in row["active_edges_sql"][:3])
        exp_str = ", ".join(f"{e['direction']}:{e['relation_type']}->{e['other_key']}" for e in row["expired_edges_sql"][:3])
        print(
            f"  * {row['id_short']} | {row['canonical_key']} ({row['node_type']}/{row['layer']}/{row['status']}) "
            f"| cause={row['exact_root_cause']} | in_api={row['in_api_graph_default']} "
            f"| api_e={row['api_visible_edges_count']}(act={row['api_visible_active_edges_count']},exp={row['api_visible_expired_edges_count']})"
        )
        if before_str:
            print(f"      before : {before_str}")
        if act_str:
            print(f"      active : {act_str}")
        if exp_str:
            print(f"      expired: {exp_str}")


def print_markdown_table(report: dict[str, Any]) -> None:
    print("| # | Node ID | Canonical Key | Title | Type | Layer | Status | Source | Depth | Edges Before (`pre_librarian`) | Active SQL Edges Now | Expired SQL | API Visible | Root Cause |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for idx, r in enumerate(report["per_star_forensics"], start=1):
        before = "; ".join(f"{e['direction']}:{e['relation_type']}->{e['other_key']}" for e in r["edges_before"]) or "none"
        now = "; ".join(f"{e['direction']}:{e['relation_type']}->{e['other_key']}" for e in r["active_edges_sql"]) or "none"
        title = (r["title"] or "").replace("|", "/").strip()[:44]
        print(
            f"| {idx} | `{r['id_short']}` | `{r['canonical_key']}` | {title} | `{r['node_type']}` | "
            f"`{r['layer']}` | `{r['status']}` | `{r['source_client'] or '-'}` | `{r['api_depth']}` | "
            f"{before} | {now} | {r['expired_edges_sql_count']} | {r['api_visible_edges_count']} | `{r['exact_root_cause']}` |"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only forensic audit of IRIS memory graph.")
    parser.add_argument("--live-db", type=Path, default=DEFAULT_LIVE_DB)
    parser.add_argument("--backup-db", type=Path, default=None)
    parser.add_argument("--eval-retrieval", action="store_true", default=False)
    parser.add_argument("--markdown-table", action="store_true", default=False)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    live_db = args.live_db.resolve()
    if not live_db.is_file():
        print(f"ERROR: Live DB not found: {live_db}", file=sys.stderr)
        return 1

    backup_db = args.backup_db.resolve() if args.backup_db else find_newest_pre_librarian_backup(DEFAULT_BACKUPS_DIR)
    report = analyze(live_db, backup_db, eval_retrieval=args.eval_retrieval)
    if args.markdown_table:
        print_markdown_table(report)
    else:
        print_summary(report)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved full JSON report to: {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
