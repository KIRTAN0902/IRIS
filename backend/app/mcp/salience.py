"""Usage-Weighted Salience & Provenance Confidence for IRIS Brain (Pass B).

Uses a zero-risk companion SQLite table ``kb_node_salience`` so existing
``kb_nodes`` columns, ORM mappings, and FTS5 triggers remain untouched.
All write paths fail silently on read-only or locked SQLite connections.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.utils.datetime import utcnow

SALIENCE_MIN_BOOST = 0.85
SALIENCE_MAX_BOOST = 1.25
SALIENCE_DECAY_GRACE_DAYS = 60.0

_CREATE_SALIENCE_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS kb_node_salience (
        node_id TEXT PRIMARY KEY,
        recall_count INTEGER NOT NULL DEFAULT 0,
        last_recalled_at TEXT,
        confidence REAL NOT NULL DEFAULT 1.0
    )
    """
)


def _to_naive_utc(val: datetime | str | None) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        dt = val
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def ensure_salience_table(db: Session) -> bool:
    """Idempotently create ``kb_node_salience``; returns False safely on read-only DBs."""
    try:
        with db.no_autoflush:
            with db.begin_nested():
                db.execute(_CREATE_SALIENCE_TABLE_SQL)
        return True
    except Exception:
        return False


def record_recalls(
    db: Session,
    node_ids: list[str],
    *,
    now: datetime | None = None,
    confidence: float | None = None,
) -> int:
    """Increment ``recall_count`` and update ``last_recalled_at`` for recalled nodes.

    Guarded so read-only SQLite snapshots, locked DBs, or dry-run tools NEVER fail.
    """
    unique_ids = list(dict.fromkeys(str(nid) for nid in (node_ids or []) if nid))
    if not unique_ids:
        return 0

    ts_iso = (now or utcnow()).isoformat()
    was_in_tx = db.in_transaction()
    try:
        if not ensure_salience_table(db):
            return 0
        with db.no_autoflush:
            with db.begin_nested():
                for nid in unique_ids:
                    if confidence is not None:
                        conf_val = max(0.0, min(1.0, float(confidence)))
                        db.execute(
                            text(
                                """
                                INSERT INTO kb_node_salience (node_id, recall_count, last_recalled_at, confidence)
                                VALUES (:nid, 1, :ts, :conf)
                                ON CONFLICT(node_id) DO UPDATE SET
                                    recall_count = recall_count + 1,
                                    last_recalled_at = :ts,
                                    confidence = :conf
                                """
                            ),
                            {"nid": nid, "ts": ts_iso, "conf": conf_val},
                        )
                    else:
                        db.execute(
                            text(
                                """
                                INSERT INTO kb_node_salience (node_id, recall_count, last_recalled_at, confidence)
                                VALUES (:nid, 1, :ts, 1.0)
                                ON CONFLICT(node_id) DO UPDATE SET
                                    recall_count = recall_count + 1,
                                    last_recalled_at = :ts
                                """
                            ),
                            {"nid": nid, "ts": ts_iso},
                        )
        if not was_in_tx:
            db.commit()
        return len(unique_ids)
    except Exception:
        if not was_in_tx:
            try:
                db.rollback()
            except Exception:
                pass
        return 0


def set_node_confidence(
    db: Session,
    node_id: str,
    confidence: float,
) -> bool:
    """Persist provenance confidence for a node without altering recall_count."""
    if not node_id:
        return False
    conf_val = max(0.0, min(1.0, float(confidence)))
    was_in_tx = db.in_transaction()
    try:
        if not ensure_salience_table(db):
            return False
        with db.begin_nested():
            db.execute(
                text(
                    """
                    INSERT INTO kb_node_salience (node_id, recall_count, last_recalled_at, confidence)
                    VALUES (:nid, 0, NULL, :conf)
                    ON CONFLICT(node_id) DO UPDATE SET confidence = :conf
                    """
                ),
                {"nid": node_id, "conf": conf_val},
            )
        if not was_in_tx:
            db.commit()
        return True
    except Exception:
        if not was_in_tx:
            try:
                db.rollback()
            except Exception:
                pass
        return False


def get_salience_map(db: Session, node_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch salience rows for ``node_ids``. Returns ``{}`` cleanly if table does not exist."""
    unique_ids = list(dict.fromkeys(str(nid) for nid in (node_ids or []) if nid))
    if not unique_ids:
        return {}
    try:
        has_table = db.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kb_node_salience'")
        ).fetchone()
        if not has_table:
            return {}
        placeholders = ", ".join(f":id_{i}" for i in range(len(unique_ids)))
        params = {f"id_{i}": nid for i, nid in enumerate(unique_ids)}
        rows = db.execute(
            text(
                f"SELECT node_id, recall_count, last_recalled_at, confidence "
                f"FROM kb_node_salience WHERE node_id IN ({placeholders})"
            ),
            params,
        ).fetchall()
        return {
            str(r[0]): {
                "recall_count": int(r[1] or 0),
                "last_recalled_at": r[2],
                "confidence": float(r[3] if r[3] is not None else 1.0),
            }
            for r in rows
        }
    except Exception:
        return {}


def compute_salience_boost(
    recall_count: int = 0,
    last_recalled_at: datetime | str | None = None,
    confidence: float = 1.0,
    *,
    updated_at: datetime | str | None = None,
    now: datetime | None = None,
) -> float:
    """Compute a strictly bounded salience multiplier in ``[0.85, 1.25]``.

    - Usage lift: ``min(0.20, 0.05 * math.log1p(recall_count))``
    - Recency decay: gently decays unreferenced nodes (>60 days without recall/update)
      down toward ``0.85``, while recently recalled or high-confidence nodes stay in ``1.00-1.25``.
    """
    ref_now = _to_naive_utc(now or utcnow()) or utcnow()
    count = max(0, int(recall_count or 0))
    conf = max(0.0, min(1.0, float(confidence if confidence is not None else 1.0)))

    usage_lift = min(0.20, 0.05 * math.log1p(count))
    conf_adj = (conf - 0.80) * 0.25  # +0.05 at conf=1.0, 0.0 at 0.8, -0.20 at 0.0

    last_ref = _to_naive_utc(last_recalled_at) or _to_naive_utc(updated_at)
    decay = 0.0
    if last_ref is not None:
        age_days = max(0.0, (ref_now - last_ref).total_seconds() / 86400.0)
        if age_days > SALIENCE_DECAY_GRACE_DAYS:
            decay = min(0.15, ((age_days - SALIENCE_DECAY_GRACE_DAYS) / 180.0) * 0.15)

    mult = 1.0 + usage_lift + conf_adj - decay
    return max(SALIENCE_MIN_BOOST, min(SALIENCE_MAX_BOOST, round(mult, 6)))
