"""Gym workout plans by weekday, their exercises, and per-day exercise tick-offs.

Sets/reps, time and weight are free text because people write them many ways
("4x5-8", "2-3x20", "7.5x2", "45s").
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Workout(Base):
    __tablename__ = "workouts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    # e.g. "Chest, Shoulders, Triceps"
    focus: Mapped[str | None] = mapped_column(String(160), default=None)
    # Same format as routines: "Sun" or "Mon,Thu". Empty = not tied to a day.
    days_of_week: Mapped[str] = mapped_column(String(64), default="")
    # e.g. "75-85 min"
    duration: Mapped[str | None] = mapped_column(String(40), default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), server_default=func.now()
    )

    exercises = relationship(
        "WorkoutExercise",
        back_populates="workout",
        cascade="all, delete-orphan",
        order_by="WorkoutExercise.position",
    )

    @property
    def days(self) -> list[str]:
        return [d.strip() for d in (self.days_of_week or "").split(",") if d.strip()]


class WorkoutExercise(Base):
    __tablename__ = "workout_exercises"

    id: Mapped[int] = mapped_column(primary_key=True)
    workout_id: Mapped[int] = mapped_column(ForeignKey("workouts.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(120))
    sets_reps: Mapped[str | None] = mapped_column(String(40), default=None)
    time: Mapped[str | None] = mapped_column(String(40), default=None)
    muscles: Mapped[str | None] = mapped_column(String(160), default=None)
    weight: Mapped[str | None] = mapped_column(String(40), default=None)
    notes: Mapped[str | None] = mapped_column(String(255), default=None)

    workout = relationship("Workout", back_populates="exercises")


class WorkoutLog(Base):
    """An exercise ticked off on a given (local) day."""

    __tablename__ = "workout_logs"
    __table_args__ = (UniqueConstraint("exercise_id", "day", name="uq_workout_log_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    workout_id: Mapped[int] = mapped_column(ForeignKey("workouts.id", ondelete="CASCADE"), index=True)
    exercise_id: Mapped[int] = mapped_column(ForeignKey("workout_exercises.id", ondelete="CASCADE"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())


# ---------------------------------------------------------------------------
# Fitness v2 Additive Schema Models (zero mutations to legacy tables)
# ---------------------------------------------------------------------------


class FitnessExercise(Base):
    """Built-in seeded catalog + user-created custom exercises."""

    __tablename__ = "fitness_exercises"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, default=None)
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(140), index=True)
    aliases_json: Mapped[str] = mapped_column(Text, default="[]")
    kind: Mapped[str] = mapped_column(String(24), default="strength", index=True)  # strength|timed|cardio|mobility
    equipment: Mapped[str] = mapped_column(String(40), default="bodyweight", index=True)
    primary_muscles_json: Mapped[str] = mapped_column(Text, default="[]")
    secondary_muscles_json: Mapped[str] = mapped_column(Text, default="[]")
    default_rest_s: Mapped[int] = mapped_column(Integer, default=60)
    instructions_short: Mapped[str | None] = mapped_column(Text, default=None)
    is_custom: Mapped[int] = mapped_column(Integer, default=0, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())


class FitnessRoutine(Base):
    """Structured workout routine supporting weekday or A->B->C rotation schedules."""

    __tablename__ = "fitness_routines"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(Text, default=None)
    schedule_mode: Mapped[str] = mapped_column(String(24), default="rotation")  # weekday|rotation
    weekdays_json: Mapped[str] = mapped_column(Text, default="[]")  # e.g. [0, 2, 4] (Mon=0..Sun=6)
    rotation_order: Mapped[int] = mapped_column(Integer, default=0)
    progression_rule_json: Mapped[str] = mapped_column(Text, default="{}")
    is_active: Mapped[int] = mapped_column(Integer, default=1, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), server_default=func.now()
    )

    exercises = relationship(
        "FitnessRoutineExercise",
        back_populates="routine",
        cascade="all, delete-orphan",
        order_by="FitnessRoutineExercise.position",
    )


class FitnessRoutineExercise(Base):
    """Ordered exercise slot inside a FitnessRoutine."""

    __tablename__ = "fitness_routine_exercises"

    id: Mapped[int] = mapped_column(primary_key=True)
    routine_id: Mapped[int] = mapped_column(ForeignKey("fitness_routines.id", ondelete="CASCADE"), index=True)
    exercise_slug: Mapped[str] = mapped_column(String(120), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    target_sets: Mapped[int] = mapped_column(Integer, default=3)
    target_reps_min: Mapped[int | None] = mapped_column(Integer, default=8)
    target_reps_max: Mapped[int | None] = mapped_column(Integer, default=12)
    target_duration_s: Mapped[int | None] = mapped_column(Integer, default=None)
    rest_seconds: Mapped[int] = mapped_column(Integer, default=60)
    superset_group: Mapped[str | None] = mapped_column(String(24), default=None)
    progression_override_json: Mapped[str | None] = mapped_column(Text, default=None)

    routine = relationship("FitnessRoutine", back_populates="exercises")


class FitnessSession(Base):
    """Recorded workout session (in_progress, completed, or cancelled)."""

    __tablename__ = "fitness_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    routine_id: Mapped[int | None] = mapped_column(
        ForeignKey("fitness_routines.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(140))
    session_kind: Mapped[str] = mapped_column(String(24), default="strength")  # strength|yoga|cardio|mixed
    started_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now(), index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    duration_s: Mapped[int | None] = mapped_column(Integer, default=None)
    total_volume_kg: Mapped[float] = mapped_column(Float, default=0.0)
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[str] = mapped_column(String(24), default="in_progress", index=True)  # in_progress|completed|cancelled

    sets = relationship(
        "FitnessSet",
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="FitnessSet.id",
    )


class FitnessSet(Base):
    """Individual logged set within a FitnessSession."""

    __tablename__ = "fitness_sets"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("fitness_sessions.id", ondelete="CASCADE"), index=True)
    exercise_slug: Mapped[str] = mapped_column(String(120), index=True)
    set_order: Mapped[int] = mapped_column(Integer, default=1)
    set_type: Mapped[str] = mapped_column(String(24), default="working")  # warmup|working|superset|dropset|rest_pause
    superset_group: Mapped[str | None] = mapped_column(String(24), default=None)
    weight_kg: Mapped[float | None] = mapped_column(Float, default=None)
    reps: Mapped[int | None] = mapped_column(Integer, default=None)
    duration_s: Mapped[int | None] = mapped_column(Integer, default=None)
    distance_km: Mapped[float | None] = mapped_column(Float, default=None)
    speed_kph: Mapped[float | None] = mapped_column(Float, default=None)
    rpe: Mapped[float | None] = mapped_column(Float, default=None)
    rir: Mapped[float | None] = mapped_column(Float, default=None)
    is_completed: Mapped[int] = mapped_column(Integer, default=1)
    is_pr: Mapped[int] = mapped_column(Integer, default=0)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    session = relationship("FitnessSession", back_populates="sets")


class FitnessBodyMetric(Base):
    """Daily body-weight and composition tracking."""

    __tablename__ = "fitness_body_metrics"
    __table_args__ = (UniqueConstraint("user_id", "recorded_date", name="uq_fitness_body_metric_user_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    recorded_date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    weight_kg: Mapped[float] = mapped_column(Float)
    target_weight_kg: Mapped[float | None] = mapped_column(Float, default=None)
    body_fat_pct: Mapped[float | None] = mapped_column(Float, default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), server_default=func.now()
    )


FITNESS_V2_TABLES = (
    FitnessExercise.__table__,
    FitnessRoutine.__table__,
    FitnessRoutineExercise.__table__,
    FitnessSession.__table__,
    FitnessSet.__table__,
    FitnessBodyMetric.__table__,
)


def ensure_fitness_v2_tables(bind) -> None:
    """Idempotently create Fitness v2 tables via CREATE TABLE IF NOT EXISTS (safe on existing iris.db)."""
    if bind is None:
        return
    Base.metadata.create_all(bind=bind, tables=list(FITNESS_V2_TABLES), checkfirst=True)
