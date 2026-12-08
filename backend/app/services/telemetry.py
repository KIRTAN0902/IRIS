"""Per-Turn Observability & Subsystem Health Telemetry stored in SQLite.

Zero-external-infra self-diagnostics with 30-day rolling retention. Never stores
raw user prompts, secret values, or raw tool outputs—only safe structured metrics.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.mcp.consolidator import SleepTimeConsolidator
from app.mcp.policy import ContextPolicyEngine
from app.services.db_backup import DEFAULT_DB_PATH, DatabaseBackupService
from app.utils.datetime import utcnow

_CREATE_TELEMETRY_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS iris_telemetry_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        name TEXT NOT NULL,
        latency_ms REAL NOT NULL,
        success INTEGER NOT NULL,
        tokens_in INTEGER,
        tokens_out INTEGER,
        tool_schema_count INTEGER,
        meta_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """
)

_SAFE_META_KEYS: frozenset[str] = frozenset({
    "intent",
    "tool_name",
    "error_type",
    "source",
    "count",
    "nodes_returned",
    "withheld_secrets",
    "vector_backend",
    "tag",
    "dry_run",
    "orphans_archived",
    "fts_repaired",
    "mode",
    "tpm_used",
    "vad_to_audio_end_ms",
    "audio_end_to_first_audio_ms",
    "tool_call_ms",
})

_RETENTION_DAYS = 30
_INITIALIZED_BINDS: set[int] = set()


def _table_exists(db: Session, name: str) -> bool:
    return (
        db.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"), {"n": name}).fetchone()
        is not None
    )


def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
    return round(s[idx], 2)


class TelemetryService:
    """Safe, non-blocking SQLite telemetry recorder & health rollup."""

    def __init__(self, policy: ContextPolicyEngine | None = None) -> None:
        self.policy = policy or ContextPolicyEngine()
        self._write_count = 0

    def _sanitize_meta(self, meta: dict[str, Any] | None) -> dict[str, Any]:
        if not meta:
            return {}
        clean: dict[str, Any] = {}
        for k, v in meta.items():
            if k not in _SAFE_META_KEYS:
                continue
            if isinstance(v, str):
                scrubbed, _ = self.policy.scrub_outbound_payload(v[:120])
                clean[k] = str(scrubbed)
            elif isinstance(v, (int, float, bool)) or v is None:
                clean[k] = v
        return clean

    def record_event(
        self,
        db: Session,
        *,
        event_type: str,
        name: str,
        latency_ms: float,
        success: bool = True,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        tool_schema_count: int | None = None,
        meta: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Fire-and-forget safe telemetry insert; never raises into callers."""
        try:
            ts = now or utcnow()
            safe_name, _ = self.policy.scrub_outbound_payload((name or "unknown")[:100])
            safe_meta = self._sanitize_meta(meta)
            cutoff = (ts - timedelta(days=_RETENTION_DAYS)).isoformat()
            params = {
                "et": (event_type or "unknown")[:40],
                "nm": str(safe_name),
                "lat": round(max(0.0, float(latency_ms)), 2),
                "ok": 1 if success else 0,
                "ti": int(tokens_in) if tokens_in is not None else None,
                "to": int(tokens_out) if tokens_out is not None else None,
                "tsc": int(tool_schema_count) if tool_schema_count is not None else None,
                "mj": json.dumps(safe_meta),
                "ts": ts.isoformat(),
            }
            insert_sql = text(
                """
                INSERT INTO iris_telemetry_events
                    (event_type, name, latency_ms, success, tokens_in, tokens_out,
                     tool_schema_count, meta_json, created_at)
                VALUES (:et, :nm, :lat, :ok, :ti, :to, :tsc, :mj, :ts)
                """
            )
            bind_key = id(db.get_bind())
            needs_ddl = bind_key not in _INITIALIZED_BINDS
            if db.in_transaction():
                with db.begin_nested():
                    if needs_ddl:
                        db.execute(_CREATE_TELEMETRY_TABLE_SQL)
                        _INITIALIZED_BINDS.add(bind_key)
                    db.execute(insert_sql, params)
            else:
                with begin_immediate_write(db):
                    if needs_ddl:
                        db.execute(_CREATE_TELEMETRY_TABLE_SQL)
                        _INITIALIZED_BINDS.add(bind_key)
                    db.execute(insert_sql, params)
                    # Rolling 30-day retention cleanup (periodic so hot-path inserts stay sub-ms)
                    self._write_count += 1
                    if self._write_count % 50 == 1:
                        db.execute(text("DELETE FROM iris_telemetry_events WHERE created_at < :cut"), {"cut": cutoff})
            return True
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            return False

    def get_summary(
        self,
        db: Session,
        *,
        window_hours: int = 24,
        db_path: str | Path | None = None,
        backup_service: DatabaseBackupService | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute p50/p95 latencies, tool success rates, DB size, backup & consolidation health."""
        ts = now or utcnow()
        since_iso = (ts - timedelta(hours=max(1, int(window_hours)))).isoformat()

        chat_latencies: list[float] = []
        voice_latencies: list[float] = []
        voice_vad_ms: list[float] = []
        voice_ttfa_ms: list[float] = []
        voice_tool_ms: list[float] = []
        schema_counts: list[int] = []
        intent_latencies: dict[str, list[float]] = defaultdict(list)
        tool_total = 0
        tool_ok = 0
        failing_tools: Counter[str] = Counter()
        total_events = 0

        if _table_exists(db, "iris_telemetry_events"):
            rows = db.execute(
                text(
                    "SELECT event_type, name, latency_ms, success, tool_schema_count, meta_json "
                    "FROM iris_telemetry_events WHERE created_at >= :since"
                ),
                {"since": since_iso},
            ).fetchall()
            total_events = len(rows)
            for et, nm, lat, ok, tsc, mj in rows:
                lat_f = float(lat or 0.0)
                if et == "chat_turn":
                    chat_latencies.append(lat_f)
                    if tsc is not None:
                        schema_counts.append(int(tsc))
                elif et == "voice_turn":
                    voice_latencies.append(lat_f)
                    try:
                        meta = json.loads(mj) if mj else {}
                    except Exception:
                        meta = {}
                    if isinstance(meta, dict):
                        vad_val = meta.get("vad_to_audio_end_ms")
                        if isinstance(vad_val, (int, float)):
                            voice_vad_ms.append(float(vad_val))
                        ttfa_val = meta.get("audio_end_to_first_audio_ms")
                        if isinstance(ttfa_val, (int, float)):
                            voice_ttfa_ms.append(float(ttfa_val))
                        else:
                            voice_ttfa_ms.append(lat_f)
                        tc_val = meta.get("tool_call_ms")
                        if isinstance(tc_val, (int, float)):
                            voice_tool_ms.append(float(tc_val))
                elif et == "gateway_query":
                    intent_latencies[str(nm)].append(lat_f)
                elif et == "tool_call":
                    tool_total += 1
                    if int(ok or 0) == 1:
                        tool_ok += 1
                    else:
                        failing_tools[str(nm)] += 1

        target_db = Path(db_path).resolve() if db_path else DEFAULT_DB_PATH.resolve()
        db_size_bytes = target_db.stat().st_size if target_db.is_file() else 0

        b_svc = backup_service or DatabaseBackupService(db_path=target_db)
        backups = b_svc.list_backups(verify=False)
        latest_backup = backups[0] if backups else None

        consolidator = SleepTimeConsolidator()
        latest_consolidation = consolidator.get_latest_run(db)
        open_alerts = consolidator.list_alerts(db, status="open", limit=50)

        return {
            "window_hours": int(window_hours),
            "total_events": total_events,
            "chat_turns": {
                "count": len(chat_latencies),
                "p50_ms": _percentile(chat_latencies, 50),
                "p95_ms": _percentile(chat_latencies, 95),
                "avg_tool_schemas": round(sum(schema_counts) / len(schema_counts), 1) if schema_counts else 0.0,
            },
            "voice_turns": {
                "count": len(voice_latencies),
                "p50_ms": _percentile(voice_latencies, 50),
                "p95_ms": _percentile(voice_latencies, 95),
                "vad_to_audio_end_p50_ms": _percentile(voice_vad_ms, 50),
                "audio_end_to_first_audio_p50_ms": _percentile(voice_ttfa_ms, 50),
                "audio_end_to_first_audio_p95_ms": _percentile(voice_ttfa_ms, 95),
                "tool_call_p50_ms": _percentile(voice_tool_ms, 50),
                "tool_call_p95_ms": _percentile(voice_tool_ms, 95),
            },
            "gateway_intents": {
                intent: {
                    "count": len(lats),
                    "p50_ms": _percentile(lats, 50),
                    "p95_ms": _percentile(lats, 95),
                }
                for intent, lats in sorted(intent_latencies.items())
            },
            "tool_calls": {
                "total": tool_total,
                "success_rate": round(tool_ok / tool_total, 4) if tool_total else 1.0,
                "top_failing": [{"tool": k, "failures": v} for k, v in failing_tools.most_common(5)],
            },
            "database": {
                "size_bytes": db_size_bytes,
                "latest_backup": latest_backup,
                "backup_count": len(backups),
            },
            "maintenance": {
                "latest_consolidation": latest_consolidation,
                "open_alerts_count": len(open_alerts),
            },
        }


default_telemetry_service = TelemetryService()
