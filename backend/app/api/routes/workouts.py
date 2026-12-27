"""Workout plan endpoints (v1 legacy + Native IRIS Fitness v2)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.core.database import get_db
from app.core.egress_safety import egress_redact
from app.models.user import User
from app.schemas.workout import ExerciseCheck, ExerciseUpdate, WorkoutIn, WorkoutOut, WorkoutPatch
from app.services import fitness_engine as fe
from app.services import workout_service as ws
from app.services.event_bus import emit_state_changed

router = APIRouter(prefix="/workouts", tags=["workouts"])


# ---------------------------------------------------------------------------
# Fitness v2 Pydantic Schemas (Strict Validation)
# ---------------------------------------------------------------------------


class CustomExerciseIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=140)
    slug: str | None = Field(None, max_length=120)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    kind: Literal["strength", "timed", "cardio", "mobility"] = "strength"
    equipment: str = Field("bodyweight", min_length=1, max_length=40)
    primary_muscles: list[str] = Field(default_factory=list, max_length=8)
    secondary_muscles: list[str] = Field(default_factory=list, max_length=8)
    default_rest_s: int = Field(60, ge=10, le=600)
    instructions_short: str | None = Field(None, max_length=500)

    @field_validator("primary_muscles", "secondary_muscles")
    @classmethod
    def _validate_muscles(cls, vals: list[str]) -> list[str]:
        cleaned = [v.strip().lower() for v in vals if v and v.strip()]
        invalid = [m for m in cleaned if m not in fe.CANONICAL_MUSCLE_SET]
        if invalid:
            raise ValueError(f"Unknown canonical muscle(s): {', '.join(invalid)}")
        return cleaned


class RoutineExerciseIn(BaseModel):
    exercise_slug: str = Field(..., min_length=1, max_length=120)
    position: int | None = Field(None, ge=0, le=200)
    target_sets: int = Field(3, ge=1, le=20)
    target_reps_min: int | None = Field(8, ge=1, le=200)
    target_reps_max: int | None = Field(12, ge=1, le=200)
    target_duration_s: int | None = Field(None, ge=1, le=7200)
    rest_seconds: int = Field(60, ge=10, le=600)
    superset_group: str | None = Field(None, max_length=24)
    progression_override: dict[str, Any] | None = None


class RoutineCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(None, max_length=600)
    schedule_mode: Literal["weekday", "rotation"] = "rotation"
    weekdays: list[int] = Field(default_factory=list, max_length=7)
    rotation_order: int = Field(0, ge=0, le=100)
    progression_rule: dict[str, Any] = Field(default_factory=lambda: {"rule": "double_progression"})
    is_active: bool = True
    exercises: list[RoutineExerciseIn] = Field(default_factory=list, max_length=60)
    sync_brain: bool = False

    @field_validator("weekdays")
    @classmethod
    def _validate_weekdays(cls, vals: list[int]) -> list[int]:
        for d in vals:
            if d < 0 or d > 6:
                raise ValueError("Weekdays must be integers 0 (Mon) through 6 (Sun).")
        return sorted(set(vals))


class RoutinePatchIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    description: str | None = Field(None, max_length=600)
    schedule_mode: Literal["weekday", "rotation"] | None = None
    weekdays: list[int] | None = Field(None, max_length=7)
    rotation_order: int | None = Field(None, ge=0, le=100)
    progression_rule: dict[str, Any] | None = None
    is_active: bool | None = None
    exercises: list[RoutineExerciseIn] | None = Field(None, max_length=60)
    sync_brain: bool = False

    @field_validator("weekdays")
    @classmethod
    def _validate_weekdays(cls, vals: list[int] | None) -> list[int] | None:
        if vals is None:
            return None
        for d in vals:
            if d < 0 or d > 6:
                raise ValueError("Weekdays must be integers 0 (Mon) through 6 (Sun).")
        return sorted(set(vals))


class SessionStartIn(BaseModel):
    routine_id: int | None = Field(None, ge=1)
    title: str | None = Field(None, max_length=140)
    session_kind: Literal["strength", "yoga", "cardio", "mixed"] = "strength"
    notes: str | None = Field(None, max_length=1000)
    started_at: datetime | None = None


class SetCreateIn(BaseModel):
    exercise_slug: str = Field(..., min_length=1, max_length=120)
    set_order: int | None = Field(None, ge=1, le=50)
    set_type: Literal["warmup", "working", "superset", "dropset", "rest_pause"] = "working"
    superset_group: str | None = Field(None, max_length=24)
    weight_kg: float | None = Field(None, ge=0, le=1500)
    reps: int | None = Field(None, ge=0, le=1000)
    duration_s: int | None = Field(None, ge=0, le=86400)
    distance_km: float | None = Field(None, ge=0, le=500)
    speed_kph: float | None = Field(None, ge=0, le=100)
    rpe: float | None = Field(None, ge=1, le=10)
    rir: float | None = Field(None, ge=0, le=5)
    is_completed: bool = True


class SetPatchIn(BaseModel):
    exercise_slug: str | None = Field(None, min_length=1, max_length=120)
    set_order: int | None = Field(None, ge=1, le=50)
    set_type: Literal["warmup", "working", "superset", "dropset", "rest_pause"] | None = None
    superset_group: str | None = Field(None, max_length=24)
    weight_kg: float | None = Field(None, ge=0, le=1500)
    reps: int | None = Field(None, ge=0, le=1000)
    duration_s: int | None = Field(None, ge=0, le=86400)
    distance_km: float | None = Field(None, ge=0, le=500)
    speed_kph: float | None = Field(None, ge=0, le=100)
    rpe: float | None = Field(None, ge=1, le=10)
    rir: float | None = Field(None, ge=0, le=5)
    is_completed: bool | None = None


class SessionFinishIn(BaseModel):
    notes: str | None = Field(None, max_length=1000)
    ended_at: datetime | None = None
    duration_s: int | None = Field(None, ge=0, le=86400)
    sync_brain: bool = True


class BodyWeightIn(BaseModel):
    weight_kg: float = Field(..., gt=10, le=400)
    recorded_date: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    target_weight_kg: float | None = Field(None, gt=10, le=400)
    body_fat_pct: float | None = Field(None, ge=2, le=70)
    notes: str | None = Field(None, max_length=400)


class QuickLogIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    commit: bool = True
    title: str | None = Field(None, max_length=140)
    session_kind: Literal["strength", "yoga", "cardio", "mixed"] | None = None


class CsvImportIn(BaseModel):
    csv_text: str = Field(..., min_length=1, max_length=500000)
    format: Literal["auto", "hevy", "strong", "generic"] = "auto"


def _emit_fitness_change(summary: str) -> None:
    emit_state_changed(["workouts", "fitness"], source="rest", summary=summary)


# ---------------------------------------------------------------------------
# Fitness v2 Endpoints (/api/workouts/v2/...)
# ---------------------------------------------------------------------------


@router.get("/v2/exercises")
def v2_list_exercises(
    q: str = Query("", max_length=120),
    muscle: str | None = Query(None, max_length=40),
    kind: str | None = Query(None, max_length=24),
    equipment: str | None = Query(None, max_length=40),
    limit: int = Query(60, ge=1, le=250),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    items = fe.search_exercises(db, user, query=q, muscle=muscle, kind=kind, equipment=equipment, limit=limit)
    return egress_redact({"count": len(items), "items": items})


@router.post("/v2/exercises", status_code=status.HTTP_201_CREATED)
def v2_create_exercise(
    data: CustomExerciseIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        created = fe.create_custom_exercise(db, user, **data.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_fitness_change(f"Created custom exercise: {created['name']}")
    return egress_redact(created)


@router.get("/v2/routines")
def v2_list_routines(
    active_only: bool = Query(False),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    items = fe.list_routines(db, user, active_only=active_only)
    return egress_redact({"count": len(items), "items": items})


@router.post("/v2/routines", status_code=status.HTTP_201_CREATED)
def v2_create_routine(
    data: RoutineCreateIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        created = fe.create_routine(
            db,
            user,
            name=data.name,
            description=data.description,
            schedule_mode=data.schedule_mode,
            weekdays=data.weekdays,
            rotation_order=data.rotation_order,
            progression_rule=data.progression_rule,
            is_active=data.is_active,
            exercises=[e.model_dump() for e in data.exercises],
            sync_brain=data.sync_brain,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_fitness_change(f"Created fitness routine: {created['name']}")
    return egress_redact(created)


@router.patch("/v2/routines/{routine_id}")
def v2_update_routine(
    routine_id: int,
    data: RoutinePatchIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    payload = data.model_dump(exclude_unset=True)
    if "exercises" in payload and data.exercises is not None:
        payload["exercises"] = [e.model_dump() for e in data.exercises]
    try:
        updated = fe.update_routine(db, user, routine_id, **payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_fitness_change(f"Updated fitness routine: {updated['name']}")
    return egress_redact(updated)


@router.delete("/v2/routines/{routine_id}", status_code=status.HTTP_204_NO_CONTENT)
def v2_delete_routine(
    routine_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    fe.delete_routine(db, user, routine_id)
    _emit_fitness_change(f"Deleted fitness routine #{routine_id}")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/v2/today")
def v2_today(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    return egress_redact(fe.resolve_today_routine(db, user))


@router.post("/v2/sessions/start", status_code=status.HTTP_201_CREATED)
def v2_start_session(
    data: SessionStartIn | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    body = data or SessionStartIn()
    started = fe.start_session(
        db,
        user,
        routine_id=body.routine_id,
        title=body.title,
        session_kind=body.session_kind,
        notes=body.notes,
        started_at=body.started_at,
    )
    _emit_fitness_change(f"Started workout session: {started['title']}")
    return egress_redact(started)


@router.post("/v2/sessions/{session_id}/sets", status_code=status.HTTP_201_CREATED)
def v2_add_set(
    session_id: int,
    data: SetCreateIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        created = fe.add_set(db, user, session_id, **data.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_fitness_change(f"Logged set for {created['exercise_slug']}")
    return egress_redact(created)


@router.patch("/v2/sessions/{session_id}/sets/{set_id}")
def v2_update_set(
    session_id: int,
    set_id: int,
    data: SetPatchIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        updated = fe.update_set(db, user, session_id, set_id, **data.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_fitness_change(f"Updated set #{set_id}")
    return egress_redact(updated)


@router.delete("/v2/sessions/{session_id}/sets/{set_id}", status_code=status.HTTP_204_NO_CONTENT)
def v2_delete_set(
    session_id: int,
    set_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    fe.delete_set(db, user, session_id, set_id)
    _emit_fitness_change(f"Deleted set #{set_id}")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v2/sessions/{session_id}/finish")
def v2_finish_session(
    session_id: int,
    data: SessionFinishIn | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    body = data or SessionFinishIn()
    finished = fe.finish_session(
        db,
        user,
        session_id,
        notes=body.notes,
        ended_at=body.ended_at,
        duration_s=body.duration_s,
        sync_brain=body.sync_brain,
    )
    _emit_fitness_change(f"Finished workout session: {finished['title']}")
    return egress_redact(finished)


@router.get("/v2/sessions")
def v2_list_sessions(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status", max_length=24),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    return egress_redact(fe.list_sessions(db, user, limit=limit, offset=offset, status=status_filter))


@router.get("/v2/analytics/muscle-map")
def v2_muscle_map(
    window_days: int = Query(7, ge=1, le=90),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    return egress_redact(fe.compute_muscle_map(db, user, window_days=window_days))


@router.get("/v2/analytics/overview")
def v2_overview(
    days: int = Query(365, ge=7, le=365),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    return egress_redact(fe.compute_overview_stats(db, user, days=days))


@router.get("/v2/body-weight")
def v2_get_body_weight(
    limit: int = Query(180, ge=1, le=730),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    return egress_redact(fe.list_body_weight(db, user, limit=limit))


@router.post("/v2/body-weight", status_code=status.HTTP_201_CREATED)
def v2_log_body_weight(
    data: BodyWeightIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    entry = fe.log_body_weight(db, user, **data.model_dump())
    _emit_fitness_change(f"Logged body weight: {entry['weight_kg']} kg")
    return egress_redact(entry)


@router.post("/v2/quick-log")
def v2_quick_log(
    data: QuickLogIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    res = fe.parse_freeform_workout(
        db,
        user,
        data.text,
        commit=data.commit,
        title=data.title,
        session_kind=data.session_kind,
    )
    if data.commit and res.get("committed"):
        _emit_fitness_change(f"Quick-logged workout ({res['parsed_count']} exercises, {res['total_sets']} sets)")
    return egress_redact(res)


@router.post("/v2/import/csv")
def v2_import_csv(
    data: CsvImportIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        res = fe.import_workout_csv(db, user, data.csv_text, fmt=data.format)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_fitness_change(
        f"Imported {res['sessions_imported']} workout sessions ({res['sets_imported']} sets) from {res['detected_format']} CSV"
    )
    return egress_redact(res)


# ---------------------------------------------------------------------------
# Legacy v1 Workout Plan Endpoints (100% Backward Compatible)
# ---------------------------------------------------------------------------


@router.get("", response_model=list[WorkoutOut])
def list_workouts(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """All plans in week order, with today's ticks."""
    return ws.list_workouts(db, user)


@router.post("", response_model=WorkoutOut, status_code=status.HTTP_201_CREATED)
def create_workout(data: WorkoutIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return ws.create(db, user, data)


@router.patch("/{workout_id}", response_model=WorkoutOut)
def update_workout(workout_id: int, data: WorkoutPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return ws.update(db, user, workout_id, data)


@router.delete("/{workout_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_workout(workout_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ws.delete(db, user, workout_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{workout_id}/exercises/{exercise_id}", response_model=WorkoutOut)
def update_exercise(
    workout_id: int,
    exercise_id: int,
    data: ExerciseUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Quick edits at the gym, e.g. a new weight."""
    return ws.update_exercise(db, user, workout_id, exercise_id, data)


@router.post("/{workout_id}/exercises/{exercise_id}/check", response_model=WorkoutOut)
def check_exercise(
    workout_id: int,
    exercise_id: int,
    data: ExerciseCheck | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    data = data or ExerciseCheck()
    return ws.check(db, user, workout_id, exercise_id, done=data.done, day=data.day)
