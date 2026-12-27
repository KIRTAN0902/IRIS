"""Lightweight Background Autonomy Daemon for IRIS (Wave 3A).

Runs periodic offline maintenance off the asyncio event loop via ``asyncio.to_thread``:
1. Daily WAL-safe online backup (once per 24h)
2. Nightly / idle sleep-time consolidation (once per 24h)
3. Morning (08:30 IST) & Evening (21:00 IST) proactive briefings + handoff/overdue nudges

Automatically skipped under ``PYTEST_CURRENT_TEST``, ``TESTING=1``, or
``settings.enable_autonomy_daemon = False``.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger
from app.mcp.consolidator import SleepTimeConsolidator
from app.services.db_backup import DatabaseBackupService
from app.services.proactive_briefing import ProactiveBriefingService
from app.services.telemetry import default_telemetry_service
from app.utils.datetime import utcnow

logger = get_logger("iris.autonomy")

_IST = timezone(timedelta(hours=5, minutes=30))


def _is_test_runtime() -> bool:
    return bool(
        "PYTEST_CURRENT_TEST" in os.environ
        or os.getenv("TESTING", "").strip().lower() in ("1", "true", "yes")
    )


def run_autonomy_tick_sync(
    db: Session,
    *,
    backup_service: DatabaseBackupService | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Execute one idempotent maintenance tick synchronously (safe to call in a worker thread)."""
    ts_utc = now_utc or utcnow()
    now_ist = ts_utc.replace(tzinfo=timezone.utc).astimezone(_IST)
    summary: dict[str, Any] = {
        "backup": None,
        "consolidation": None,
        "briefing": None,
        "nudges": None,
        "reminders": None,
    }

    # 1. Daily online backup (at most once per 24h)
    try:
        b_svc = backup_service or DatabaseBackupService(max_auto_backups=settings.autonomy_max_auto_backups)
        if b_svc.db_path.is_file():
            backups = b_svc.list_backups(verify=False)
            need_backup = True
            if backups:
                try:
                    last_dt = datetime.fromisoformat(backups[0]["created_at"])
                    if (datetime.now(timezone.utc) - last_dt) < timedelta(hours=24):
                        need_backup = False
                except Exception:
                    need_backup = True
            if need_backup:
                b_res = b_svc.create_backup(tag="auto")
                summary["backup"] = b_res["filename"]
                default_telemetry_service.record_event(
                    db,
                    event_type="backup",
                    name="auto_backup",
                    latency_ms=0.0,
                    success=True,
                    meta={"tag": "auto"},
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning("autonomy_backup_skipped error=%s", type(exc).__name__)

    # 2. Nightly sleep-time consolidation (at most once per 24h)
    try:
        consolidator = SleepTimeConsolidator()
        latest = consolidator.get_latest_run(db)
        need_consolidate = True
        if latest and latest.get("finished_at"):
            try:
                last_run = datetime.fromisoformat(latest["finished_at"])
                if (ts_utc - last_run) < timedelta(hours=24):
                    need_consolidate = False
            except Exception:
                need_consolidate = True
        if need_consolidate:
            c_res = consolidator.run(db, dry_run=False, now=ts_utc)
            summary["consolidation"] = c_res["run_id"]
            default_telemetry_service.record_event(
                db,
                event_type="consolidation",
                name="sleep_consolidator",
                latency_ms=0.0,
                success=True,
                meta={"dry_run": False},
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("autonomy_consolidation_skipped error=%s", type(exc).__name__)

    # 3. Morning (08:30+ IST) & Evening (21:00+ IST) briefings + nudges (idempotent via dedup_key)
    try:
        brief_svc = ProactiveBriefingService()
        if (now_ist.hour, now_ist.minute) >= (settings.autonomy_morning_hour_ist, 30):
            b_m = brief_svc.generate_briefing(db, kind="morning", now=ts_utc)
            if not b_m.get("deduplicated"):
                summary["briefing"] = b_m["dedup_key"]
        if now_ist.hour >= settings.autonomy_evening_hour_ist:
            b_e = brief_svc.generate_briefing(db, kind="evening", now=ts_utc)
            if not b_e.get("deduplicated"):
                summary["briefing"] = b_e["dedup_key"]
        n_res = brief_svc.evaluate_nudges(db, handoff_hours=6, now=ts_utc)
        summary["nudges"] = n_res["created_count"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("autonomy_briefing_skipped error=%s", type(exc).__name__)

    # 4. Due/upcoming reminders & calendar triggers (Wave 3B, idempotent via dedup_key)
    try:
        from app.services.reminders import ReminderService

        rem_res = ReminderService().evaluate_due_reminders(db, now=ts_utc, lookahead_minutes=15)
        summary["reminders"] = rem_res["created_count"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("autonomy_reminders_skipped error=%s", type(exc).__name__)

    try:
        from app.services.event_bus import emit_state_changed

        changed_domains: list[str] = []
        if summary.get("consolidation"):
            changed_domains.extend(["brain", "memory"])
        if summary.get("briefing"):
            changed_domains.extend(["briefings", "brain"])
        if summary.get("nudges"):
            changed_domains.append("nudges")
        if summary.get("reminders"):
            changed_domains.extend(["reminders", "schedule"])
        if changed_domains:
            emit_state_changed(
                changed_domains,
                source="autonomy",
                summary="Background autonomy maintenance updated IRIS state.",
            )
    except Exception:
        pass

    return summary


async def run_autonomy_daemon(stop_event: asyncio.Event) -> None:
    """Async background loop offloading sync maintenance ticks via asyncio.to_thread."""
    if _is_test_runtime() or not settings.enable_autonomy_daemon:
        return

    from app.core.database import SessionLocal

    poll_s = max(30.0, float(settings.autonomy_poll_seconds))
    logger.info("IRIS Autonomy Daemon started (poll_seconds=%.0f)", poll_s)
    try:
        while not stop_event.is_set():
            def _run_once() -> None:
                with SessionLocal() as db:
                    run_autonomy_tick_sync(db)

            try:
                await asyncio.to_thread(_run_once)
            except Exception as exc:  # noqa: BLE001
                logger.warning("autonomy_tick_failed error=%s", type(exc).__name__)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_s)
            except asyncio.TimeoutError:
                continue
    except asyncio.CancelledError:
        pass
    finally:
        logger.info("IRIS Autonomy Daemon stopped")
