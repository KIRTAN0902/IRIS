"""Native IRIS Fitness v2 Engine.

Provides 100% original, deterministic backend analytics and workout management:
- Curated 187-exercise built-in catalog seeding + typo-forgiving fuzzy search
- 16-muscle canonical taxonomy & 3-mode muscle map (balance, fatigue, strength)
- Estimated 1RM (Epley) + live 3-type PR detection (max_weight, best_e1rm, best_duration_s)
- Deterministic 4-rule progression engine (linear, double_progression, greyskull_lp, added_time)
  with automatic stall detection & -10% deload recommendations
- Smart next-routine picker supporting weekday schedules & A->B->C rotations
- Freeform text/voice workout parser + Hevy/Strong/Generic CSV importer
- 365-day heatmap, streaks, weekly volume, PR leaderboard & body-weight trends
- Selective, graph-invariant-safe Brain v2 milestone sync under Health & Fitness shelves
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, selectinload

from app.core.egress_safety import egress_redact
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.models.user import User
from app.models.workout import (
    FitnessBodyMetric,
    FitnessExercise,
    FitnessRoutine,
    FitnessRoutineExercise,
    FitnessSession,
    FitnessSet,
    ensure_fitness_v2_tables,
)
from app.services.habit_service import today_for
from app.utils.datetime import utcnow

logger = get_logger("iris.services.fitness_engine")

# ---------------------------------------------------------------------------
# Canonical 16-Muscle Taxonomy & Physiological Constants
# ---------------------------------------------------------------------------

CANONICAL_MUSCLES: tuple[str, ...] = (
    "chest",
    "front_delts",
    "side_delts",
    "rear_delts",
    "upper_back",
    "lats",
    "lower_back",
    "biceps",
    "triceps",
    "forearms",
    "abs",
    "obliques",
    "glutes",
    "quads",
    "hamstrings",
    "calves",
)

CANONICAL_MUSCLE_SET: frozenset[str] = frozenset(CANONICAL_MUSCLES)

SMALL_MUSCLES: frozenset[str] = frozenset(
    {
        "biceps",
        "triceps",
        "front_delts",
        "side_delts",
        "rear_delts",
        "forearms",
        "calves",
        "abs",
        "obliques",
    }
)

LARGE_MUSCLES: frozenset[str] = frozenset(
    {
        "chest",
        "upper_back",
        "lats",
        "lower_back",
        "glutes",
        "quads",
        "hamstrings",
    }
)

WEEKLY_SET_TARGETS: dict[str, float] = {
    "chest": 12.0,
    "front_delts": 8.0,
    "side_delts": 10.0,
    "rear_delts": 8.0,
    "upper_back": 12.0,
    "lats": 12.0,
    "lower_back": 8.0,
    "biceps": 10.0,
    "triceps": 10.0,
    "forearms": 6.0,
    "abs": 10.0,
    "obliques": 8.0,
    "glutes": 12.0,
    "quads": 12.0,
    "hamstrings": 10.0,
    "calves": 8.0,
}

VALID_EXERCISE_KINDS: frozenset[str] = frozenset({"strength", "timed", "cardio", "mobility"})
VALID_SET_TYPES: frozenset[str] = frozenset({"warmup", "working", "superset", "dropset", "rest_pause"})
VALID_PROGRESSION_RULES: frozenset[str] = frozenset({"linear", "double_progression", "greyskull_lp", "added_time"})

CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "exercise_catalog.json"
_CATALOG_CACHE: list[dict[str, Any]] | None = None

_LB_TO_KG = 0.45359237
_MILE_TO_KM = 1.609344


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _slugify(value: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return clean[:110] or "custom-exercise"


def _round_half_kg(val: float) -> float:
    return round(val * 2.0) / 2.0


def _to_naive_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow().replace(tzinfo=None)
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _load_catalog_json() -> list[dict[str, Any]]:
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        raw = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        _CATALOG_CACHE = list(raw) if isinstance(raw, list) else []
    return _CATALOG_CACHE


def _default_increment_kg(equipment: str | None) -> float:
    eq = (equipment or "").strip().lower()
    if eq == "barbell":
        return 2.5
    if eq == "dumbbell":
        return 2.0
    if eq == "bodyweight":
        return 1.0
    return 1.0


def _intensity_multiplier(rpe: float | None, rir: float | None) -> float:
    """Compute intensity multiplier in [0.7, 1.35], defaulting to 1.0."""
    eff_rpe: float | None = None
    if rpe is not None:
        eff_rpe = max(1.0, min(10.0, float(rpe)))
    elif rir is not None:
        eff_rpe = max(1.0, min(10.0, 10.0 - float(rir)))
    if eff_rpe is None:
        return 1.0
    # RPE 5 -> ~0.70, RPE 8 -> 1.00, RPE 10 -> 1.35
    if eff_rpe <= 8.0:
        mult = 0.70 + ((eff_rpe - 5.0) / 3.0) * 0.30
    else:
        mult = 1.00 + ((eff_rpe - 8.0) / 2.0) * 0.35
    return round(max(0.70, min(1.35, mult)), 4)


# ---------------------------------------------------------------------------
# Schema Bootstrap & Catalog Seeding
# ---------------------------------------------------------------------------


def ensure_fitness_ready(db: Session) -> None:
    """Idempotently ensure Fitness v2 tables exist and seed built-in catalog exercises."""
    ensure_fitness_v2_tables(db.get_bind())
    seed_exercise_catalog(db)


def seed_exercise_catalog(db: Session) -> int:
    """Insert any missing built-in exercises from exercise_catalog.json without touching custom rows."""
    catalog = _load_catalog_json()
    if not catalog:
        return 0
    existing_slugs = {row[0] for row in db.query(FitnessExercise.slug).all()}
    missing = [item for item in catalog if item["slug"] not in existing_slugs]
    if not missing:
        return 0
    for item in missing:
        db.add(
            FitnessExercise(
                user_id=None,
                slug=item["slug"],
                name=item["name"],
                aliases_json=json.dumps(item.get("aliases") or []),
                kind=item.get("kind", "strength"),
                equipment=item.get("equipment", "bodyweight"),
                primary_muscles_json=json.dumps(item.get("primary_muscles") or []),
                secondary_muscles_json=json.dumps(item.get("secondary_muscles") or []),
                default_rest_s=int(item.get("default_rest_s") or 60),
                instructions_short=item.get("instructions_short"),
                is_custom=0,
            )
        )
    db.commit()
    return len(missing)


def serialize_exercise(ex: FitnessExercise) -> dict[str, Any]:
    return {
        "id": ex.id,
        "slug": ex.slug,
        "name": ex.name,
        "aliases": _json_loads(ex.aliases_json, []),
        "kind": ex.kind,
        "equipment": ex.equipment,
        "primary_muscles": _json_loads(ex.primary_muscles_json, []),
        "secondary_muscles": _json_loads(ex.secondary_muscles_json, []),
        "default_rest_s": ex.default_rest_s,
        "instructions_short": ex.instructions_short,
        "is_custom": bool(ex.is_custom),
    }


def _score_exercise_match(query: str, ex: FitnessExercise) -> float:
    q = re.sub(r"[^a-z0-9\s]+", " ", (query or "").lower()).strip()
    if not q:
        return 1.0
    name = re.sub(r"[^a-z0-9\s]+", " ", (ex.name or "").lower()).strip()
    slug = (ex.slug or "").lower().replace("-", " ")
    aliases = [re.sub(r"[^a-z0-9\s]+", " ", str(a).lower()).strip() for a in _json_loads(ex.aliases_json, []) if a]
    candidates = [name, slug, *aliases]

    best = 0.0
    q_tokens = set(q.split())
    for cand in candidates:
        if not cand:
            continue
        if q == cand:
            return 1.0
        if cand.startswith(q):
            best = max(best, 0.94)
        elif q in cand:
            best = max(best, 0.88)
        elif cand in q and len(cand) >= 4:
            best = max(best, 0.84)
        c_tokens = set(cand.split())
        if q_tokens and c_tokens:
            overlap = len(q_tokens & c_tokens) / max(len(q_tokens), len(c_tokens))
            if overlap > 0:
                best = max(best, 0.55 + 0.35 * overlap)
            # Token-level typo match (e.g. "incline bench pres" or "dumbl press")
            token_sims = [
                max(SequenceMatcher(None, qt, ct).ratio() for ct in c_tokens)
                for qt in q_tokens
            ]
            avg_tok = sum(token_sims) / len(token_sims)
            if avg_tok >= 0.72:
                best = max(best, 0.50 + 0.42 * avg_tok)
        seq_ratio = SequenceMatcher(None, q, cand).ratio()
        if seq_ratio >= 0.58:
            best = max(best, seq_ratio * 0.90)
    return round(min(1.0, best), 4)


def search_exercises(
    db: Session,
    user: User | None = None,
    *,
    query: str = "",
    muscle: str | None = None,
    kind: str | None = None,
    equipment: str | None = None,
    limit: int = 60,
) -> list[dict[str, Any]]:
    """Search exercises with typo-forgiving fuzzy matching and muscle/kind/equipment filters."""
    ensure_fitness_ready(db)
    q = db.query(FitnessExercise)
    if user is not None:
        q = q.filter((FitnessExercise.is_custom == 0) | (FitnessExercise.user_id == user.id))
    else:
        q = q.filter(FitnessExercise.is_custom == 0)
    if kind:
        q = q.filter(FitnessExercise.kind == kind.strip().lower())
    if equipment:
        q = q.filter(FitnessExercise.equipment == equipment.strip().lower())

    rows = q.all()
    muscle_filter = (muscle or "").strip().lower()
    filtered: list[FitnessExercise] = []
    for ex in rows:
        if muscle_filter:
            prim = _json_loads(ex.primary_muscles_json, [])
            sec = _json_loads(ex.secondary_muscles_json, [])
            if muscle_filter not in prim and muscle_filter not in sec:
                continue
        filtered.append(ex)

    q_clean = (query or "").strip()
    if not q_clean:
        filtered.sort(key=lambda e: (e.is_custom, e.name.lower()))
        return [serialize_exercise(ex) for ex in filtered[: max(1, limit)]]

    scored: list[tuple[float, FitnessExercise]] = []
    for ex in filtered:
        sc = _score_exercise_match(q_clean, ex)
        if sc >= 0.52:
            scored.append((sc, ex))
    scored.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
    out: list[dict[str, Any]] = []
    for sc, ex in scored[: max(1, limit)]:
        item = serialize_exercise(ex)
        item["match_score"] = sc
        out.append(item)
    return out


def match_exercise_best(db: Session, user: User | None, raw_name: str) -> tuple[FitnessExercise | None, float]:
    """Find the best matching FitnessExercise for a freeform exercise name."""
    ensure_fitness_ready(db)
    q = db.query(FitnessExercise)
    if user is not None:
        q = q.filter((FitnessExercise.is_custom == 0) | (FitnessExercise.user_id == user.id))
    else:
        q = q.filter(FitnessExercise.is_custom == 0)
    rows = q.all()
    best_ex: FitnessExercise | None = None
    best_score = 0.0
    for ex in rows:
        sc = _score_exercise_match(raw_name, ex)
        if sc > best_score:
            best_score = sc
            best_ex = ex
    if best_score < 0.68:
        return None, round(best_score, 4)
    return best_ex, round(best_score, 4)


def create_custom_exercise(
    db: Session,
    user: User,
    *,
    name: str,
    slug: str | None = None,
    aliases: list[str] | None = None,
    kind: str = "strength",
    equipment: str = "bodyweight",
    primary_muscles: list[str] | None = None,
    secondary_muscles: list[str] | None = None,
    default_rest_s: int = 60,
    instructions_short: str | None = None,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    clean_kind = (kind or "strength").strip().lower()
    if clean_kind not in VALID_EXERCISE_KINDS:
        raise ValueError(f"Unsupported exercise kind '{kind}'.")
    prim = [m.strip().lower() for m in (primary_muscles or []) if m and m.strip().lower() in CANONICAL_MUSCLE_SET]
    sec = [
        m.strip().lower()
        for m in (secondary_muscles or [])
        if m and m.strip().lower() in CANONICAL_MUSCLE_SET and m.strip().lower() not in prim
    ]
    base_slug = _slugify(slug or name)
    final_slug = base_slug
    idx = 2
    while db.query(FitnessExercise).filter(FitnessExercise.slug == final_slug).first() is not None:
        final_slug = f"{base_slug}-{idx}"
        idx += 1

    ex = FitnessExercise(
        user_id=user.id,
        slug=final_slug,
        name=name.strip(),
        aliases_json=json.dumps([a.strip() for a in (aliases or []) if a and a.strip()]),
        kind=clean_kind,
        equipment=(equipment or "bodyweight").strip().lower(),
        primary_muscles_json=json.dumps(prim),
        secondary_muscles_json=json.dumps(sec),
        default_rest_s=max(10, min(600, int(default_rest_s or 60))),
        instructions_short=(instructions_short or "").strip() or None,
        is_custom=1,
    )
    db.add(ex)
    db.commit()
    db.refresh(ex)
    return serialize_exercise(ex)


# ---------------------------------------------------------------------------
# Estimated 1RM & Live 3-Type PR Detection
# ---------------------------------------------------------------------------


def compute_e1rm(weight_kg: float | None, reps: int | None) -> float:
    """Epley estimated 1RM formula: weight * (1 + reps/30) for reps > 1, else weight."""
    if weight_kg is None or weight_kg <= 0:
        return 0.0
    r = int(reps or 0)
    if r <= 0:
        return 0.0
    if r == 1:
        return round(float(weight_kg), 2)
    return round(float(weight_kg) * (1.0 + r / 30.0), 2)


def _historical_bests_for_exercise(
    db: Session,
    user: User,
    exercise_slug: str,
    *,
    exclude_session_id: int | None = None,
    exclude_set_id: int | None = None,
) -> dict[str, float]:
    q = (
        db.query(FitnessSet)
        .join(FitnessSession, FitnessSet.session_id == FitnessSession.id)
        .filter(
            FitnessSession.user_id == user.id,
            FitnessSession.status == "completed",
            FitnessSet.exercise_slug == exercise_slug,
            FitnessSet.is_completed == 1,
            FitnessSet.set_type != "warmup",
        )
    )
    if exclude_session_id is not None:
        q = q.filter(FitnessSession.id != exclude_session_id)
    if exclude_set_id is not None:
        q = q.filter(FitnessSet.id != exclude_set_id)

    max_weight = 0.0
    best_e1rm = 0.0
    best_duration_s = 0.0
    for s in q.all():
        if s.weight_kg and s.weight_kg > max_weight:
            max_weight = float(s.weight_kg)
        e1rm = compute_e1rm(s.weight_kg, s.reps)
        if e1rm > best_e1rm:
            best_e1rm = e1rm
        if s.duration_s and s.duration_s > best_duration_s:
            best_duration_s = float(s.duration_s)
    return {
        "max_weight": max_weight,
        "best_e1rm": best_e1rm,
        "best_duration_s": best_duration_s,
    }


def detect_set_prs(
    db: Session,
    user: User,
    *,
    exercise_slug: str,
    weight_kg: float | None,
    reps: int | None,
    duration_s: int | None,
    set_type: str = "working",
    exclude_session_id: int | None = None,
    exclude_set_id: int | None = None,
    running_bests: dict[str, float] | None = None,
) -> list[str]:
    """Detect PRs across 3 types: max_weight, best_e1rm, best_duration_s."""
    if (set_type or "working").lower() == "warmup":
        return []
    bests = (
        running_bests
        if running_bests is not None
        else _historical_bests_for_exercise(
            db,
            user,
            exercise_slug,
            exclude_session_id=exclude_session_id,
            exclude_set_id=exclude_set_id,
        )
    )
    prs: list[str] = []
    if weight_kg is not None and weight_kg > 0 and (reps is None or reps > 0):
        if float(weight_kg) > bests["max_weight"]:
            prs.append("max_weight")
            bests["max_weight"] = float(weight_kg)
        e1rm = compute_e1rm(weight_kg, reps)
        if e1rm > bests["best_e1rm"]:
            prs.append("best_e1rm")
            bests["best_e1rm"] = e1rm
    if duration_s is not None and duration_s > 0:
        if float(duration_s) > bests["best_duration_s"]:
            prs.append("best_duration_s")
            bests["best_duration_s"] = float(duration_s)
    return prs


# ---------------------------------------------------------------------------
# 3-Mode Muscle Map Engine (Balance, Fatigue, Strength)
# ---------------------------------------------------------------------------


def compute_muscle_map(
    db: Session,
    user: User,
    *,
    window_days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute balance, fatigue, and strength analytics across all 16 canonical muscle groups."""
    ensure_fitness_ready(db)
    ref_now = _to_naive_utc(now)
    win_days = max(1, min(90, int(window_days or 7)))
    recent_cutoff = ref_now - timedelta(days=win_days)
    prev_cutoff = ref_now - timedelta(days=win_days * 2)
    fatigue_cutoff = ref_now - timedelta(hours=168)

    ex_by_slug: dict[str, tuple[list[str], list[str]]] = {}
    for ex in db.query(FitnessExercise).all():
        ex_by_slug[ex.slug] = (
            [m for m in _json_loads(ex.primary_muscles_json, []) if m in CANONICAL_MUSCLE_SET],
            [m for m in _json_loads(ex.secondary_muscles_json, []) if m in CANONICAL_MUSCLE_SET],
        )

    completed_sessions = (
        db.query(FitnessSession)
        .options(selectinload(FitnessSession.sets))
        .filter(
            FitnessSession.user_id == user.id,
            FitnessSession.status == "completed",
        )
        .all()
    )

    eff_sets: dict[str, float] = {m: 0.0 for m in CANONICAL_MUSCLES}
    fatigue_raw: dict[str, float] = {m: 0.0 for m in CANONICAL_MUSCLES}
    last_trained_at: dict[str, datetime | None] = {m: None for m in CANONICAL_MUSCLES}
    best_e1rm_by_muscle: dict[str, float] = {m: 0.0 for m in CANONICAL_MUSCLES}
    recent_vol: dict[str, float] = {m: 0.0 for m in CANONICAL_MUSCLES}
    prev_vol: dict[str, float] = {m: 0.0 for m in CANONICAL_MUSCLES}

    scale_factor = win_days / 7.0

    for sess in completed_sessions:
        sess_ts = _to_naive_utc(sess.ended_at or sess.started_at)
        for s in sess.sets:
            if not s.is_completed or (s.set_type or "working").lower() == "warmup":
                continue
            set_ts = _to_naive_utc(s.completed_at or sess_ts)
            prim, sec = ex_by_slug.get(s.exercise_slug, ([], []))
            if not prim and not sec:
                continue

            intensity = _intensity_multiplier(s.rpe, s.rir)
            vol = float((s.weight_kg or 0.0) * (s.reps or 0))
            e1rm = compute_e1rm(s.weight_kg, s.reps)
            hours_ago = max(0.0, (ref_now - set_ts).total_seconds() / 3600.0)

            for weight_coeff, muscle_list in ((1.0, prim), (0.4, sec)):
                for m in muscle_list:
                    if last_trained_at[m] is None or set_ts > last_trained_at[m]:
                        last_trained_at[m] = set_ts
                    if weight_coeff == 1.0 and e1rm > best_e1rm_by_muscle[m]:
                        best_e1rm_by_muscle[m] = e1rm

                    if set_ts >= recent_cutoff:
                        eff_sets[m] += weight_coeff
                        recent_vol[m] += vol * weight_coeff
                    elif set_ts >= prev_cutoff:
                        prev_vol[m] += vol * weight_coeff

                    if set_ts >= fatigue_cutoff:
                        half_life = 36.0 if m in SMALL_MUSCLES else 54.0
                        decay = math.pow(0.5, hours_ago / half_life)
                        # Normalize so ~6 hard effective sets fresh -> ~1.0 fatigue
                        fatigue_raw[m] += (weight_coeff * intensity * decay) / 6.0

    balance_map: dict[str, dict[str, Any]] = {}
    fatigue_map: dict[str, dict[str, Any]] = {}
    strength_map: dict[str, dict[str, Any]] = {}
    muscles_list: list[dict[str, Any]] = []

    for m in CANONICAL_MUSCLES:
        target = round(WEEKLY_SET_TARGETS[m] * scale_factor, 2)
        actual = round(eff_sets[m], 2)
        bal_score = round(min(1.0, actual / target) if target > 0 else 0.0, 4)
        if actual < target * 0.5:
            bal_status = "undertrained"
        elif actual <= target * 1.35:
            bal_status = "balanced"
        else:
            bal_status = "high_volume"

        fat_score = round(min(1.0, max(0.0, fatigue_raw[m])), 4)
        if fat_score >= 0.65:
            fat_status = "fatigued"
        elif fat_score >= 0.25:
            fat_status = "recovering"
        else:
            fat_status = "fresh"

        lt = last_trained_at[m]
        hours_since = round(max(0.0, (ref_now - lt).total_seconds() / 3600.0), 1) if lt else None
        days_since = round(hours_since / 24.0, 1) if hours_since is not None else None

        rec_v = round(recent_vol[m], 2)
        prv_v = round(prev_vol[m], 2)
        if days_since is None or days_since > max(10.0, win_days * 1.5):
            str_trend = "overdue"
            str_score = 0.15 if days_since is not None else 0.0
        elif rec_v > prv_v * 1.05 and rec_v > 0:
            str_trend = "improving"
            str_score = 0.90
        else:
            str_trend = "maintaining"
            str_score = 0.65 if rec_v > 0 else 0.45

        bal_entry = {
            "score": bal_score,
            "effective_sets": actual,
            "target_sets": target,
            "status": bal_status,
            "undertrained": bal_status == "undertrained",
        }
        fat_entry = {
            "score": fat_score,
            "status": fat_status,
            "half_life_h": 36.0 if m in SMALL_MUSCLES else 54.0,
            "hours_since_last": hours_since,
        }
        str_entry = {
            "score": round(str_score, 4),
            "trend": str_trend,
            "days_since_last_trained": days_since,
            "best_e1rm": round(best_e1rm_by_muscle[m], 2),
            "recent_volume_kg": rec_v,
            "previous_volume_kg": prv_v,
        }

        balance_map[m] = bal_entry
        fatigue_map[m] = fat_entry
        strength_map[m] = str_entry
        muscles_list.append(
            {
                "muscle": m,
                "balance": bal_entry,
                "fatigue": fat_entry,
                "strength": str_entry,
            }
        )

    undertrained_muscles = [m for m in CANONICAL_MUSCLES if balance_map[m]["undertrained"]]
    fatigued_muscles = [m for m in CANONICAL_MUSCLES if fatigue_map[m]["status"] == "fatigued"]

    return {
        "window_days": win_days,
        "generated_at": ref_now.isoformat(),
        "muscles": muscles_list,
        "modes": {
            "balance": balance_map,
            "fatigue": fatigue_map,
            "strength": strength_map,
        },
        "summary": {
            "undertrained_muscles": undertrained_muscles,
            "fatigued_muscles": fatigued_muscles,
        },
    }


# ---------------------------------------------------------------------------
# Routine CRUD & Serialization
# ---------------------------------------------------------------------------


def serialize_routine(db: Session, routine: FitnessRoutine) -> dict[str, Any]:
    ex_slugs = [re_row.exercise_slug for re_row in routine.exercises]
    ex_map = (
        {e.slug: e for e in db.query(FitnessExercise).filter(FitnessExercise.slug.in_(ex_slugs)).all()}
        if ex_slugs
        else {}
    )
    exercises_out = []
    for slot in sorted(routine.exercises, key=lambda x: (x.position, x.id)):
        meta = ex_map.get(slot.exercise_slug)
        exercises_out.append(
            {
                "id": slot.id,
                "exercise_slug": slot.exercise_slug,
                "exercise_name": meta.name if meta else slot.exercise_slug.replace("-", " ").title(),
                "kind": meta.kind if meta else "strength",
                "equipment": meta.equipment if meta else "other",
                "position": slot.position,
                "target_sets": slot.target_sets,
                "target_reps_min": slot.target_reps_min,
                "target_reps_max": slot.target_reps_max,
                "target_duration_s": slot.target_duration_s,
                "rest_seconds": slot.rest_seconds,
                "superset_group": slot.superset_group,
                "progression_override": _json_loads(slot.progression_override_json, None),
            }
        )
    return {
        "id": routine.id,
        "name": routine.name,
        "description": routine.description,
        "schedule_mode": routine.schedule_mode,
        "weekdays": _json_loads(routine.weekdays_json, []),
        "rotation_order": routine.rotation_order,
        "progression_rule": _json_loads(routine.progression_rule_json, {"rule": "double_progression"}),
        "is_active": bool(routine.is_active),
        "exercises": exercises_out,
        "created_at": routine.created_at.isoformat() if routine.created_at else None,
        "updated_at": routine.updated_at.isoformat() if routine.updated_at else None,
    }


def list_routines(db: Session, user: User, *, active_only: bool = False) -> list[dict[str, Any]]:
    ensure_fitness_ready(db)
    q = (
        db.query(FitnessRoutine)
        .options(selectinload(FitnessRoutine.exercises))
        .filter(FitnessRoutine.user_id == user.id)
    )
    if active_only:
        q = q.filter(FitnessRoutine.is_active == 1)
    routines = q.order_by(FitnessRoutine.rotation_order.asc(), FitnessRoutine.id.asc()).all()
    return [serialize_routine(db, r) for r in routines]


def _set_routine_exercises(routine: FitnessRoutine, exercises: list[dict[str, Any]]) -> None:
    routine.exercises.clear()
    for idx, item in enumerate(exercises):
        override = item.get("progression_override")
        routine.exercises.append(
            FitnessRoutineExercise(
                exercise_slug=str(item["exercise_slug"]).strip(),
                position=int(item.get("position", idx)),
                target_sets=max(1, int(item.get("target_sets", 3))),
                target_reps_min=item.get("target_reps_min"),
                target_reps_max=item.get("target_reps_max"),
                target_duration_s=item.get("target_duration_s"),
                rest_seconds=max(10, int(item.get("rest_seconds", 60))),
                superset_group=item.get("superset_group"),
                progression_override_json=json.dumps(override) if override is not None else None,
            )
        )


def create_routine(
    db: Session,
    user: User,
    *,
    name: str,
    description: str | None = None,
    schedule_mode: str = "rotation",
    weekdays: list[int] | None = None,
    rotation_order: int = 0,
    progression_rule: dict[str, Any] | None = None,
    is_active: bool = True,
    exercises: list[dict[str, Any]] | None = None,
    sync_brain: bool = False,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    mode = (schedule_mode or "rotation").strip().lower()
    if mode not in {"weekday", "rotation"}:
        raise ValueError("schedule_mode must be 'weekday' or 'rotation'.")
    clean_days = sorted({int(d) for d in (weekdays or []) if 0 <= int(d) <= 6})
    rule_obj = progression_rule or {"rule": "double_progression"}

    routine = FitnessRoutine(
        user_id=user.id,
        name=name.strip(),
        description=(description or "").strip() or None,
        schedule_mode=mode,
        weekdays_json=json.dumps(clean_days),
        rotation_order=int(rotation_order or 0),
        progression_rule_json=json.dumps(rule_obj),
        is_active=1 if is_active else 0,
    )
    if exercises:
        _set_routine_exercises(routine, exercises)
    db.add(routine)
    db.commit()
    db.refresh(routine)
    out = serialize_routine(db, routine)
    if sync_brain:
        shelf = "yoga" if "yoga" in routine.name.lower() or "mobility" in routine.name.lower() else "gym"
        sync_fitness_milestone_to_brain(
            db,
            title=f"Routine: {routine.name}",
            summary=(
                f"Active {mode} fitness routine '{routine.name}' with {len(out['exercises'])} exercises "
                f"(progression: {rule_obj.get('rule', 'double_progression')})."
            ),
            shelf_kind=shelf,
            canonical_suffix=f"routine-{routine.id}",
        )
    return out


def update_routine(
    db: Session,
    user: User,
    routine_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    schedule_mode: str | None = None,
    weekdays: list[int] | None = None,
    rotation_order: int | None = None,
    progression_rule: dict[str, Any] | None = None,
    is_active: bool | None = None,
    exercises: list[dict[str, Any]] | None = None,
    sync_brain: bool = False,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    routine = (
        db.query(FitnessRoutine)
        .options(selectinload(FitnessRoutine.exercises))
        .filter(FitnessRoutine.id == routine_id, FitnessRoutine.user_id == user.id)
        .first()
    )
    if routine is None:
        raise NotFoundError("Fitness routine not found.")
    if name is not None:
        routine.name = name.strip()
    if description is not None:
        routine.description = description.strip() or None
    if schedule_mode is not None:
        mode = schedule_mode.strip().lower()
        if mode not in {"weekday", "rotation"}:
            raise ValueError("schedule_mode must be 'weekday' or 'rotation'.")
        routine.schedule_mode = mode
    if weekdays is not None:
        clean_days = sorted({int(d) for d in weekdays if 0 <= int(d) <= 6})
        routine.weekdays_json = json.dumps(clean_days)
    if rotation_order is not None:
        routine.rotation_order = int(rotation_order)
    if progression_rule is not None:
        routine.progression_rule_json = json.dumps(progression_rule)
    if is_active is not None:
        routine.is_active = 1 if is_active else 0
    if exercises is not None:
        _set_routine_exercises(routine, exercises)

    db.commit()
    db.refresh(routine)
    out = serialize_routine(db, routine)
    if sync_brain:
        shelf = "yoga" if "yoga" in routine.name.lower() or "mobility" in routine.name.lower() else "gym"
        sync_fitness_milestone_to_brain(
            db,
            title=f"Routine: {routine.name}",
            summary=f"Updated {routine.schedule_mode} fitness routine '{routine.name}' with {len(out['exercises'])} exercises.",
            shelf_kind=shelf,
            canonical_suffix=f"routine-{routine.id}",
        )
    return out


def delete_routine(db: Session, user: User, routine_id: int) -> None:
    ensure_fitness_ready(db)
    routine = (
        db.query(FitnessRoutine)
        .filter(FitnessRoutine.id == routine_id, FitnessRoutine.user_id == user.id)
        .first()
    )
    if routine is None:
        raise NotFoundError("Fitness routine not found.")
    db.delete(routine)
    db.commit()


# ---------------------------------------------------------------------------
# Deterministic Progression Engine & Stall/Deload Detection
# ---------------------------------------------------------------------------


def _exercise_session_history(
    db: Session,
    user: User,
    exercise_slug: str,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return recent completed sessions for ``exercise_slug`` in chronological order (oldest -> newest)."""
    sessions = (
        db.query(FitnessSession)
        .options(selectinload(FitnessSession.sets))
        .filter(
            FitnessSession.user_id == user.id,
            FitnessSession.status == "completed",
        )
        .order_by(FitnessSession.started_at.desc(), FitnessSession.id.desc())
        .all()
    )
    history: list[dict[str, Any]] = []
    for sess in sessions:
        working_sets = [
            s
            for s in sess.sets
            if s.exercise_slug == exercise_slug and s.is_completed and (s.set_type or "working").lower() != "warmup"
        ]
        if not working_sets:
            continue
        working_sets.sort(key=lambda s: (s.set_order, s.id))
        weights = [float(s.weight_kg) for s in working_sets if s.weight_kg is not None]
        reps = [int(s.reps) for s in working_sets if s.reps is not None]
        durations = [int(s.duration_s) for s in working_sets if s.duration_s is not None]
        e1rms = [compute_e1rm(s.weight_kg, s.reps) for s in working_sets]
        history.append(
            {
                "session_id": sess.id,
                "started_at": sess.started_at.isoformat() if sess.started_at else None,
                "sets": [
                    {
                        "set_order": s.set_order,
                        "set_type": s.set_type,
                        "weight_kg": s.weight_kg,
                        "reps": s.reps,
                        "duration_s": s.duration_s,
                        "rpe": s.rpe,
                        "rir": s.rir,
                    }
                    for s in working_sets
                ],
                "top_weight_kg": max(weights) if weights else 0.0,
                "min_reps": min(reps) if reps else 0,
                "max_reps": max(reps) if reps else 0,
                "avg_reps": (sum(reps) / len(reps)) if reps else 0.0,
                "max_duration_s": max(durations) if durations else 0,
                "min_duration_s": min(durations) if durations else 0,
                "best_e1rm": max(e1rms) if e1rms else 0.0,
                "set_count": len(working_sets),
            }
        )
        if len(history) >= limit:
            break
    history.reverse()
    return history


def _fmt_kg(val: float) -> str:
    return f"{int(val)} kg" if float(val).is_integer() else f"{val:g} kg"


def _detect_stall(history: list[dict[str, Any]], *, stall_sessions: int, is_timed: bool) -> bool:
    """Return True if the last ``stall_sessions`` completed sessions showed zero improvement."""
    if len(history) < stall_sessions:
        return False
    window = history[-stall_sessions:]
    if is_timed:
        first_val = window[0]["max_duration_s"]
        return all(h["max_duration_s"] <= first_val for h in window[1:])
    first_e1rm = window[0]["best_e1rm"]
    first_w = window[0]["top_weight_kg"]
    first_r = window[0]["min_reps"]
    for h in window[1:]:
        if h["best_e1rm"] > first_e1rm + 0.01:
            return False
        if h["top_weight_kg"] > first_w + 0.01:
            return False
        if h["top_weight_kg"] >= first_w and h["min_reps"] > first_r:
            return False
    return True


def compute_next_targets(db: Session, user: User, routine_id: int) -> dict[str, Any]:
    """Compute deterministic next-session progression targets & stall/deload flags for a routine."""
    ensure_fitness_ready(db)
    routine = (
        db.query(FitnessRoutine)
        .options(selectinload(FitnessRoutine.exercises))
        .filter(FitnessRoutine.id == routine_id, FitnessRoutine.user_id == user.id)
        .first()
    )
    if routine is None:
        raise NotFoundError("Fitness routine not found.")

    default_rule = _json_loads(routine.progression_rule_json, {"rule": "double_progression"})
    ex_slugs = [slot.exercise_slug for slot in routine.exercises]
    ex_meta_map = (
        {e.slug: e for e in db.query(FitnessExercise).filter(FitnessExercise.slug.in_(ex_slugs)).all()}
        if ex_slugs
        else {}
    )

    targets: list[dict[str, Any]] = []
    for slot in sorted(routine.exercises, key=lambda x: (x.position, x.id)):
        meta = ex_meta_map.get(slot.exercise_slug)
        override = _json_loads(slot.progression_override_json, None) or {}
        rule_cfg = {**default_rule, **override}

        is_timed = bool(
            (meta and meta.kind in {"timed", "mobility"})
            or (slot.target_duration_s is not None and slot.target_reps_min is None)
            or rule_cfg.get("rule") == "added_time"
        )
        rule_name = str(rule_cfg.get("rule") or ("added_time" if is_timed else "double_progression")).lower()
        if rule_name not in VALID_PROGRESSION_RULES:
            rule_name = "added_time" if is_timed else "double_progression"

        inc_kg = float(rule_cfg.get("increment_kg") or _default_increment_kg(meta.equipment if meta else None))
        inc_s = int(rule_cfg.get("increment_s") or 10)
        stall_n = max(2, int(rule_cfg.get("stall_sessions") or 3))
        deload_pct = float(rule_cfg.get("deload_pct") or 0.10)

        rep_min = int(slot.target_reps_min or 8)
        rep_max = int(slot.target_reps_max or rep_min)
        target_sets = int(slot.target_sets or 3)
        target_dur = int(slot.target_duration_s or 45) if is_timed else None

        history = _exercise_session_history(db, user, slot.exercise_slug, limit=max(6, stall_n + 2))
        last = history[-1] if history else None
        prev_sets = last["sets"] if last else []

        stalled = False
        deload_recommended = False
        next_weight: float | None = None
        next_reps: int | None = None if is_timed else rep_min
        next_dur: int | None = target_dur
        reason = ""

        if last is None:
            reason = (
                f"First session: start with {target_sets}x{target_dur}s"
                if is_timed
                else f"First session: establish baseline at {target_sets}x{rep_min}-{rep_max}"
            )
        elif rule_name == "added_time" or is_timed:
            last_dur = last["max_duration_s"] or (target_dur or 30)
            goal_dur = target_dur or last_dur
            hit_goal = last["set_count"] >= target_sets and last["min_duration_s"] >= goal_dur
            stalled = _detect_stall(history, stall_sessions=stall_n, is_timed=True)
            if hit_goal:
                stalled = False
                next_dur = last_dur + inc_s
                reason = f"Hit {last['set_count']}x{last_dur}s last session → bump to {next_dur}s"
            elif stalled:
                deload_recommended = True
                next_dur = max(15, int(round(last_dur * (1.0 - deload_pct) / 5.0) * 5))
                reason = f"Stalled {stall_n} sessions at {last_dur}s → deload 10% to {next_dur}s"
            else:
                next_dur = goal_dur
                reason = f"Hold target {target_sets}x{goal_dur}s (last best {last_dur}s)"
        elif rule_name == "linear":
            last_w = last["top_weight_kg"]
            hit_all = last["set_count"] >= target_sets and last["min_reps"] >= rep_max
            stalled = (not hit_all) and _detect_stall(history, stall_sessions=stall_n, is_timed=False)
            if hit_all:
                next_weight = _round_half_kg(last_w + inc_kg)
                next_reps = rep_max
                reason = f"Hit {last['set_count']}x{rep_max} @ {_fmt_kg(last_w)} last session → bump to {_fmt_kg(next_weight)} x {rep_max}"
            elif stalled and last_w > 0:
                deload_recommended = True
                next_weight = _round_half_kg(max(0.5, last_w * (1.0 - deload_pct)))
                next_reps = rep_max
                reason = f"Stalled {stall_n} sessions at {_fmt_kg(last_w)} → deload 10% to {_fmt_kg(next_weight)}"
            else:
                next_weight = last_w
                next_reps = rep_max
                reason = f"Repeat {_fmt_kg(last_w)} aiming for {target_sets}x{rep_max}"
        elif rule_name == "greyskull_lp":
            last_w = last["top_weight_kg"]
            amrap_target = int(rule_cfg.get("amrap_reps") or rep_max)
            amrap_set_reps = last["sets"][-1]["reps"] if last["sets"] and last["sets"][-1]["reps"] is not None else 0
            hit_target = last["set_count"] >= target_sets and last["min_reps"] >= rep_min and amrap_set_reps >= amrap_target
            fail_window = max(2, int(rule_cfg.get("fail_sessions_for_deload") or 2))
            consecutive_fails = 0
            for h in reversed(history):
                h_last_reps = h["sets"][-1]["reps"] if h["sets"] and h["sets"][-1]["reps"] is not None else 0
                if h["set_count"] >= target_sets and h["min_reps"] >= rep_min and h_last_reps >= rep_min:
                    break
                consecutive_fails += 1
            if hit_target:
                next_weight = _round_half_kg(last_w + inc_kg)
                next_reps = rep_min
                reason = f"Hit AMRAP {amrap_set_reps}+ @ {_fmt_kg(last_w)} → bump to {_fmt_kg(next_weight)} x {rep_min}+"
            elif consecutive_fails >= fail_window and last_w > 0:
                stalled = True
                deload_recommended = True
                next_weight = _round_half_kg(max(0.5, last_w * (1.0 - deload_pct)))
                next_reps = rep_min
                reason = f"Failed {consecutive_fails} consecutive sessions at {_fmt_kg(last_w)} → deload 10% to {_fmt_kg(next_weight)}"
            else:
                next_weight = last_w
                next_reps = rep_min
                reason = f"Stay at {_fmt_kg(last_w)} targeting {target_sets}x{rep_min}+ (AMRAP {amrap_target}+)"
        else:  # double_progression
            last_w = last["top_weight_kg"]
            hit_top = last["set_count"] >= target_sets and last["min_reps"] >= rep_max
            stalled = (not hit_top) and _detect_stall(history, stall_sessions=stall_n, is_timed=False)
            if hit_top:
                next_weight = _round_half_kg(last_w + inc_kg)
                next_reps = rep_min
                reason = f"Hit {last['set_count']}x{rep_max} @ {_fmt_kg(last_w)} last session → bump to {_fmt_kg(next_weight)} x {rep_min}"
            elif stalled and last_w > 0:
                deload_recommended = True
                next_weight = _round_half_kg(max(0.5, last_w * (1.0 - deload_pct)))
                next_reps = rep_min
                reason = f"Stalled {stall_n} sessions at {_fmt_kg(last_w)} → deload 10% to {_fmt_kg(next_weight)}"
            else:
                next_weight = last_w
                next_reps = min(rep_max, max(rep_min, last["min_reps"] + 1))
                reason = f"Keep {_fmt_kg(last_w)} → progress reps from {last['min_reps']} to {next_reps}"

        targets.append(
            {
                "routine_exercise_id": slot.id,
                "exercise_slug": slot.exercise_slug,
                "exercise_name": meta.name if meta else slot.exercise_slug.replace("-", " ").title(),
                "kind": meta.kind if meta else ("timed" if is_timed else "strength"),
                "equipment": meta.equipment if meta else "other",
                "rule": rule_name,
                "target_sets": target_sets,
                "target_reps_min": slot.target_reps_min,
                "target_reps_max": slot.target_reps_max,
                "target_weight_kg": next_weight,
                "target_reps": next_reps,
                "target_duration_s": next_dur,
                "rest_seconds": slot.rest_seconds,
                "superset_group": slot.superset_group,
                "stalled": stalled,
                "deload_recommended": deload_recommended,
                "reason": reason,
                "previous_sets": prev_sets,
            }
        )

    return {
        "routine_id": routine.id,
        "routine_name": routine.name,
        "targets": targets,
    }


# ---------------------------------------------------------------------------
# Smart Next-Routine Picker
# ---------------------------------------------------------------------------


def resolve_today_routine(
    db: Session,
    user: User,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Resolve today's workout: active in_progress session, weekday match, or next A->B->C rotation."""
    ensure_fitness_ready(db)
    ref_day = today or today_for(user)
    weekday_idx = ref_day.weekday()  # Mon=0 .. Sun=6

    active_session = (
        db.query(FitnessSession)
        .options(selectinload(FitnessSession.sets))
        .filter(FitnessSession.user_id == user.id, FitnessSession.status == "in_progress")
        .order_by(FitnessSession.started_at.desc(), FitnessSession.id.desc())
        .first()
    )

    active_routines = (
        db.query(FitnessRoutine)
        .options(selectinload(FitnessRoutine.exercises))
        .filter(FitnessRoutine.user_id == user.id, FitnessRoutine.is_active == 1)
        .order_by(FitnessRoutine.rotation_order.asc(), FitnessRoutine.id.asc())
        .all()
    )

    chosen: FitnessRoutine | None = None
    selection_reason = "No active routines configured."

    # 1. Exact weekday match
    weekday_matches = [
        r for r in active_routines if r.schedule_mode == "weekday" and weekday_idx in _json_loads(r.weekdays_json, [])
    ]
    if weekday_matches:
        chosen = weekday_matches[0]
        selection_reason = f"Scheduled for {ref_day.strftime('%A')} ({chosen.name})."
    else:
        # 2. Rotation A -> B -> C based on last completed rotation routine
        rotation_routines = [r for r in active_routines if r.schedule_mode == "rotation"]
        if rotation_routines:
            rotation_ids = [r.id for r in rotation_routines]
            last_rot_session = (
                db.query(FitnessSession)
                .filter(
                    FitnessSession.user_id == user.id,
                    FitnessSession.status == "completed",
                    FitnessSession.routine_id.in_(rotation_ids),
                )
                .order_by(FitnessSession.ended_at.desc(), FitnessSession.started_at.desc(), FitnessSession.id.desc())
                .first()
            )
            if last_rot_session is None or last_rot_session.routine_id not in rotation_ids:
                chosen = rotation_routines[0]
                selection_reason = f"Starting rotation with {chosen.name}."
            else:
                last_idx = rotation_ids.index(last_rot_session.routine_id)
                next_idx = (last_idx + 1) % len(rotation_routines)
                chosen = rotation_routines[next_idx]
                prev_name = rotation_routines[last_idx].name
                selection_reason = f"Next in rotation after {prev_name} → {chosen.name}."
        elif active_routines:
            chosen = active_routines[0]
            selection_reason = f"Fallback active routine: {chosen.name}."

    routine_out = serialize_routine(db, chosen) if chosen is not None else None
    progression = compute_next_targets(db, user, chosen.id) if chosen is not None else {"targets": []}

    return {
        "date": ref_day.isoformat(),
        "weekday": weekday_idx,
        "selection_reason": selection_reason,
        "active_session": serialize_session(active_session) if active_session is not None else None,
        "routine": routine_out,
        "targets": progression["targets"],
    }


# ---------------------------------------------------------------------------
# Live Session Lifecycle
# ---------------------------------------------------------------------------


def serialize_set(s: FitnessSet) -> dict[str, Any]:
    return {
        "id": s.id,
        "session_id": s.session_id,
        "exercise_slug": s.exercise_slug,
        "set_order": s.set_order,
        "set_type": s.set_type,
        "superset_group": s.superset_group,
        "weight_kg": s.weight_kg,
        "reps": s.reps,
        "duration_s": s.duration_s,
        "distance_km": s.distance_km,
        "speed_kph": s.speed_kph,
        "rpe": s.rpe,
        "rir": s.rir,
        "is_completed": bool(s.is_completed),
        "is_pr": bool(s.is_pr),
        "e1rm": compute_e1rm(s.weight_kg, s.reps),
        "completed_at": s.completed_at.isoformat() if s.completed_at else None,
    }


def serialize_session(sess: FitnessSession) -> dict[str, Any]:
    ordered_sets = sorted(sess.sets, key=lambda x: (x.exercise_slug, x.set_order, x.id))
    return {
        "id": sess.id,
        "routine_id": sess.routine_id,
        "title": sess.title,
        "session_kind": sess.session_kind,
        "started_at": sess.started_at.isoformat() if sess.started_at else None,
        "ended_at": sess.ended_at.isoformat() if sess.ended_at else None,
        "duration_s": sess.duration_s,
        "total_volume_kg": round(float(sess.total_volume_kg or 0.0), 2),
        "notes": sess.notes,
        "status": sess.status,
        "sets": [serialize_set(s) for s in ordered_sets],
    }


def start_session(
    db: Session,
    user: User,
    *,
    routine_id: int | None = None,
    title: str | None = None,
    session_kind: str = "strength",
    notes: str | None = None,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    resolved_title = (title or "").strip()
    if routine_id is not None:
        routine = (
            db.query(FitnessRoutine)
            .filter(FitnessRoutine.id == routine_id, FitnessRoutine.user_id == user.id)
            .first()
        )
        if routine is None:
            raise NotFoundError("Fitness routine not found.")
        if not resolved_title:
            resolved_title = routine.name
    if not resolved_title:
        resolved_title = "Workout Session"

    kind = (session_kind or "strength").strip().lower()
    if kind not in {"strength", "yoga", "cardio", "mixed"}:
        kind = "strength"

    sess = FitnessSession(
        user_id=user.id,
        routine_id=routine_id,
        title=resolved_title,
        session_kind=kind,
        started_at=_to_naive_utc(started_at),
        notes=(notes or "").strip() or None,
        status="in_progress",
    )
    db.add(sess)
    db.commit()
    db.refresh(sess)
    return serialize_session(sess)


def _get_user_session(db: Session, user: User, session_id: int) -> FitnessSession:
    sess = (
        db.query(FitnessSession)
        .options(selectinload(FitnessSession.sets))
        .filter(FitnessSession.id == session_id, FitnessSession.user_id == user.id)
        .first()
    )
    if sess is None:
        raise NotFoundError("Fitness session not found.")
    return sess


def _recompute_session_volume(sess: FitnessSession) -> float:
    total = 0.0
    for s in sess.sets:
        if s.is_completed and (s.set_type or "working").lower() != "warmup":
            if s.weight_kg and s.reps:
                total += float(s.weight_kg) * int(s.reps)
    sess.total_volume_kg = round(total, 2)
    return sess.total_volume_kg


def add_set(
    db: Session,
    user: User,
    session_id: int,
    *,
    exercise_slug: str,
    set_order: int | None = None,
    set_type: str = "working",
    superset_group: str | None = None,
    weight_kg: float | None = None,
    reps: int | None = None,
    duration_s: int | None = None,
    distance_km: float | None = None,
    speed_kph: float | None = None,
    rpe: float | None = None,
    rir: float | None = None,
    is_completed: bool = True,
    completed_at: datetime | None = None,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    sess = _get_user_session(db, user, session_id)
    stype = (set_type or "working").strip().lower()
    if stype not in VALID_SET_TYPES:
        raise ValueError(f"Unsupported set_type '{set_type}'.")

    slug = exercise_slug.strip().lower()
    if set_order is None:
        existing_for_ex = [s for s in sess.sets if s.exercise_slug == slug]
        set_order = len(existing_for_ex) + 1

    prs = (
        detect_set_prs(
            db,
            user,
            exercise_slug=slug,
            weight_kg=weight_kg,
            reps=reps,
            duration_s=duration_s,
            set_type=stype,
            exclude_session_id=sess.id,
        )
        if is_completed
        else []
    )

    row = FitnessSet(
        session_id=sess.id,
        exercise_slug=slug,
        set_order=int(set_order),
        set_type=stype,
        superset_group=superset_group,
        weight_kg=weight_kg,
        reps=reps,
        duration_s=duration_s,
        distance_km=distance_km,
        speed_kph=speed_kph,
        rpe=rpe,
        rir=rir,
        is_completed=1 if is_completed else 0,
        is_pr=1 if prs else 0,
        completed_at=_to_naive_utc(completed_at) if is_completed else None,
    )
    sess.sets.append(row)
    db.flush()
    _recompute_session_volume(sess)
    db.commit()
    db.refresh(row)
    out = serialize_set(row)
    out["pr_types"] = prs
    return out


def update_set(
    db: Session,
    user: User,
    session_id: int,
    set_id: int,
    **updates: Any,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    sess = _get_user_session(db, user, session_id)
    row = next((s for s in sess.sets if s.id == set_id), None)
    if row is None:
        raise NotFoundError("Fitness set not found.")

    allowed = {
        "exercise_slug",
        "set_order",
        "set_type",
        "superset_group",
        "weight_kg",
        "reps",
        "duration_s",
        "distance_km",
        "speed_kph",
        "rpe",
        "rir",
        "is_completed",
    }
    for k, v in updates.items():
        if k not in allowed:
            continue
        if k == "set_type" and v is not None:
            if str(v).lower() not in VALID_SET_TYPES:
                raise ValueError(f"Unsupported set_type '{v}'.")
            setattr(row, k, str(v).lower())
        elif k == "is_completed" and v is not None:
            row.is_completed = 1 if v else 0
            if row.is_completed and row.completed_at is None:
                row.completed_at = _to_naive_utc(None)
        else:
            setattr(row, k, v)

    prs = (
        detect_set_prs(
            db,
            user,
            exercise_slug=row.exercise_slug,
            weight_kg=row.weight_kg,
            reps=row.reps,
            duration_s=row.duration_s,
            set_type=row.set_type,
            exclude_session_id=sess.id,
            exclude_set_id=row.id,
        )
        if row.is_completed
        else []
    )
    row.is_pr = 1 if prs else 0
    _recompute_session_volume(sess)
    db.commit()
    db.refresh(row)
    out = serialize_set(row)
    out["pr_types"] = prs
    return out


def delete_set(db: Session, user: User, session_id: int, set_id: int) -> None:
    ensure_fitness_ready(db)
    sess = _get_user_session(db, user, session_id)
    row = next((s for s in sess.sets if s.id == set_id), None)
    if row is None:
        raise NotFoundError("Fitness set not found.")
    sess.sets.remove(row)
    db.delete(row)
    db.flush()
    _recompute_session_volume(sess)
    db.commit()


def finish_session(
    db: Session,
    user: User,
    session_id: int,
    *,
    notes: str | None = None,
    ended_at: datetime | None = None,
    duration_s: int | None = None,
    sync_brain: bool = True,
) -> dict[str, Any]:
    """Finalize session, compute total volume & PRs across all 3 PR types, and sync PR milestones to Brain v2."""
    ensure_fitness_ready(db)
    sess = _get_user_session(db, user, session_id)
    end_ts = _to_naive_utc(ended_at)
    start_ts = _to_naive_utc(sess.started_at)
    sess.ended_at = end_ts
    if duration_s is not None:
        sess.duration_s = max(0, int(duration_s))
    else:
        elapsed = int(max(0, (end_ts - start_ts).total_seconds()))
        set_dur_sum = sum(int(s.duration_s or 0) for s in sess.sets if s.is_completed)
        sess.duration_s = elapsed if elapsed > 0 else set_dur_sum
    if notes is not None:
        sess.notes = notes.strip() or None

    # Evaluate PRs across every completed working set in this session
    bests_cache: dict[str, dict[str, float]] = {}
    pr_events: list[dict[str, Any]] = []
    ex_slugs = {s.exercise_slug for s in sess.sets}
    ex_names = (
        {e.slug: e.name for e in db.query(FitnessExercise).filter(FitnessExercise.slug.in_(ex_slugs)).all()}
        if ex_slugs
        else {}
    )

    for s in sorted(sess.sets, key=lambda x: (x.set_order, x.id)):
        if not s.is_completed or (s.set_type or "working").lower() == "warmup":
            s.is_pr = 0
            continue
        if s.completed_at is None:
            s.completed_at = end_ts
        if s.exercise_slug not in bests_cache:
            bests_cache[s.exercise_slug] = _historical_bests_for_exercise(
                db, user, s.exercise_slug, exclude_session_id=sess.id
            )
        prs = detect_set_prs(
            db,
            user,
            exercise_slug=s.exercise_slug,
            weight_kg=s.weight_kg,
            reps=s.reps,
            duration_s=s.duration_s,
            set_type=s.set_type,
            running_bests=bests_cache[s.exercise_slug],
        )
        s.is_pr = 1 if prs else 0
        if prs:
            pr_events.append(
                {
                    "set_id": s.id,
                    "exercise_slug": s.exercise_slug,
                    "exercise_name": ex_names.get(s.exercise_slug, s.exercise_slug),
                    "pr_types": prs,
                    "weight_kg": s.weight_kg,
                    "reps": s.reps,
                    "duration_s": s.duration_s,
                    "e1rm": compute_e1rm(s.weight_kg, s.reps),
                }
            )

    _recompute_session_volume(sess)
    sess.status = "completed"
    db.commit()
    db.refresh(sess)

    brain_synced = False
    if sync_brain and pr_events:
        # Summarize PRs concisely — NEVER create raw per-set clutter in the knowledge graph.
        by_ex: dict[str, dict[str, Any]] = {}
        for ev in pr_events:
            by_ex[ev["exercise_slug"]] = ev
        highlights = []
        for ev in list(by_ex.values())[:5]:
            if ev["weight_kg"] and ev["reps"]:
                highlights.append(f"{ev['exercise_name']} {_fmt_kg(ev['weight_kg'])} x {ev['reps']} (e1RM {_fmt_kg(ev['e1rm'])})")
            elif ev["duration_s"]:
                highlights.append(f"{ev['exercise_name']} {ev['duration_s']}s hold")
        shelf_kind = "yoga" if sess.session_kind == "yoga" else "gym"
        summary = (
            f"Completed {sess.title} on {end_ts.date().isoformat()} with {len(by_ex)} new PR(s): "
            f"{'; '.join(highlights)}. Total volume {round(sess.total_volume_kg, 1)} kg."
        )
        brain_synced = sync_fitness_milestone_to_brain(
            db,
            title=f"Fitness PR Milestone: {sess.title} ({end_ts.date().isoformat()})",
            summary=summary,
            shelf_kind=shelf_kind,
            canonical_suffix=f"pr-session-{sess.id}",
        )

    out = serialize_session(sess)
    out["prs"] = pr_events
    out["brain_synced"] = brain_synced
    return out


def list_sessions(
    db: Session,
    user: User,
    *,
    limit: int = 20,
    offset: int = 0,
    status: str | None = None,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    q = (
        db.query(FitnessSession)
        .options(selectinload(FitnessSession.sets))
        .filter(FitnessSession.user_id == user.id)
    )
    if status:
        q = q.filter(FitnessSession.status == status.strip().lower())
    total = q.count()
    rows = (
        q.order_by(FitnessSession.started_at.desc(), FitnessSession.id.desc())
        .offset(max(0, int(offset)))
        .limit(max(1, min(100, int(limit))))
        .all()
    )
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [serialize_session(s) for s in rows],
    }


# ---------------------------------------------------------------------------
# Body-Weight Tracking & Overview Stats (365-Day Heatmap, Streaks, PRs)
# ---------------------------------------------------------------------------


def list_body_weight(db: Session, user: User, *, limit: int = 180) -> dict[str, Any]:
    ensure_fitness_ready(db)
    rows = (
        db.query(FitnessBodyMetric)
        .filter(FitnessBodyMetric.user_id == user.id)
        .order_by(FitnessBodyMetric.recorded_date.desc())
        .limit(max(1, min(730, int(limit))))
        .all()
    )
    rows.reverse()
    target = next((r.target_weight_kg for r in reversed(rows) if r.target_weight_kg is not None), None)
    latest = rows[-1].weight_kg if rows else None
    return {
        "latest_weight_kg": latest,
        "target_weight_kg": target,
        "entries": [
            {
                "id": r.id,
                "recorded_date": r.recorded_date,
                "weight_kg": r.weight_kg,
                "target_weight_kg": r.target_weight_kg,
                "body_fat_pct": r.body_fat_pct,
                "notes": r.notes,
            }
            for r in rows
        ],
    }


def log_body_weight(
    db: Session,
    user: User,
    *,
    weight_kg: float,
    recorded_date: str | None = None,
    target_weight_kg: float | None = None,
    body_fat_pct: float | None = None,
    notes: str | None = None,
    sync_brain: bool = True,
) -> dict[str, Any]:
    ensure_fitness_ready(db)
    day_str = (recorded_date or today_for(user).isoformat()).strip()[:10]
    row = (
        db.query(FitnessBodyMetric)
        .filter(FitnessBodyMetric.user_id == user.id, FitnessBodyMetric.recorded_date == day_str)
        .first()
    )
    prev_latest = (
        db.query(FitnessBodyMetric)
        .filter(FitnessBodyMetric.user_id == user.id, FitnessBodyMetric.recorded_date < day_str)
        .order_by(FitnessBodyMetric.recorded_date.desc())
        .first()
    )
    if row is None:
        row = FitnessBodyMetric(
            user_id=user.id,
            recorded_date=day_str,
            weight_kg=round(float(weight_kg), 2),
            target_weight_kg=round(float(target_weight_kg), 2) if target_weight_kg is not None else None,
            body_fat_pct=round(float(body_fat_pct), 2) if body_fat_pct is not None else None,
            notes=(notes or "").strip() or None,
        )
        db.add(row)
    else:
        row.weight_kg = round(float(weight_kg), 2)
        if target_weight_kg is not None:
            row.target_weight_kg = round(float(target_weight_kg), 2)
        if body_fat_pct is not None:
            row.body_fat_pct = round(float(body_fat_pct), 2)
        if notes is not None:
            row.notes = notes.strip() or None
    db.commit()
    db.refresh(row)

    # Selective Brain v2 sync on target milestone or >= 1.5kg milestone change
    brain_synced = False
    active_target = row.target_weight_kg or (prev_latest.target_weight_kg if prev_latest else None)
    hit_target = active_target is not None and abs(row.weight_kg - active_target) <= 0.3
    big_delta = prev_latest is not None and abs(row.weight_kg - prev_latest.weight_kg) >= 1.5
    if sync_brain and (hit_target or big_delta or target_weight_kg is not None):
        target_clause = f" (target {active_target:g} kg)" if active_target is not None else ""
        brain_synced = sync_fitness_milestone_to_brain(
            db,
            title=f"Body Weight Milestone ({day_str})",
            summary=f"Recorded body weight {row.weight_kg:g} kg on {day_str}{target_clause}.",
            shelf_kind="gym",
            canonical_suffix=f"body-weight-{day_str}",
        )

    return {
        "id": row.id,
        "recorded_date": row.recorded_date,
        "weight_kg": row.weight_kg,
        "target_weight_kg": row.target_weight_kg,
        "body_fat_pct": row.body_fat_pct,
        "notes": row.notes,
        "brain_synced": brain_synced,
    }


def compute_overview_stats(
    db: Session,
    user: User,
    *,
    days: int = 365,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute 365-day activity heatmap, streaks, weekly volume, PR leaderboard, and body weight trend."""
    ensure_fitness_ready(db)
    ref_day = today or today_for(user)
    span = max(7, min(365, int(days or 365)))
    start_day = ref_day - timedelta(days=span - 1)

    sessions = (
        db.query(FitnessSession)
        .options(selectinload(FitnessSession.sets))
        .filter(FitnessSession.user_id == user.id, FitnessSession.status == "completed")
        .all()
    )

    daily: dict[date, dict[str, Any]] = defaultdict(
        lambda: {"sessions": 0, "total_volume_kg": 0.0, "duration_s": 0}
    )
    active_dates: set[date] = set()
    pr_best: dict[str, dict[str, Any]] = {}

    ex_names = {e.slug: e.name for e in db.query(FitnessExercise).all()}

    for sess in sessions:
        d = _to_naive_utc(sess.ended_at or sess.started_at).date()
        active_dates.add(d)
        if start_day <= d <= ref_day:
            daily[d]["sessions"] += 1
            daily[d]["total_volume_kg"] += float(sess.total_volume_kg or 0.0)
            daily[d]["duration_s"] += int(sess.duration_s or 0)

        for s in sess.sets:
            if not s.is_completed or (s.set_type or "working").lower() == "warmup":
                continue
            e1rm = compute_e1rm(s.weight_kg, s.reps)
            cur = pr_best.get(s.exercise_slug)
            if cur is None:
                pr_best[s.exercise_slug] = {
                    "exercise_slug": s.exercise_slug,
                    "exercise_name": ex_names.get(s.exercise_slug, s.exercise_slug),
                    "max_weight_kg": float(s.weight_kg or 0.0),
                    "best_e1rm": e1rm,
                    "best_duration_s": int(s.duration_s or 0),
                    "achieved_on": d.isoformat(),
                }
            else:
                if (s.weight_kg or 0.0) > cur["max_weight_kg"]:
                    cur["max_weight_kg"] = float(s.weight_kg or 0.0)
                    cur["achieved_on"] = d.isoformat()
                if e1rm > cur["best_e1rm"]:
                    cur["best_e1rm"] = e1rm
                    cur["achieved_on"] = d.isoformat()
                if (s.duration_s or 0) > cur["best_duration_s"]:
                    cur["best_duration_s"] = int(s.duration_s or 0)
                    cur["achieved_on"] = d.isoformat()

    # Build heatmap array with intensity_level 0..4
    volumes_nonzero = [v["total_volume_kg"] for v in daily.values() if v["total_volume_kg"] > 0]
    p75_vol = sorted(volumes_nonzero)[int(len(volumes_nonzero) * 0.75)] if volumes_nonzero else 2000.0
    p75_vol = max(500.0, p75_vol)

    heatmap: list[dict[str, Any]] = []
    for i in range(span):
        cur_d = start_day + timedelta(days=i)
        agg = daily.get(cur_d)
        if not agg or agg["sessions"] == 0:
            level = 0
            vol = 0.0
            dur = 0
            cnt = 0
        else:
            cnt = agg["sessions"]
            vol = round(agg["total_volume_kg"], 2)
            dur = agg["duration_s"]
            ratio = vol / p75_vol if vol > 0 else (dur / 1800.0)
            if ratio >= 1.15:
                level = 4
            elif ratio >= 0.75:
                level = 3
            elif ratio >= 0.35:
                level = 2
            else:
                level = 1
        heatmap.append(
            {
                "date": cur_d.isoformat(),
                "sessions": cnt,
                "total_volume_kg": vol,
                "duration_s": dur,
                "intensity_level": level,
            }
        )

    # Current and longest streaks
    current_streak = 0
    cursor = ref_day
    if cursor not in active_dates and (cursor - timedelta(days=1)) in active_dates:
        cursor = cursor - timedelta(days=1)
    while cursor in active_dates:
        current_streak += 1
        cursor -= timedelta(days=1)

    longest_streak = 0
    if active_dates:
        sorted_dates = sorted(active_dates)
        run = 1
        longest_streak = 1
        for prev_d, cur_d in zip(sorted_dates, sorted_dates[1:]):
            if (cur_d - prev_d).days == 1:
                run += 1
                longest_streak = max(longest_streak, run)
            else:
                run = 1

    # Weekly volume trend (last 12 weeks)
    weekly_volume: list[dict[str, Any]] = []
    for w_idx in range(11, -1, -1):
        w_end = ref_day - timedelta(days=w_idx * 7)
        w_start = w_end - timedelta(days=6)
        w_vol = 0.0
        w_sess = 0
        for d, agg in daily.items():
            if w_start <= d <= w_end:
                w_vol += agg["total_volume_kg"]
                w_sess += agg["sessions"]
        weekly_volume.append(
            {
                "week_start": w_start.isoformat(),
                "week_end": w_end.isoformat(),
                "sessions": w_sess,
                "total_volume_kg": round(w_vol, 2),
            }
        )

    leaderboard = sorted(
        pr_best.values(),
        key=lambda x: (x["best_e1rm"], x["max_weight_kg"], x["best_duration_s"]),
        reverse=True,
    )[:20]

    bw = list_body_weight(db, user, limit=180)
    return {
        "days": span,
        "total_sessions": len(sessions),
        "current_streak": current_streak,
        "longest_streak": longest_streak,
        "heatmap": heatmap,
        "weekly_volume": weekly_volume,
        "pr_leaderboard": leaderboard,
        "body_weight": bw,
    }


# ---------------------------------------------------------------------------
# Freeform Natural Text/Voice Workout Parser
# ---------------------------------------------------------------------------

_SETS_REPS_RE = re.compile(r"\b(\d{1,2})\s*[x×]\s*(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?\b", re.I)
_SETS_OF_RE = re.compile(r"\b(\d{1,2})\s*sets?\s*(?:of\s*)?(\d{1,3})\b", re.I)
_WEIGHT_RE = re.compile(r"(?:@\s*)?(\d+(?:\.\d+)?)\s*(kg|kgs|kilo|kilos|lb|lbs|pound|pounds)\b", re.I)
_DUR_MIN_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(min|mins|minute|minutes)\b", re.I)
_DUR_SEC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds)\b", re.I)
_DIST_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(km|kilometer|kilometers|mi|mile|miles)\b", re.I)
_RPE_RE = re.compile(r"\brpe\s*[:@]?\s*(\d+(?:\.\d+)?)\b", re.I)
_RIR_RE = re.compile(r"\brir\s*[:@]?\s*(\d+(?:\.\d+)?)\b", re.I)


def _split_freeform_clauses(raw_text: str) -> list[str]:
    normalized = (raw_text or "").replace("\r\n", "\n").strip()
    if not normalized:
        return []
    parts = re.split(r"[,;\n]+", normalized)
    clauses: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        # Split "X and Y" only when both halves contain a number (e.g., "bench 60kg 3x8 and plank 60s")
        sub = re.split(r"\s+\band\b\s+", p, flags=re.I)
        if len(sub) > 1 and all(re.search(r"\d", s) for s in sub):
            clauses.extend(s.strip() for s in sub if s.strip())
        else:
            clauses.append(p)
    return clauses


def parse_freeform_workout(
    db: Session,
    user: User,
    text: str,
    *,
    commit: bool = False,
    title: str | None = None,
    session_kind: str | None = None,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    """Deterministically parse natural workout text into structured sets with fuzzy catalog matches."""
    ensure_fitness_ready(db)
    clauses = _split_freeform_clauses(text)
    parsed_items: list[dict[str, Any]] = []
    inferred_kinds: set[str] = set()

    for clause in clauses:
        work = clause
        weight_kg: float | None = None
        sets_count = 1
        reps: int | None = None
        duration_s: int | None = None
        distance_km: float | None = None
        rpe: float | None = None
        rir: float | None = None

        m_rpe = _RPE_RE.search(work)
        if m_rpe:
            rpe = max(1.0, min(10.0, float(m_rpe.group(1))))
            work = work[: m_rpe.start()] + " " + work[m_rpe.end() :]

        m_rir = _RIR_RE.search(work)
        if m_rir:
            rir = max(0.0, min(5.0, float(m_rir.group(1))))
            work = work[: m_rir.start()] + " " + work[m_rir.end() :]

        m_wt = _WEIGHT_RE.search(work)
        if m_wt:
            val = float(m_wt.group(1))
            unit = m_wt.group(2).lower()
            weight_kg = round(val * _LB_TO_KG, 2) if unit.startswith(("lb", "pound")) else round(val, 2)
            work = work[: m_wt.start()] + " " + work[m_wt.end() :]

        m_dist = _DIST_RE.search(work)
        if m_dist:
            dval = float(m_dist.group(1))
            dunit = m_dist.group(2).lower()
            distance_km = round(dval * _MILE_TO_KM, 3) if dunit.startswith("mi") else round(dval, 3)
            work = work[: m_dist.start()] + " " + work[m_dist.end() :]

        m_min = _DUR_MIN_RE.search(work)
        if m_min:
            duration_s = (duration_s or 0) + int(round(float(m_min.group(1)) * 60))
            work = work[: m_min.start()] + " " + work[m_min.end() :]

        m_sec = _DUR_SEC_RE.search(work)
        if m_sec:
            duration_s = (duration_s or 0) + int(round(float(m_sec.group(1))))
            work = work[: m_sec.start()] + " " + work[m_sec.end() :]

        m_sr = _SETS_REPS_RE.search(work)
        if m_sr:
            sets_count = max(1, min(20, int(m_sr.group(1))))
            reps = int(m_sr.group(2))
            work = work[: m_sr.start()] + " " + work[m_sr.end() :]
        else:
            m_so = _SETS_OF_RE.search(work)
            if m_so:
                sets_count = max(1, min(20, int(m_so.group(1))))
                reps = int(m_so.group(2))
                work = work[: m_so.start()] + " " + work[m_so.end() :]

        # Clean remaining name candidate
        name_candidate = re.sub(r"[@:\-]+", " ", work)
        name_candidate = re.sub(r"\b(?:did|logged|completed|sets?|reps?|for|at|with)\b", " ", name_candidate, flags=re.I)
        name_candidate = re.sub(r"\s+", " ", name_candidate).strip()
        if not name_candidate:
            continue

        matched_ex, match_score = match_exercise_best(db, user, name_candidate)
        if matched_ex is not None:
            slug = matched_ex.slug
            ex_name = matched_ex.name
            ex_kind = matched_ex.kind
        else:
            slug = _slugify(name_candidate)
            ex_name = name_candidate.title()
            ex_kind = "timed" if duration_s and not reps else ("cardio" if distance_km else "strength")

        inferred_kinds.add(ex_kind)
        parsed_sets = [
            {
                "set_order": idx + 1,
                "set_type": "working",
                "weight_kg": weight_kg,
                "reps": reps,
                "duration_s": duration_s,
                "distance_km": distance_km,
                "rpe": rpe,
                "rir": rir,
            }
            for idx in range(sets_count)
        ]
        parsed_items.append(
            {
                "raw_clause": clause,
                "parsed_name": name_candidate,
                "exercise_slug": slug,
                "exercise_name": ex_name,
                "kind": ex_kind,
                "matched": matched_ex is not None,
                "match_score": match_score,
                "sets": parsed_sets,
            }
        )

    resolved_kind = session_kind
    if not resolved_kind:
        if inferred_kinds == {"mobility"}:
            resolved_kind = "yoga"
        elif inferred_kinds == {"cardio"}:
            resolved_kind = "cardio"
        elif len(inferred_kinds) > 1 and "strength" in inferred_kinds and ("cardio" in inferred_kinds or "mobility" in inferred_kinds):
            resolved_kind = "mixed"
        else:
            resolved_kind = "strength"

    result: dict[str, Any] = {
        "committed": False,
        "parsed_count": len(parsed_items),
        "total_sets": sum(len(item["sets"]) for item in parsed_items),
        "session_kind": resolved_kind,
        "items": parsed_items,
        "session": None,
    }

    if commit and parsed_items:
        # Ensure any unmatched custom exercise exists idempotently
        for item in parsed_items:
            if not item["matched"]:
                existing = db.query(FitnessExercise).filter(FitnessExercise.slug == item["exercise_slug"]).first()
                if existing is None:
                    created = create_custom_exercise(
                        db,
                        user,
                        name=item["exercise_name"],
                        slug=item["exercise_slug"],
                        kind=item["kind"] if item["kind"] in VALID_EXERCISE_KINDS else "strength",
                        equipment="other",
                    )
                    item["exercise_slug"] = created["slug"]

        sess_title = (title or "").strip() or f"Quick Log ({today_for(user).isoformat()})"
        started = start_session(
            db,
            user,
            title=sess_title,
            session_kind=resolved_kind,
            started_at=started_at,
        )
        sess_id = started["id"]
        for item in parsed_items:
            for st in item["sets"]:
                add_set(
                    db,
                    user,
                    sess_id,
                    exercise_slug=item["exercise_slug"],
                    set_order=st["set_order"],
                    set_type=st["set_type"],
                    weight_kg=st["weight_kg"],
                    reps=st["reps"],
                    duration_s=st["duration_s"],
                    distance_km=st["distance_km"],
                    rpe=st["rpe"],
                    rir=st["rir"],
                    is_completed=True,
                    completed_at=started_at,
                )
        finished = finish_session(db, user, sess_id, ended_at=started_at)
        result["committed"] = True
        result["session"] = finished

    return result


# ---------------------------------------------------------------------------
# Hevy / Strong / Generic CSV Importer
# ---------------------------------------------------------------------------


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in {"-", "—", "N/A", "null", "None"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_int(val: Any) -> int | None:
    f = _parse_float(val)
    return int(round(f)) if f is not None else None


def _parse_datetime_loose(val: str | None) -> datetime:
    s = (val or "").strip()
    if not s:
        return _to_naive_utc(None)
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d %b %Y, %H:%M",
        "%d %b %Y %H:%M",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(s[:22], fmt)
        except ValueError:
            continue
    try:
        return _to_naive_utc(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except Exception:
        return _to_naive_utc(None)


def import_workout_csv(
    db: Session,
    user: User,
    csv_text: str,
    *,
    fmt: str = "auto",
) -> dict[str, Any]:
    """Import Hevy, Strong, or generic workout CSVs in a single atomic transaction."""
    ensure_fitness_ready(db)
    raw_csv = (csv_text or "").strip()
    if not raw_csv:
        raise ValueError("CSV payload is empty.")

    reader = csv.DictReader(io.StringIO(raw_csv))
    if not reader.fieldnames:
        raise ValueError("CSV header row is missing.")

    norm_headers = {h.strip().lower(): h for h in reader.fieldnames if h}
    req_fmt = (fmt or "auto").strip().lower()
    if req_fmt == "auto":
        if "exercise_title" in norm_headers or "start_time" in norm_headers:
            detected_fmt = "hevy"
        elif "workout name" in norm_headers and "exercise name" in norm_headers:
            detected_fmt = "strong"
        else:
            detected_fmt = "generic"
    else:
        detected_fmt = req_fmt

    def _get(row: dict[str, Any], *keys: str) -> str:
        for k in keys:
            orig = norm_headers.get(k.lower())
            if orig is not None and row.get(orig) not in (None, ""):
                return str(row[orig]).strip()
        return ""

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    row_count = 0
    for row in reader:
        ex_raw = _get(row, "exercise_title", "exercise name", "exercise")
        if not ex_raw:
            continue
        row_count += 1
        dt_raw = _get(row, "start_time", "date", "started_at", "timestamp")
        workout_name = _get(row, "title", "workout name", "workout", "session") or "Imported Workout"
        set_order = _parse_int(_get(row, "set_index", "set order", "set", "set_order"))
        if detected_fmt == "hevy" and set_order is not None:
            set_order = set_order + 1  # Hevy uses 0-indexed set_index

        raw_stype = _get(row, "set_type", "set type").lower()
        if raw_stype in {"warmup", "w"}:
            set_type = "warmup"
        elif raw_stype in {"dropset", "d", "drop"}:
            set_type = "dropset"
        elif raw_stype in {"superset", "s"}:
            set_type = "superset"
        else:
            set_type = "working"

        weight_kg = _parse_float(_get(row, "weight_kg", "weight (kg)", "weight"))
        weight_lbs = _parse_float(_get(row, "weight_lbs", "weight (lbs)"))
        if weight_kg is None and weight_lbs is not None:
            weight_kg = round(weight_lbs * _LB_TO_KG, 2)

        reps = _parse_int(_get(row, "reps"))
        duration_s = _parse_int(_get(row, "duration_seconds", "seconds", "duration_s", "duration"))
        distance_km = _parse_float(_get(row, "distance_km", "distance"))
        rpe = _parse_float(_get(row, "rpe"))
        rir = _parse_float(_get(row, "rir"))

        grouped[(dt_raw or "undated", workout_name)].append(
            {
                "exercise_raw": ex_raw,
                "set_order": set_order,
                "set_type": set_type,
                "weight_kg": weight_kg,
                "reps": reps,
                "duration_s": duration_s,
                "distance_km": distance_km,
                "rpe": rpe,
                "rir": rir,
            }
        )

    exercises_created = 0
    sessions_imported = 0
    sets_imported = 0
    slug_cache: dict[str, str] = {}
    session_ids: list[int] = []

    try:
        for (dt_raw, workout_name), entries in grouped.items():
            started_dt = _parse_datetime_loose(dt_raw if dt_raw != "undated" else None)
            sess = FitnessSession(
                user_id=user.id,
                title=workout_name[:140],
                session_kind="strength",
                started_at=started_dt,
                ended_at=started_dt,
                duration_s=0,
                total_volume_kg=0.0,
                notes=f"Imported from {detected_fmt} CSV",
                status="completed",
            )
            db.add(sess)
            db.flush()

            ex_counters: dict[str, int] = defaultdict(int)
            total_vol = 0.0
            total_dur = 0

            for entry in entries:
                ex_raw = entry["exercise_raw"]
                key_low = ex_raw.lower()
                if key_low not in slug_cache:
                    matched, _score = match_exercise_best(db, user, ex_raw)
                    if matched is not None:
                        slug_cache[key_low] = matched.slug
                    else:
                        base_slug = _slugify(ex_raw)
                        final_slug = base_slug
                        idx = 2
                        while db.query(FitnessExercise).filter(FitnessExercise.slug == final_slug).first() is not None:
                            final_slug = f"{base_slug}-{idx}"
                            idx += 1
                        new_ex = FitnessExercise(
                            user_id=user.id,
                            slug=final_slug,
                            name=ex_raw[:140],
                            aliases_json="[]",
                            kind="timed" if (entry["duration_s"] and not entry["reps"]) else "strength",
                            equipment="other",
                            primary_muscles_json="[]",
                            secondary_muscles_json="[]",
                            default_rest_s=60,
                            is_custom=1,
                        )
                        db.add(new_ex)
                        db.flush()
                        slug_cache[key_low] = final_slug
                        exercises_created += 1

                slug = slug_cache[key_low]
                ex_counters[slug] += 1
                order_val = entry["set_order"] if entry["set_order"] is not None else ex_counters[slug]
                st = FitnessSet(
                    session_id=sess.id,
                    exercise_slug=slug,
                    set_order=order_val,
                    set_type=entry["set_type"],
                    weight_kg=entry["weight_kg"],
                    reps=entry["reps"],
                    duration_s=entry["duration_s"],
                    distance_km=entry["distance_km"],
                    rpe=entry["rpe"],
                    rir=entry["rir"],
                    is_completed=1,
                    is_pr=0,
                    completed_at=started_dt,
                )
                db.add(st)
                sets_imported += 1
                if entry["set_type"] != "warmup" and entry["weight_kg"] and entry["reps"]:
                    total_vol += float(entry["weight_kg"]) * int(entry["reps"])
                if entry["duration_s"]:
                    total_dur += int(entry["duration_s"])

            sess.total_volume_kg = round(total_vol, 2)
            sess.duration_s = total_dur
            sessions_imported += 1
            session_ids.append(sess.id)

        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "detected_format": detected_fmt,
        "rows_parsed": row_count,
        "sessions_imported": sessions_imported,
        "sets_imported": sets_imported,
        "exercises_created": exercises_created,
        "session_ids": session_ids,
    }


# ---------------------------------------------------------------------------
# Selective Brain v2 Milestone Sync (Invariant-Safe, Zero Sleeping-Node Mutation)
# ---------------------------------------------------------------------------


def sync_fitness_milestone_to_brain(
    db: Session,
    *,
    title: str,
    summary: str,
    shelf_kind: str = "gym",
    canonical_suffix: str = "",
    source_client: str = "fitness_v2",
) -> bool:
    """Persist a single concise fitness milestone into Brain v2 under Health & Fitness shelves.

    Guardrails:
    - Uses curated ``shelf_path``: ``["Health & Fitness", "Gym Workouts"]`` or
      ``["Health & Fitness", "Yoga & Mobility"]``.
    - NEVER mutates any ``sleeping`` node.
    - NEVER writes raw per-set clutter (only milestone summaries).
    - Scrubs outbound text via ``egress_redact()``.
    """
    try:
        from app.mcp.gateway import BrainGateway
        from app.mcp.ingestion import IngestEnvelope
        from app.models.knowledge_brain import KBNode

        # Verify kb_nodes table is available in this DB
        bind = db.get_bind()
        if bind is None:
            return False

        safe_title = str(egress_redact(title)).strip()[:140]
        safe_summary = str(egress_redact(summary)).strip()[:600]
        if not safe_title or not safe_summary:
            return False

        leaf_shelf = "Yoga & Mobility" if shelf_kind == "yoga" else "Gym Workouts"
        shelf_path = ["Health & Fitness", leaf_shelf]
        canonical_key = f"knowledge:fitness-{_slugify(canonical_suffix or safe_title)}"

        # Never mutate any sleeping node
        existing = db.query(KBNode).filter(KBNode.canonical_key == canonical_key).first()
        if existing is not None and existing.status == "sleeping":
            return False

        gateway = BrainGateway()
        envelope = IngestEnvelope(
            source_type="fitness_milestone",
            source_client=source_client,
            raw_content=f"{safe_title}: {safe_summary}",
            shelf_path=shelf_path,
            structured_nodes=[
                {
                    "node_type": "knowledge",
                    "canonical_key": canonical_key,
                    "title": safe_title,
                    "summary": safe_summary,
                    "importance": 0.65,
                    "shelf_path": shelf_path,
                }
            ],
            use_llm_extractor=False,
            record_episode=True,
        )
        res = gateway.ingest(db, envelope)
        return bool(res.node_ids or res.nodes_by_key)
    except Exception as exc:
        logger.debug("fitness_brain_sync_skipped error=%s", type(exc).__name__)
        return False
