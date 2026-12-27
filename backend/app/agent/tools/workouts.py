"""Workout tools: IRIS can save plans (e.g. pasted from Notion), read today's, and update weights."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agent.tools.actions import _with_id, make_tool
from app.agent.tools.base import Tool
from app.core.egress_safety import egress_redact
from app.core.errors import NotFoundError
from app.schemas.workout import ExerciseUpdate, WorkoutIn, WorkoutPatch
from app.services import fitness_engine as fe
from app.services import workout_service as ws
from app.services.event_bus import emit_state_changed


class _Which(BaseModel):
    workout_id: int | None = Field(None, description="Workout id")
    workout: str | None = Field(None, description="Or its name, e.g. 'CST'")


class _GetParams(BaseModel):
    today_only: bool = Field(False, description="Only today's workout(s)")


class _ExerciseEdit(_Which, ExerciseUpdate):
    exercise: str = Field(..., description="Exercise name to change, e.g. 'bench press'")


class _ExerciseCheck(_Which):
    exercises: list[str] = Field(..., min_length=1, description="Exercise names to mark")
    done: bool = True


def _resolve(db, user, workout_id, workout):
    if workout_id:
        return workout_id
    w = ws.find(db, user, workout or "")
    if w is None:
        raise NotFoundError(f"No workout called '{workout}'.")
    return w.id


def _get(db, user, today_only=False):
    plans = ws.todays(db, user) if today_only else ws.list_workouts(db, user)
    names = ", ".join(f"{w.name} ({w.days_of_week or 'any day'})" for w in plans)
    return plans, (f"{len(plans)} workout(s): {names}" if plans else "No workouts saved")


def _save(db, user, **p):
    w = ws.create(db, user, WorkoutIn(**p))
    return w, f"Saved workout #{w.id}: {w.name} with {len(w.exercises)} exercises ({w.days_of_week or 'any day'})"


def _update(db, user, workout_id, **p):
    w = ws.update(db, user, workout_id, WorkoutPatch(**p))
    return w, f"Updated workout #{w.id}: {w.name}"


def _edit_exercise(db, user, exercise, workout_id=None, workout=None, **p):
    wid = _resolve(db, user, workout_id, workout)
    plan = next(w for w in ws.list_workouts(db, user) if w.id == wid)
    ex = ws.find_exercise(plan, exercise)
    if ex is None:
        raise NotFoundError(f"No exercise like '{exercise}' in {plan.name}.")
    w = ws.update_exercise(db, user, wid, ex.id, ExerciseUpdate(**p))
    changed = ", ".join(f"{k} {v}" for k, v in p.items())
    return w, f"{ex.name}: {changed}"


def _check(db, user, exercises, workout_id=None, workout=None, done=True):
    wid = _resolve(db, user, workout_id, workout) if (workout_id or workout) else None
    if wid is None:
        today = ws.todays(db, user)
        if not today:
            raise NotFoundError("No workout is planned for today; say which workout.")
        wid = today[0].id
    plan = next(w for w in ws.list_workouts(db, user) if w.id == wid)
    marked, missing = [], []
    for name in exercises:
        ex = ws.find_exercise(plan, name)
        if ex is None:
            missing.append(name)
            continue
        plan = ws.check(db, user, wid, ex.id, done=done)
        marked.append(ex.name)
    note = f"; not found: {', '.join(missing)}" if missing else ""
    return plan, f"{plan.name}: {plan.done_count}/{len(plan.exercises)} done{note}"


class _FitnessTodayParams(BaseModel):
    pass


class _QuickLogParams(BaseModel):
    text: str = Field(
        ...,
        min_length=1,
        max_length=4000,
        description="Freeform workout log, e.g. 'incline db press 6kg 3x12, lateral raises 4kg 3x15, plank 60s'",
    )
    commit: bool = Field(True, description="Save immediately as a completed session (false for preview only)")
    title: str | None = Field(None, max_length=140, description="Optional workout title")
    session_kind: Literal["strength", "yoga", "cardio", "mixed"] | None = Field(None)


class _FitnessAnalyticsParams(BaseModel):
    window_days: int = Field(7, ge=1, le=90, description="Lookback window for muscle balance and strength trends")
    include_overview: bool = Field(True, description="Include streaks, weekly volume, PR leaderboard, and body weight")


class _ManageRoutineParams(BaseModel):
    action: Literal["list", "create", "update", "delete"] = Field("list")
    routine_id: int | None = Field(None, ge=1)
    name: str | None = Field(None, max_length=120)
    description: str | None = Field(None, max_length=600)
    schedule_mode: Literal["weekday", "rotation"] | None = Field(None)
    weekdays: list[int] | None = Field(None, description="Weekday ints 0=Mon..6=Sun")
    rotation_order: int | None = Field(None, ge=0, le=100)
    progression_rule: dict[str, Any] | None = Field(None)
    is_active: bool | None = Field(None)
    exercises: list[dict[str, Any]] | None = Field(None)


class _LogBodyWeightParams(BaseModel):
    weight_kg: float = Field(..., gt=10, le=400, description="Current body weight in kg")
    recorded_date: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    target_weight_kg: float | None = Field(None, gt=10, le=400)
    body_fat_pct: float | None = Field(None, ge=2, le=70)
    notes: str | None = Field(None, max_length=400)


def _fitness_today(db, user):
    data = egress_redact(fe.resolve_today_routine(db, user))
    routine = data.get("routine")
    targets = data.get("targets") or []
    if routine:
        top_hints = "; ".join(f"{t['exercise_name']}: {t['reason']}" for t in targets[:3])
        summary = f"Today's routine is {routine['name']} ({data['selection_reason']}). {top_hints}".strip()
    else:
        summary = data.get("selection_reason") or "No active Fitness v2 routine configured."
    data["spoken_summary"] = summary
    return data, summary


def _quick_log(db, user, text, commit=True, title=None, session_kind=None):
    res = fe.parse_freeform_workout(db, user, text, commit=commit, title=title, session_kind=session_kind)
    safe = egress_redact(res)
    if commit and safe.get("committed"):
        sess = safe.get("session") or {}
        prs = sess.get("prs") or []
        pr_note = f" with {len(prs)} new PR(s)" if prs else ""
        summary = (
            f"Logged {safe['parsed_count']} exercise(s) ({safe['total_sets']} sets, "
            f"{sess.get('total_volume_kg', 0)} kg volume){pr_note}."
        )
        emit_state_changed(["workouts", "fitness"], source="agent_tool", summary=summary)
    else:
        summary = f"Parsed {safe['parsed_count']} exercise(s) ({safe['total_sets']} sets) in preview mode."
    safe["spoken_summary"] = summary
    return safe, summary


def _fitness_analytics(db, user, window_days=7, include_overview=True):
    muscle_map = fe.compute_muscle_map(db, user, window_days=window_days)
    payload: dict[str, Any] = {"muscle_map": muscle_map}
    under = muscle_map["summary"]["undertrained_muscles"]
    fatigued = muscle_map["summary"]["fatigued_muscles"]
    parts = [f"Muscle analytics ({window_days}d)"]
    if fatigued:
        parts.append(f"fatigued: {', '.join(fatigued[:4])}")
    else:
        parts.append("no muscles heavily fatigued")
    if under:
        parts.append(f"undertrained: {', '.join(under[:4])}")
    if include_overview:
        overview = fe.compute_overview_stats(db, user, days=365)
        payload["overview"] = overview
        parts.append(f"streak {overview['current_streak']}d, {overview['total_sessions']} total sessions")
    summary = "; ".join(parts) + "."
    safe = egress_redact(payload)
    safe["spoken_summary"] = summary
    return safe, summary


def _manage_routine(
    db,
    user,
    action="list",
    routine_id=None,
    name=None,
    description=None,
    schedule_mode=None,
    weekdays=None,
    rotation_order=None,
    progression_rule=None,
    is_active=None,
    exercises=None,
):
    if action == "list":
        items = fe.list_routines(db, user)
        names = ", ".join(r["name"] for r in items) if items else "none"
        summary = f"{len(items)} fitness routine(s): {names}."
        return egress_redact({"count": len(items), "items": items, "spoken_summary": summary}), summary
    if action == "create":
        if not name:
            raise ValueError("Routine name is required to create a routine.")
        created = fe.create_routine(
            db,
            user,
            name=name,
            description=description,
            schedule_mode=schedule_mode or "rotation",
            weekdays=weekdays,
            rotation_order=rotation_order or 0,
            progression_rule=progression_rule,
            is_active=True if is_active is None else is_active,
            exercises=exercises,
            sync_brain=True,
        )
        summary = f"Created fitness routine '{created['name']}' ({created['schedule_mode']}) with {len(created['exercises'])} exercises."
        emit_state_changed(["workouts", "fitness"], source="agent_tool", summary=summary)
        created["spoken_summary"] = summary
        return egress_redact(created), summary
    if action == "update":
        if routine_id is None:
            raise ValueError("routine_id is required to update a routine.")
        updated = fe.update_routine(
            db,
            user,
            routine_id,
            name=name,
            description=description,
            schedule_mode=schedule_mode,
            weekdays=weekdays,
            rotation_order=rotation_order,
            progression_rule=progression_rule,
            is_active=is_active,
            exercises=exercises,
            sync_brain=True,
        )
        summary = f"Updated fitness routine '{updated['name']}'."
        emit_state_changed(["workouts", "fitness"], source="agent_tool", summary=summary)
        updated["spoken_summary"] = summary
        return egress_redact(updated), summary
    if action == "delete":
        if routine_id is None:
            raise ValueError("routine_id is required to delete a routine.")
        fe.delete_routine(db, user, routine_id)
        summary = f"Deleted fitness routine #{routine_id}."
        emit_state_changed(["workouts", "fitness"], source="agent_tool", summary=summary)
        return {"deleted": routine_id, "spoken_summary": summary}, summary
    raise ValueError(f"Unsupported routine action '{action}'.")


def _log_weight(db, user, weight_kg, recorded_date=None, target_weight_kg=None, body_fat_pct=None, notes=None):
    entry = fe.log_body_weight(
        db,
        user,
        weight_kg=weight_kg,
        recorded_date=recorded_date,
        target_weight_kg=target_weight_kg,
        body_fat_pct=body_fat_pct,
        notes=notes,
        sync_brain=True,
    )
    target_note = f" (target {entry['target_weight_kg']} kg)" if entry.get("target_weight_kg") else ""
    summary = f"Logged body weight {entry['weight_kg']} kg for {entry['recorded_date']}{target_note}."
    emit_state_changed(["workouts", "fitness"], source="agent_tool", summary=summary)
    entry["spoken_summary"] = summary
    return egress_redact(entry), summary


def _delete(db, user, workout_id):
    ws.delete(db, user, workout_id)
    return {"deleted": workout_id}, f"Deleted workout #{workout_id}"


def workout_tools() -> list[Tool]:
    return [
        make_tool(
            name="get_workouts",
            description="The user's gym workout plans (exercises, sets x reps, weights, muscles), with today's ticks.",
            params=_GetParams,
            run=_get,
            read_only=True,
        ),
        make_tool(
            name="save_workout",
            description=(
                "Save a new workout plan, e.g. from a table the user pasted (Notion etc.): name like 'CST', focus "
                "'Chest, Shoulders, Triceps', days_of_week 'Sun', duration '75-85 min', and every exercise with "
                "sets_reps, time, muscles, weight exactly as written. Use update_workout to change an existing one."
            ),
            params=WorkoutIn,
            run=_save,
            read_only=False,
        ),
        make_tool(
            name="update_workout",
            description="Change a workout's details; passing exercises replaces the whole exercise list.",
            params=_with_id(WorkoutPatch, "workout_id", "workout"),
            run=_update,
            read_only=False,
        ),
        make_tool(
            name="update_exercise",
            description="Change one exercise in a workout by name, e.g. new weight '10x2' or sets_reps '4x6'.",
            params=_ExerciseEdit,
            run=_edit_exercise,
            read_only=False,
        ),
        make_tool(
            name="check_exercises",
            description="Mark exercises done (or undone) in today's workout, by name.",
            params=_ExerciseCheck,
            run=_check,
            read_only=False,
        ),
        make_tool(
            name="delete_workout",
            description="Delete a workout plan.",
            params=_with_id(BaseModel, "workout_id", "workout"),
            run=_delete,
            read_only=False,
            destructive=True,
        ),
        # Native IRIS Fitness v2 unified tools
        make_tool(
            name="get_fitness_today",
            description="Get today's recommended Fitness v2 routine (weekday or A->B->C rotation), progression targets, stall/deload flags, and active session.",
            params=_FitnessTodayParams,
            run=_fitness_today,
            read_only=True,
        ),
        make_tool(
            name="quick_log_workout",
            description="Parse natural text/voice workout logs (e.g. 'incline db press 6kg 3x12, plank 60s'), commit sets, detect PRs, and sync milestones.",
            params=_QuickLogParams,
            run=_quick_log,
            read_only=False,
        ),
        make_tool(
            name="get_fitness_analytics",
            description="Get 3-mode muscle map (balance, fatigue, strength), streaks, weekly volume, PR leaderboard, and body weight trend.",
            params=_FitnessAnalyticsParams,
            run=_fitness_analytics,
            read_only=True,
        ),
        make_tool(
            name="manage_fitness_routine",
            description="List, create, update, or delete Fitness v2 routines (weekday or rotation schedules with progression rules).",
            params=_ManageRoutineParams,
            run=_manage_routine,
            read_only=False,
        ),
        make_tool(
            name="log_body_weight",
            description="Log body weight (and optional target weight or body fat %) with milestone tracking.",
            params=_LogBodyWeightParams,
            run=_log_weight,
            read_only=False,
        ),
    ]
