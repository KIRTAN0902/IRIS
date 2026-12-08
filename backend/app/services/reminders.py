"""Proactive Reminder & Calendar Trigger Engine (Wave 3B).

Timezone-aware (Asia/Kolkata default) reminder storage, recurrence rollover,
recurring_schedules & optional SSRF-checked .ics calendar evaluation, and
idempotent notification emission into Wave 3A's ``iris_proactive_notifications``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.core.logging import get_logger
from app.mcp.policy import ContextPolicyEngine
from app.services.proactive_briefing import _CREATE_NOTIF_TABLE_SQL, _table_exists
from app.services.web_research import (
    MAX_REDIRECTS,
    MAX_RESPONSE_BYTES,
    MAX_TIMEOUT_SECONDS,
    SSRFError,
    WebResearchService,
    validate_public_url,
)
from app.utils.datetime import utcnow

logger = get_logger("iris.reminders")

DEFAULT_TIMEZONE = "Asia/Kolkata"
_IST_FIXED = timezone(timedelta(hours=5, minutes=30))
VALID_RECURRENCES: frozenset[str] = frozenset({"none", "daily", "weekdays", "weekly"})
VALID_STATUSES: frozenset[str] = frozenset({"pending", "fired", "snoozed", "completed", "cancelled"})

_CREATE_REMINDERS_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS iris_reminders (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        due_at TEXT NOT NULL,
        timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
        recurrence TEXT NOT NULL DEFAULT 'none',
        project_slug TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        fired_at TEXT,
        created_at TEXT NOT NULL
    )
    """
)

_WEEKDAY_ABBRS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _resolve_tz(tz_name: str | None):
    """Resolve an IANA timezone name with safe IST fallback when tzdata is absent."""
    name = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    if name.upper() in ("IST", "ASIA/KOLKATA", "ASIA/CALCUTTA"):
        try:
            return ZoneInfo("Asia/Kolkata")
        except Exception:
            return _IST_FIXED
    if name.upper() in ("UTC", "Z", "ETC/UTC"):
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:
        return _IST_FIXED


def _ensure_utc(dt: datetime | None) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    if dt is None:
        dt = utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_due_timestamp(
    due_at: str | None = None,
    *,
    in_minutes: int | None = None,
    tz_name: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> datetime:
    """Parse an ISO timestamp or relative ``in_minutes`` offset into timezone-aware UTC."""
    base_utc = _ensure_utc(now)
    if in_minutes is not None:
        return base_utc + timedelta(minutes=int(in_minutes))

    raw = (due_at or "").strip()
    if not raw:
        raise ValueError("Either 'due_at' (ISO timestamp) or 'in_minutes' must be provided.")

    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_resolve_tz(tz_name))
    return parsed.astimezone(timezone.utc)


def compute_next_recurrence(
    current_due_utc: datetime,
    recurrence: str,
    *,
    tz_name: str = DEFAULT_TIMEZONE,
    reference_utc: datetime | None = None,
) -> datetime:
    """Advance a recurring reminder cleanly in its local timezone past ``reference_utc``."""
    rec = (recurrence or "none").strip().lower()
    if rec == "none":
        return current_due_utc

    tz = _resolve_tz(tz_name)
    ref = _ensure_utc(reference_utc) if reference_utc is not None else current_due_utc
    local_dt = _ensure_utc(current_due_utc).astimezone(tz)

    def _step(dt_local: datetime) -> datetime:
        if rec == "daily":
            return dt_local + timedelta(days=1)
        if rec == "weekly":
            return dt_local + timedelta(days=7)
        if rec == "weekdays":
            nxt = dt_local + timedelta(days=1)
            while nxt.weekday() >= 5:  # Skip Saturday (5) & Sunday (6)
                nxt += timedelta(days=1)
            return nxt
        return dt_local

    nxt_local = _step(local_dt)
    guard = 0
    while nxt_local.astimezone(timezone.utc) <= ref and guard < 400:
        nxt_local = _step(nxt_local)
        guard += 1
    return nxt_local.astimezone(timezone.utc)


def _parse_ics_datetime(raw_val: str, tzid: str | None = None) -> datetime | None:
    """Parse RFC 5545 DTSTART/DTEND values (UTC, TZID-local, or floating) into UTC."""
    val = (raw_val or "").strip()
    if not val:
        return None
    try:
        if val.endswith("Z") and len(val) == 16:
            return datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if "T" in val and len(val) >= 15:
            dt = datetime.strptime(val[:15], "%Y%m%dT%H%M%S")
            tz = _resolve_tz(tzid or DEFAULT_TIMEZONE)
            return dt.replace(tzinfo=tz).astimezone(timezone.utc)
        if len(val) == 8 and val.isdigit():
            dt = datetime.strptime(val, "%Y%m%d")
            tz = _resolve_tz(tzid or DEFAULT_TIMEZONE)
            return dt.replace(tzinfo=tz).astimezone(timezone.utc)
    except ValueError:
        return None
    return None


def parse_ics_events(ics_text: str) -> list[dict[str, Any]]:
    """Parse lightweight VEVENT blocks from an .ics calendar feed (zero external deps)."""
    if not (ics_text or "").strip():
        return []
    # Unfold RFC 5545 continuation lines (CRLF/LF followed by single space/tab)
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text)
    events: list[dict[str, Any]] = []
    in_event = False
    cur: dict[str, Any] = {}

    for line in unfolded.splitlines():
        s = line.strip()
        if s == "BEGIN:VEVENT":
            in_event = True
            cur = {}
            continue
        if s == "END:VEVENT":
            if in_event and cur.get("start_utc") is not None:
                events.append(cur)
            in_event = False
            cur = {}
            continue
        if not in_event or ":" not in s:
            continue

        key_part, val = s.split(":", 1)
        parts = key_part.split(";")
        prop = parts[0].upper()
        tzid = None
        for p in parts[1:]:
            if p.upper().startswith("TZID="):
                tzid = p.split("=", 1)[1].strip()

        if prop == "UID":
            cur["uid"] = val.strip()
        elif prop == "SUMMARY":
            cur["title"] = val.strip().replace("\\,", ",").replace("\\n", " ")
        elif prop == "LOCATION":
            cur["location"] = val.strip().replace("\\,", ",")
        elif prop == "DTSTART":
            cur["start_utc"] = _parse_ics_datetime(val, tzid=tzid)
        elif prop == "DTEND":
            cur["end_utc"] = _parse_ics_datetime(val, tzid=tzid)

    return events


def _fetch_ics_sync_safe(url: str) -> str | None:
    """SSRF-safe synchronous .ics fetch (used only inside sync daemon worker threads)."""
    try:
        current = validate_public_url(url)
    except SSRFError as exc:
        logger.warning("ics_url_ssrf_blocked error=%s", exc)
        return None

    try:
        with httpx.Client(
            timeout=httpx.Timeout(MAX_TIMEOUT_SECONDS),
            follow_redirects=False,
            headers={"User-Agent": "IRIS-Calendar/1.0"},
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                with client.stream("GET", current) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            return None
                        current = validate_public_url(urljoin(current, loc.strip()))
                        continue
                    if resp.status_code != 200:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        remaining = MAX_RESPONSE_BYTES - total
                        if remaining <= 0:
                            break
                        chunks.append(chunk[:remaining])
                        total += min(len(chunk), remaining)
                    return b"".join(chunks).decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        logger.warning("ics_fetch_failed error=%s", type(exc).__name__)
    return None


def _row_to_reminder(row: Any) -> dict[str, Any]:
    due_raw = str(row[3])
    tz_name = str(row[4] or DEFAULT_TIMEZONE)
    due_local = due_raw
    try:
        dt_utc = datetime.fromisoformat(due_raw)
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        due_local = dt_utc.astimezone(_resolve_tz(tz_name)).isoformat()
    except Exception:
        pass
    return {
        "id": row[0],
        "title": row[1],
        "notes": row[2] or "",
        "due_at": due_raw,
        "due_at_local": due_local,
        "timezone": tz_name,
        "recurrence": row[5] or "none",
        "project_slug": row[6],
        "status": row[7],
        "fired_at": row[8],
        "created_at": row[9],
    }


class ReminderService:
    """Timezone-aware reminder & calendar trigger engine integrated with Wave 3A notifications."""

    def __init__(self, policy: ContextPolicyEngine | None = None) -> None:
        self.policy = policy or ContextPolicyEngine()

    def ensure_table(self, db: Session) -> None:
        if not _table_exists(db, "iris_reminders"):
            with begin_immediate_write(db):
                db.execute(_CREATE_REMINDERS_TABLE_SQL)

    def create_reminder(
        self,
        db: Session,
        *,
        title: str,
        due_at: str | None = None,
        in_minutes: int | None = None,
        notes: str = "",
        timezone_name: str = DEFAULT_TIMEZONE,
        recurrence: str = "none",
        project_slug: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Reminder title must not be empty.")
        rec = (recurrence or "none").strip().lower()
        if rec not in VALID_RECURRENCES:
            raise ValueError(f"Invalid recurrence '{recurrence}'. Must be one of: {sorted(VALID_RECURRENCES)}")

        tz_clean = (timezone_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
        due_utc = parse_due_timestamp(due_at, in_minutes=in_minutes, tz_name=tz_clean, now=now)
        now_utc = _ensure_utc(now)
        rem_id = f"rem_{uuid4().hex[:12]}"

        with begin_immediate_write(db):
            db.execute(_CREATE_REMINDERS_TABLE_SQL)
            db.execute(
                text(
                    """
                    INSERT INTO iris_reminders
                        (id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at)
                    VALUES (:id, :title, :notes, :due_at, :tz, :rec, :proj, 'pending', NULL, :created_at)
                    """
                ),
                {
                    "id": rem_id,
                    "title": clean_title[:240],
                    "notes": (notes or "").strip()[:1000],
                    "due_at": due_utc.isoformat(),
                    "tz": tz_clean,
                    "rec": rec,
                    "proj": (project_slug or "").strip() or None,
                    "created_at": now_utc.isoformat(),
                },
            )
            row = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE id = :id"
                ),
                {"id": rem_id},
            ).fetchone()
        return _row_to_reminder(row)

    def list_reminders(
        self,
        db: Session,
        *,
        status: str | None = None,
        include_completed: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not _table_exists(db, "iris_reminders"):
            return []
        cap = max(1, min(int(limit or 50), 200))
        if status and status != "all":
            rows = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE status = :st ORDER BY due_at ASC LIMIT :lim"
                ),
                {"st": status, "lim": cap},
            ).fetchall()
        elif include_completed:
            rows = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders ORDER BY due_at ASC LIMIT :lim"
                ),
                {"lim": cap},
            ).fetchall()
        else:
            rows = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE status IN ('pending', 'snoozed', 'fired') "
                    "ORDER BY due_at ASC LIMIT :lim"
                ),
                {"lim": cap},
            ).fetchall()
        return [_row_to_reminder(r) for r in rows]

    def snooze_reminder(
        self,
        db: Session,
        reminder_id: str,
        *,
        minutes: int = 15,
        until: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if not _table_exists(db, "iris_reminders"):
            raise ValueError(f"Reminder '{reminder_id}' not found.")
        row = db.execute(
            text(
                "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                "FROM iris_reminders WHERE id = :id"
            ),
            {"id": reminder_id},
        ).fetchone()
        if row is None:
            raise ValueError(f"Reminder '{reminder_id}' not found.")

        tz_name = str(row[4] or DEFAULT_TIMEZONE)
        new_due = (
            parse_due_timestamp(until, tz_name=tz_name, now=now)
            if until
            else _ensure_utc(now) + timedelta(minutes=max(1, int(minutes)))
        )

        with begin_immediate_write(db):
            db.execute(
                text(
                    "UPDATE iris_reminders SET due_at = :due, status = 'snoozed' WHERE id = :id"
                ),
                {"due": new_due.isoformat(), "id": reminder_id},
            )
            updated = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE id = :id"
                ),
                {"id": reminder_id},
            ).fetchone()
        return _row_to_reminder(updated)

    def complete_reminder(
        self,
        db: Session,
        reminder_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if not _table_exists(db, "iris_reminders"):
            raise ValueError(f"Reminder '{reminder_id}' not found.")
        row = db.execute(
            text(
                "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                "FROM iris_reminders WHERE id = :id"
            ),
            {"id": reminder_id},
        ).fetchone()
        if row is None:
            raise ValueError(f"Reminder '{reminder_id}' not found.")

        rec = str(row[5] or "none").lower()
        tz_name = str(row[4] or DEFAULT_TIMEZONE)
        now_utc = _ensure_utc(now)

        with begin_immediate_write(db):
            if rec != "none":
                cur_due = datetime.fromisoformat(str(row[3]))
                nxt_due = compute_next_recurrence(cur_due, rec, tz_name=tz_name, reference_utc=now_utc)
                db.execute(
                    text(
                        "UPDATE iris_reminders SET due_at = :due, status = 'pending', fired_at = :fired WHERE id = :id"
                    ),
                    {"due": nxt_due.isoformat(), "fired": now_utc.isoformat(), "id": reminder_id},
                )
            else:
                db.execute(
                    text("UPDATE iris_reminders SET status = 'completed' WHERE id = :id"),
                    {"id": reminder_id},
                )
            updated = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE id = :id"
                ),
                {"id": reminder_id},
            ).fetchone()
        res = _row_to_reminder(updated)
        if rec != "none":
            res["rolled_over"] = True
        return res

    def cancel_reminder(self, db: Session, reminder_id: str) -> dict[str, Any]:
        if not _table_exists(db, "iris_reminders"):
            raise ValueError(f"Reminder '{reminder_id}' not found.")
        with begin_immediate_write(db):
            res = db.execute(
                text("UPDATE iris_reminders SET status = 'cancelled' WHERE id = :id"),
                {"id": reminder_id},
            )
            if res.rowcount == 0:
                raise ValueError(f"Reminder '{reminder_id}' not found.")
            updated = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE id = :id"
                ),
                {"id": reminder_id},
            ).fetchone()
        return _row_to_reminder(updated)

    def _emit_notification_in_tx(
        self,
        db: Session,
        *,
        kind: str,
        dedup_key: str,
        title: str,
        body: str,
        payload: dict[str, Any],
        now_utc: datetime,
    ) -> dict[str, Any] | None:
        """Insert a proactive notification idempotently inside an active write transaction."""
        existing = db.execute(
            text("SELECT id FROM iris_proactive_notifications WHERE dedup_key = :dk"),
            {"dk": dedup_key},
        ).fetchone()
        if existing is not None:
            return None

        safe_title, _ = self.policy.scrub_outbound_payload(title[:180])
        safe_body, _ = self.policy.scrub_outbound_payload(body[:600])
        safe_payload, _ = self.policy.scrub_outbound_payload(payload)
        nid = f"notif_{uuid4().hex[:12]}"
        db.execute(
            text(
                """
                INSERT INTO iris_proactive_notifications
                    (id, kind, dedup_key, title, body, payload_json, status, created_at, acknowledged_at)
                VALUES (:id, :kind, :dk, :title, :body, :pj, 'unread', :ts, NULL)
                """
            ),
            {
                "id": nid,
                "kind": kind,
                "dk": dedup_key,
                "title": str(safe_title),
                "body": str(safe_body),
                "pj": json.dumps(safe_payload, default=str),
                "ts": now_utc.isoformat(),
            },
        )
        return {"id": nid, "kind": kind, "dedup_key": dedup_key, "title": str(safe_title)}

    def evaluate_due_reminders(
        self,
        db: Session,
        *,
        now: datetime | None = None,
        lookahead_minutes: int = 15,
        ics_url: str | None = None,
        ics_content: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate due/upcoming reminders, recurring_schedules, and optional .ics feed.

        Emits idempotent notifications into ``iris_proactive_notifications`` and rolls
        over recurring reminders cleanly.
        """
        now_utc = _ensure_utc(now)
        horizon_utc = now_utc + timedelta(minutes=max(0, int(lookahead_minutes)))
        now_ist = now_utc.astimezone(_resolve_tz(DEFAULT_TIMEZONE))
        today_abbr = _WEEKDAY_ABBRS[now_ist.weekday()]
        today_ist_str = now_ist.strftime("%Y-%m-%d")

        # Optional .ics feed (only fetched when explicitly provided or env configured)
        resolved_ics_text = ics_content
        if resolved_ics_text is None:
            target_ics_url = (ics_url or os.getenv("IRIS_CALENDAR_ICS_URL") or "").strip()
            if target_ics_url:
                resolved_ics_text = _fetch_ics_sync_safe(target_ics_url)

        ics_events = parse_ics_events(resolved_ics_text) if resolved_ics_text else []

        created_notifs: list[dict[str, Any]] = []
        rolled_over_ids: list[str] = []
        fired_ids: list[str] = []

        with begin_immediate_write(db):
            db.execute(_CREATE_REMINDERS_TABLE_SQL)
            db.execute(_CREATE_NOTIF_TABLE_SQL)

            # 1. Pending / snoozed reminders due within lookahead or overdue
            rows = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE status IN ('pending', 'snoozed') ORDER BY due_at ASC"
                )
            ).fetchall()

            for row in rows:
                rem_id = str(row[0])
                title = str(row[1])
                notes = str(row[2] or "")
                due_raw = str(row[3])
                tz_name = str(row[4] or DEFAULT_TIMEZONE)
                rec = str(row[5] or "none").lower()
                proj = row[6]

                try:
                    due_utc = _ensure_utc(datetime.fromisoformat(due_raw))
                except Exception:
                    continue

                if due_utc > horizon_utc:
                    continue

                is_overdue = due_utc <= now_utc
                due_local_str = due_utc.astimezone(_resolve_tz(tz_name)).strftime("%Y-%m-%d %H:%M %Z")
                dedup_key = f"reminder:{rem_id}:{due_utc.isoformat()}"
                prefix = "Due now" if is_overdue else "Upcoming reminder"
                body = f"{prefix} ({due_local_str}): {title}"
                if notes:
                    body += f" — {notes[:200]}"

                emitted = self._emit_notification_in_tx(
                    db,
                    kind="reminder_trigger",
                    dedup_key=dedup_key,
                    title=f"Reminder: {title[:120]}",
                    body=body,
                    payload={
                        "reminder_id": rem_id,
                        "due_at": due_utc.isoformat(),
                        "timezone": tz_name,
                        "recurrence": rec,
                        "project_slug": proj,
                        "overdue": is_overdue,
                    },
                    now_utc=now_utc,
                )
                if emitted is not None:
                    created_notifs.append(emitted)

                if is_overdue:
                    if rec != "none":
                        nxt_due = compute_next_recurrence(
                            due_utc, rec, tz_name=tz_name, reference_utc=now_utc
                        )
                        db.execute(
                            text(
                                "UPDATE iris_reminders SET due_at = :due, status = 'pending', fired_at = :fired "
                                "WHERE id = :id"
                            ),
                            {"due": nxt_due.isoformat(), "fired": now_utc.isoformat(), "id": rem_id},
                        )
                        rolled_over_ids.append(rem_id)
                    else:
                        db.execute(
                            text(
                                "UPDATE iris_reminders SET status = 'fired', fired_at = :fired WHERE id = :id"
                            ),
                            {"fired": now_utc.isoformat(), "id": rem_id},
                        )
                        fired_ids.append(rem_id)

            # 2. Today's upcoming recurring_schedules blocks
            if _table_exists(db, "recurring_schedules"):
                try:
                    sched_rows = db.execute(
                        text(
                            "SELECT id, name, days_of_week, start_time, end_time "
                            "FROM recurring_schedules WHERE UPPER(status) = 'ACTIVE'"
                        )
                    ).fetchall()
                except Exception:
                    sched_rows = []

                ist_tz = _resolve_tz(DEFAULT_TIMEZONE)
                for srow in sched_rows:
                    sid, sname, days_csv, start_hm, end_hm = srow
                    days = [d.strip()[:3].title() for d in str(days_csv or "").split(",") if d.strip()]
                    if today_abbr not in days:
                        continue
                    try:
                        hh, mm = [int(p) for p in str(start_hm).strip().split(":")[:2]]
                        block_start_local = now_ist.replace(hour=hh, minute=mm, second=0, microsecond=0, tzinfo=ist_tz)
                        block_start_utc = block_start_local.astimezone(timezone.utc)
                    except Exception:
                        continue

                    if now_utc <= block_start_utc <= horizon_utc:
                        dk = f"schedule:{sid}:{today_ist_str}:{start_hm}"
                        emitted = self._emit_notification_in_tx(
                            db,
                            kind="calendar_upcoming",
                            dedup_key=dk,
                            title=f"Upcoming block: {str(sname)[:120]}",
                            body=f"Scheduled block '{sname}' starts at {start_hm}–{end_hm} IST.",
                            payload={
                                "source": "recurring_schedule",
                                "schedule_id": sid,
                                "start_time": str(start_hm),
                                "end_time": str(end_hm),
                            },
                            now_utc=now_utc,
                        )
                        if emitted is not None:
                            created_notifs.append(emitted)

            # 3. Optional .ics calendar events within [now, horizon]
            for ev in ics_events:
                ev_start: datetime = ev["start_utc"]
                if not (now_utc <= ev_start <= horizon_utc):
                    continue
                ev_uid = str(ev.get("uid") or f"ics_{ev_start.isoformat()}")
                ev_title = str(ev.get("title") or "Calendar Event")
                ev_loc = str(ev.get("location") or "")
                dk = f"ics:{ev_uid}:{ev_start.isoformat()}"
                ev_local = ev_start.astimezone(_resolve_tz(DEFAULT_TIMEZONE)).strftime("%H:%M IST")
                body = f"Calendar event '{ev_title}' starts at {ev_local}."
                if ev_loc:
                    body += f" Location: {ev_loc[:120]}"
                emitted = self._emit_notification_in_tx(
                    db,
                    kind="calendar_upcoming",
                    dedup_key=dk,
                    title=f"Calendar: {ev_title[:120]}",
                    body=body,
                    payload={
                        "source": "ics_calendar",
                        "uid": ev_uid,
                        "start_utc": ev_start.isoformat(),
                        "location": ev_loc,
                    },
                    now_utc=now_utc,
                )
                if emitted is not None:
                    created_notifs.append(emitted)

        return {
            "evaluated_at": now_utc.isoformat(),
            "created_count": len(created_notifs),
            "created": created_notifs,
            "fired_ids": fired_ids,
            "rolled_over_ids": rolled_over_ids,
        }

    async def evaluate_due_reminders_async(
        self,
        db: Session,
        *,
        now: datetime | None = None,
        lookahead_minutes: int = 15,
        ics_url: str | None = None,
        web_service: WebResearchService | None = None,
    ) -> dict[str, Any]:
        """Async wrapper that fetches optional .ics via async httpx and offloads DB work."""
        target_ics_url = (ics_url or os.getenv("IRIS_CALENDAR_ICS_URL") or "").strip()
        ics_content: str | None = None
        if target_ics_url:
            svc = web_service or WebResearchService()
            try:
                status, _final, _ctype, body = await svc.fetch_safe(target_ics_url)
                if status == 200:
                    ics_content = body.decode("utf-8", errors="replace")
            except Exception as exc:  # noqa: BLE001
                logger.warning("ics_async_fetch_skipped error=%s", type(exc).__name__)
        return await asyncio.to_thread(
            self.evaluate_due_reminders,
            db,
            now=now,
            lookahead_minutes=lookahead_minutes,
            ics_url="",
            ics_content=ics_content or "",
        )

    def get_today_summary(
        self,
        db: Session,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return today's upcoming reminders & active recurring schedule blocks (IST) for briefings."""
        now_utc = _ensure_utc(now)
        ist_tz = _resolve_tz(DEFAULT_TIMEZONE)
        now_ist = now_utc.astimezone(ist_tz)
        end_of_day_ist = now_ist.replace(hour=23, minute=59, second=59, microsecond=0)
        end_of_day_utc = end_of_day_ist.astimezone(timezone.utc)
        today_abbr = _WEEKDAY_ABBRS[now_ist.weekday()]

        reminders_out: list[dict[str, Any]] = []
        if _table_exists(db, "iris_reminders"):
            rows = db.execute(
                text(
                    "SELECT id, title, notes, due_at, timezone, recurrence, project_slug, status, fired_at, created_at "
                    "FROM iris_reminders WHERE status IN ('pending', 'snoozed') ORDER BY due_at ASC LIMIT 20"
                )
            ).fetchall()
            for r in rows:
                try:
                    dt_utc = _ensure_utc(datetime.fromisoformat(str(r[3])))
                except Exception:
                    continue
                if dt_utc <= end_of_day_utc:
                    item = _row_to_reminder(r)
                    item["due_hhmm"] = dt_utc.astimezone(_resolve_tz(item["timezone"])).strftime("%H:%M")
                    reminders_out.append(item)

        blocks_out: list[dict[str, Any]] = []
        if _table_exists(db, "recurring_schedules"):
            try:
                srows = db.execute(
                    text(
                        "SELECT id, name, days_of_week, start_time, end_time "
                        "FROM recurring_schedules WHERE UPPER(status) = 'ACTIVE' ORDER BY start_time ASC"
                    )
                ).fetchall()
            except Exception:
                srows = []
            for srow in srows:
                sid, sname, days_csv, start_hm, end_hm = srow
                days = [d.strip()[:3].title() for d in str(days_csv or "").split(",") if d.strip()]
                if today_abbr in days:
                    blocks_out.append({
                        "id": sid,
                        "name": str(sname),
                        "start_time": str(start_hm),
                        "end_time": str(end_hm),
                    })

        return {
            "reminders": reminders_out[:8],
            "scheduled_blocks": blocks_out[:8],
        }


default_reminder_service = ReminderService()
