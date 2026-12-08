#!/usr/bin/env python3
"""IRIS Maintenance CLI Wrapper (Wave 3A & 3B).

Subcommands:
  backup                            Create a WAL-safe verified online backup of iris.db
  consolidate --dry-run | --apply   Run SleepTimeConsolidator maintenance passes
  briefing --kind morning|evening   Generate a screen-safe daily briefing
  health [--window-hours 24]        Print telemetry, backup & DB integrity summary
  intake <url> [--note ...]         Ingest a GitHub/article/YouTube/Instagram link into Brain v2
  reminders [--upcoming | --add ..] List upcoming reminders or add a new reminder
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402, F401
from app.mcp.consolidator import SleepTimeConsolidator  # noqa: E402
from app.services.content_intake import ContentIntakeService  # noqa: E402
from app.services.db_backup import DEFAULT_DB_PATH, DatabaseBackupService  # noqa: E402
from app.services.proactive_briefing import ProactiveBriefingService  # noqa: E402
from app.services.reminders import ReminderService  # noqa: E402
from app.services.telemetry import TelemetryService  # noqa: E402


def _open_session(db_path: Path):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        echo=False,
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return eng, sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="IRIS Brain maintenance & health CLI.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="Target SQLite DB path.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="Create a verified online SQLite backup.")
    p_bak.add_argument("--tag", default="manual", help="Backup tag (default: manual).")

    p_con = sub.add_parser("consolidate", help="Run SleepTimeConsolidator passes.")
    mode = p_con.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Read-only preview (default).")
    mode.add_argument("--apply", action="store_true", default=False, help="Apply consolidation & self-heal.")

    p_brf = sub.add_parser("briefing", help="Generate morning or evening proactive briefing.")
    p_brf.add_argument("--kind", choices=["morning", "evening"], default="morning")

    p_hlt = sub.add_parser("health", help="Print telemetry and subsystem health summary.")
    p_hlt.add_argument("--window-hours", type=int, default=24)

    p_int = sub.add_parser("intake", help="Ingest a GitHub, article, YouTube, or Instagram link into Brain v2.")
    p_int.add_argument("url", help="Public URL to ingest.")
    p_int.add_argument("--note", default="", help="Optional user note or caption.")
    p_int.add_argument("--project", default=None, help="Optional project slug to anchor knowledge under.")
    p_int.add_argument(
        "--source-type",
        choices=["auto", "github", "article", "docs", "youtube", "instagram"],
        default="auto",
    )
    p_int.add_argument("--dry-run", action="store_true", default=False, help="Preview extraction without writing.")

    p_rem = sub.add_parser("reminders", help="List upcoming reminders or add a new timezone-aware reminder.")
    p_rem.add_argument("--upcoming", action="store_true", default=False, help="List pending/upcoming reminders.")
    p_rem.add_argument("--add", default=None, help="Title of a new reminder to create.")
    p_rem.add_argument("--in-minutes", type=int, default=None, help="Relative due offset in minutes.")
    p_rem.add_argument("--due-at", default=None, help="ISO timestamp (default Asia/Kolkata if naive).")
    p_rem.add_argument(
        "--recurrence",
        choices=["none", "daily", "weekdays", "weekly"],
        default="none",
    )
    p_rem.add_argument("--notes", default="", help="Optional reminder notes.")
    p_rem.add_argument("--project", default=None, help="Optional project slug.")

    args = parser.parse_args()
    db_path: Path = args.db_path.resolve()

    if args.cmd == "backup":
        svc = DatabaseBackupService(db_path=db_path)
        res = svc.create_backup(tag=args.tag)
        print(json.dumps(res, indent=2))
        return 0

    eng, SM = _open_session(db_path)
    try:
        with SM() as db:
            if args.cmd == "consolidate":
                res = SleepTimeConsolidator().run(db, dry_run=not bool(args.apply))
            elif args.cmd == "briefing":
                res = ProactiveBriefingService().generate_briefing(db, kind=args.kind)
            elif args.cmd == "health":
                res = TelemetryService().get_summary(db, window_hours=args.window_hours, db_path=db_path)
            elif args.cmd == "intake":
                res = asyncio.run(
                    ContentIntakeService().ingest_url(
                        db,
                        args.url,
                        note=args.note,
                        project=args.project,
                        source_type=args.source_type,
                        dry_run=bool(args.dry_run),
                    )
                )
            elif args.cmd == "reminders":
                rem_svc = ReminderService()
                if args.add:
                    res = rem_svc.create_reminder(
                        db,
                        title=args.add,
                        due_at=args.due_at,
                        in_minutes=args.in_minutes if args.in_minutes is not None else (None if args.due_at else 30),
                        notes=args.notes,
                        recurrence=args.recurrence,
                        project_slug=args.project,
                    )
                else:
                    items = rem_svc.list_reminders(db)
                    res = {"reminders": items, "count": len(items)}
            else:
                return 2
        print(json.dumps(res, indent=2))
        return 0
    finally:
        eng.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
