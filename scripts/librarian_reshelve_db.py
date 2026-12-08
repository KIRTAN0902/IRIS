"""Safe Emergent-Depth Librarian Preview & Re-Shelving CLI for IRIS Brain.

Usage:
    # 100% read-only preview (default):
    python scripts/librarian_reshelve_db.py --dry-run

    # Verified backup + atomic re-shelving with kb_memory_plans Undo snapshot:
    python scripts/librarian_reshelve_db.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.database import begin_immediate_write
from app.mcp.invariants import assert_graph_invariants, capture_graph_stats
from app.mcp.librarian import (
    LibrarianOrchestrator,
    build_library_catalog,
    compute_graph_depths,
)
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.models.knowledge_brain import KBNode
from app.services.db_backup import DatabaseBackupService

DEFAULT_DB_PATH = BACKEND_DIR / "iris.db"


def _make_session(db_path: Path, *, read_only: bool):
    if read_only:
        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        engine = create_engine(
            "sqlite://",
            creator=lambda: sqlite3.connect(uri, uri=True),
            future=True,
        )
    else:
        engine = create_engine(
            f"sqlite:///{db_path.resolve().as_posix()}",
            connect_args={"check_same_thread": False},
            future=True,
        )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Preview or apply Librarian emergent-depth re-shelving on IRIS Brain."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to SQLite database (default: backend/iris.db)",
    )
    parser.add_argument(
        "--max-direct-leaves",
        type=int,
        default=15,
        help="Maximum direct non-shelf L1 leaves on a hub before flagging (default: 15)",
    )
    parser.add_argument(
        "--plan",
        type=Path,
        default=None,
        help="Optional JSON curation plan mapping hub_key -> {shelf_title: [leaf_keys]} for --apply",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Read-only preview of proposed emergent-depth tree (default)",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Create verified backup, log Undo snapshot, and apply re-shelving atomically",
    )
    args = parser.parse_args()

    apply_mode = bool(args.apply)
    db_path: Path = args.db.resolve()
    if not db_path.is_file():
        print(f"ERROR: Database not found at {db_path}", file=sys.stderr)
        return 1

    engine, db = _make_session(db_path, read_only=not apply_mode)
    try:
        organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        librarian = LibrarianOrchestrator(organizer=organizer)

        depths = compute_graph_depths(db)
        depth_hist = Counter(info["depth"] for info in depths.values())

        print("=" * 72)
        print(f"IRIS LIBRARIAN RE-SHELVING ({'APPLY' if apply_mode else 'DRY-RUN (READ-ONLY)'})")
        print(f"DB: {db_path}")
        print(f"Active/Sleeping Nodes Indexed: {len(depths)} | Depth Histogram: {dict(sorted(depth_hist.items()))}")
        print("=" * 72)
        print("\n[1] CURRENT LIBRARY CATALOG:")
        print(build_library_catalog(db, max_chars=3200))

        sleeping_hubs = (
            db.query(KBNode)
            .filter(KBNode.status == "sleeping")
            .order_by(KBNode.canonical_key.asc())
            .all()
        )
        archived_count = db.query(KBNode).filter(KBNode.status == "archived").count()

        print(f"\n[2] UNTOUCHED LIFECYCLE BOUNDARIES:")
        print(f"  - Sleeping nodes preserved untouched ({len(sleeping_hubs)}): "
              f"{', '.join(n.canonical_key for n in sleeping_hubs[:12]) or 'none'}")
        print(f"  - Archived nodes omitted untouched: {archived_count}")

        crowded = librarian.find_crowded_hubs(db, max_direct_leaves=args.max_direct_leaves)
        print(f"\n[3] CROWDED HUBS (> {args.max_direct_leaves} direct leaves): {len(crowded)}")

        if not crowded:
            print("  No active hubs exceed the leaf threshold. Graph is already balanced.")
            return 0

        if not apply_mode:
            print("\n[4] CROWDED HUB ADVISORY (MANUAL CURATION REQUIRED):")
            for hub, leaf_cnt in crowded:
                plan = librarian.split_shelf(
                    db,
                    hub,
                    max_direct_leaves=args.max_direct_leaves,
                    dry_run=True,
                )
                print(
                    f"\n  Hub: {hub.canonical_key} \"{hub.title}\" "
                    f"(direct_leaves={leaf_cnt}, status={plan.get('status')})"
                )
            print("\nDry-run complete. Provide an explicit --plan JSON with --apply to re-shelve.")
            return 0

        if args.plan is None:
            print(
                "ERROR: Blind offline auto-splitting is disabled. Pass --plan <curation_plan.json> with --apply.",
                file=sys.stderr,
            )
            return 2

        import json as _json

        curation_plan: dict[str, dict[str, list[str]]] = _json.loads(args.plan.read_text(encoding="utf-8"))

        # --apply mode: verified backup first!
        backup_svc = DatabaseBackupService(db_path=db_path)
        backup_res = backup_svc.create_backup(tag="pre_librarian")
        print(f"\n[4] VERIFIED PRE-LIBRARIAN BACKUP: {backup_res.get('backup_path')}")

        undo_tokens: list[str] = []
        total_shelves = 0
        total_leaves = 0
        total_xlinks = 0
        with begin_immediate_write(db):
            before_stats = capture_graph_stats(db)
            for hub, _cnt in crowded:
                hub_groups = curation_plan.get(hub.canonical_key)
                if not hub_groups:
                    continue
                res = librarian.split_shelf(
                    db,
                    hub,
                    max_direct_leaves=args.max_direct_leaves,
                    shelf_groups=hub_groups,
                    dry_run=False,
                    source_client="librarian_reshelve_cli",
                )
                if res.get("applied"):
                    if res.get("undo_token"):
                        undo_tokens.append(res["undo_token"])
                    total_shelves += len(res.get("shelves_created") or [])
                    total_leaves += int(res.get("leaves_moved", 0))
                    total_xlinks += int(res.get("cross_links_moved", 0))
            assert_graph_invariants(db, before_stats)

        # Post-apply integrity check
        post_depths = compute_graph_depths(db)
        post_hist = Counter(info["depth"] for info in post_depths.values())
        fts_count = db.execute(text("SELECT COUNT(*) FROM kb_nodes_fts")).scalar()
        node_count = db.query(KBNode).count()

        print("\n[5] POST-APPLY SUMMARY:")
        print(f"  - Shelves created: {total_shelves}")
        print(f"  - Leaves re-parented: {total_leaves}")
        print(f"  - Tech/Concept cross-links moved: {total_xlinks}")
        print(f"  - Undo tokens (kb_memory_plans): {', '.join(undo_tokens) or 'none'}")
        print(f"  - Post-apply Depth Histogram: {dict(sorted(post_hist.items()))}")
        print(f"  - FTS5 Parity: {fts_count}/{node_count}")
        return 0
    finally:
        db.close()
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
