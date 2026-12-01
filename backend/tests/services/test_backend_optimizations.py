"""Targeted unit tests proving N+1 query elimination and context cache invalidation."""

from __future__ import annotations

from datetime import timedelta
import time

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.agent.agent import _USER_CONTEXT_CACHE
from app.core.security import get_current_user
from app.intelligence.priority_engine import rank_tasks
from app.models.enums import LifeArea, TaskPriority, TransactionKind
from app.schemas.finance import TransactionCreate
from app.schemas.goal import GoalCreate
from app.schemas.habit import HabitCreate
from app.schemas.task import TaskCreate
from app.schemas.time_block import TimeBlockCreate
from app.schemas.workout import ExerciseIn, WorkoutIn
from app.services import finance_service, goal_service, habit_service, schedule_service, task_service, workout_service
from app.utils.datetime import utcnow


def _count_sql_queries(db: Session, fn):
    queries: list[str] = []
    engine = db.get_bind()

    def _listener(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", _listener)
    return result, len(queries)


def test_rank_tasks_avoids_n_plus_1_goal_queries(db: Session, user_id: int):
    goals = [
        goal_service.create_goal(
            db,
            user_id,
            GoalCreate(name=f"Goal {i}", area=LifeArea.STARTUP, target_value=10, current_value=5),
        )
        for i in range(8)
    ]
    tasks = [
        task_service.create_task(
            db,
            user_id,
            TaskCreate(
                title=f"Startup task {i}",
                area=LifeArea.STARTUP,
                priority=TaskPriority.HIGH,
                goal_id=goals[i % len(goals)].id,
            ),
        )
        for i in range(16)
    ]

    ranked, q_count = _count_sql_queries(db, lambda: rank_tasks(db, tasks))
    assert len(ranked) == 16
    # Single IN-clause preload for all 8 goals (was 16 separate SELECTs).
    assert q_count <= 2


def test_list_habits_avoids_n_plus_1_log_queries(db: Session, user_id: int):
    user = get_current_user(db)
    for i in range(10):
        h = habit_service.create(db, user, HabitCreate(name=f"Habit {i}", days_of_week="Mon,Tue,Wed,Thu,Fri,Sat,Sun"))
        habit_service.check(db, user, h.id, done=True)

    rows, q_count = _count_sql_queries(db, lambda: habit_service.list_habits(db, user))
    assert len(rows) == 10
    assert all(r.done_today for r in rows)
    # 1 query for habits + 1 batch query for habit_logs (was 1 + 10).
    assert q_count <= 2


def test_list_workouts_avoids_n_plus_1_queries(db: Session, user_id: int):
    user = get_current_user(db)
    for i in range(6):
        w = workout_service.create(
            db,
            user,
            WorkoutIn(
                name=f"Workout {i}",
                days_of_week="Mon,Wed,Fri",
                exercises=[ExerciseIn(name=f"Lift {i}A"), ExerciseIn(name=f"Lift {i}B")],
            ),
        )
        workout_service.check(db, user, w.id, w.exercises[0].id, done=True)

    db.expire_all()
    _ = user.timezone
    rows, q_count = _count_sql_queries(db, lambda: workout_service.list_workouts(db, user))
    assert len(rows) == 6
    assert all(r.done_count == 1 for r in rows)
    # 1 workouts + 1 selectinload(exercises) + 1 today logs + 1 grouped max day = 4 queries (was 1 + 3*6 = 19).
    assert q_count <= 4


def test_rest_service_mutations_invalidate_user_context_cache(db: Session, user_id: int):
    user = get_current_user(db)

    def _seed_cache():
        _USER_CONTEXT_CACHE[user.id] = (time.monotonic(), {"stale": True}, {}, {})

    _seed_cache()
    t = task_service.create_task(db, user.id, TaskCreate(title="Ship feature"))
    assert user.id not in _USER_CONTEXT_CACHE

    _seed_cache()
    task_service.complete_task(db, user.id, t.id, actual_duration=20)
    assert user.id not in _USER_CONTEXT_CACHE

    _seed_cache()
    goal_service.create_goal(db, user.id, GoalCreate(name="Close 5 customers", area=LifeArea.STARTUP))
    assert user.id not in _USER_CONTEXT_CACHE

    _seed_cache()
    now = utcnow()
    schedule_service.create_time_block(
        db,
        user.id,
        TimeBlockCreate(start_time=now, end_time=now + timedelta(minutes=30)),
    )
    assert user.id not in _USER_CONTEXT_CACHE

    _seed_cache()
    habit_service.create(db, user, HabitCreate(name="Morning Yoga"))
    assert user.id not in _USER_CONTEXT_CACHE

    _seed_cache()
    finance_service.create_transaction(
        db,
        user,
        TransactionCreate(kind=TransactionKind.EXPENSE, amount=120, category="Food & Dining"),
    )
    assert user.id not in _USER_CONTEXT_CACHE
