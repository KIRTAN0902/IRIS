#!/usr/bin/env python
"""Idempotent CLI to reconcile iris.db into the Phase 7 Two-Layer Identity & Concept Graph."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.mcp.bridges import reconcile_knowledge_graph  # noqa: E402
from app.mcp.server import _build_session_factory  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile iris.db into Two-Layer Identity & Concept Knowledge Graph (idempotent)."
    )
    parser.add_argument(
        "--db-path",
        type=str,
        default=str(_BACKEND_DIR / "iris.db"),
        help="SQLite DB path (default: backend/iris.db)",
    )
    args = parser.parse_args(argv)

    session_factory = _build_session_factory(args.db_path)
    db = session_factory()
    try:
        summary = reconcile_knowledge_graph(db)
    finally:
        db.close()

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
