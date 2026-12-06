#!/usr/bin/env python
"""CLI to import historical ChatGPT & Gemini Takeout exports into local IRIS Brain."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.mcp.history_importer import (  # noqa: E402
    ImportedSession,
    import_sessions,
    parse_chatgpt_export,
    parse_gemini_export,
)
from app.mcp.server import _build_session_factory  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import historical ChatGPT and/or Gemini Takeout exports into IRIS Brain (SQLite WAL)."
    )
    parser.add_argument("--chatgpt", type=str, default=None, help="Path to ChatGPT conversations.json, split-shard .zip, or export directory")
    parser.add_argument("--gemini", type=str, default=None, help="Path to Gemini MyActivity.json, MyActivity.html, or Takeout .zip")
    parser.add_argument("--session-gap-minutes", type=int, default=30, help="Gap (minutes) for clustering Gemini activity into sessions (default: 30)")
    parser.add_argument("--min-chars", type=int, default=120, help="Skip trivial transcripts shorter than N chars (default: 120)")
    parser.add_argument("--include-short", action="store_true", help="Include short 1-line exchanges")
    parser.add_argument("--since", type=str, default=None, help="Only import sessions on/after YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=None, help="Max number of new sessions to import")
    parser.add_argument("--project-map", type=str, default=None, help="Optional JSON file mapping project slugs to keyword lists")
    parser.add_argument("--dry-run", action="store_true", help="Preview matched existing hubs, new hubs, estimated SUPERSEDES, and counts without writing to SQLite")
    parser.add_argument("--distill", action="store_true", help="Opt-in ontology-first gemini-3.5-flash-lite extraction (scrubs transient secrets off-device only)")
    parser.add_argument("--fingerprint-only", action="store_true", help="Store full graph nodes/edges + SHA-256 fingerprint provenance with a compact raw_content stub instead of raw transcripts")
    parser.add_argument("--db-path", type=str, default=None, help="Optional SQLite DB path override")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.chatgpt and not args.gemini:
        parser.error("Provide at least one of --chatgpt or --gemini.")

    sessions: list[ImportedSession] = []
    if args.chatgpt:
        sessions.extend(parse_chatgpt_export(args.chatgpt))
    if args.gemini:
        sessions.extend(parse_gemini_export(args.gemini, session_gap_minutes=args.session_gap_minutes))

    project_map = None
    if args.project_map:
        project_map = json.loads(Path(args.project_map).read_text(encoding="utf-8"))

    session_factory = _build_session_factory(args.db_path)
    db = session_factory()
    try:
        stats = import_sessions(
            db,
            sessions,
            min_chars=args.min_chars,
            include_short=args.include_short,
            since=args.since,
            limit=args.limit,
            project_map=project_map,
            dry_run=args.dry_run,
            distill=args.distill,
            distill_delay_seconds=0.25 if args.distill else 0.0,
            fingerprint_only=args.fingerprint_only,
        )
    finally:
        db.close()

    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
