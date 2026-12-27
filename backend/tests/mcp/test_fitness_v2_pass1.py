"""Offline verification suite for Native IRIS Fitness v2 — Pass 1.

Uses isolated tmp_path SQLite DBs, zero live LLM calls, and zero writes to live iris.db.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.agent.action_bus import UnifiedActionBus
from app.agent.registry import default_registry
from app.core.config import settings
from app.core.database import Base, get_db
from app.main import create_app
from app.mcp.bridges import ensure_self_anchor
from app.mcp.invariants import assert_graph_invariants, capture_graph_stats
from app.models.knowledge_brain import KBNode
from app.models.user import User
from app.models.workout import (
    FitnessExercise,
    Workout,
    WorkoutExercise,
    WorkoutLog,
)
from app.services import fitness_engine as fe
from app.services.event_bus import event_bus


def _make_isolated_db(tmp_path, name: str = "fitness_v2.db"):
    db_file = tmp_path / name
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with SessionLocal() as db:
        user = User(name="Kirtan", email="kirtan@local.test", timezone="Asia/Kolkata")
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
    return engine, SessionLocal, user


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.get_effective_api_token()}"}


def _make_client(SessionLocal):
    app = create_app()

    def _override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. Exercise Catalog & Fuzzy Search + Custom Exercise CRUD
# ---------------------------------------------------------------------------


def test_catalog_seeding_taxonomy_and_fuzzy_search(tmp_path):
    _engine, SessionLocal, user = _make_isolated_db(tmp_path, "catalog.db")
    with SessionLocal() as db:
        fe.ensure_fitness_ready(db)
        all_ex = db.query(FitnessExercise).all()
        assert len(all_ex) >= 140
        slugs = [e.slug for e in all_ex]
        assert len(slugs) == len(set(slugs))

        covered_primary = set()
        for e in all_ex:
            assert e.kind in fe.VALID_EXERCISE_KINDS
            prim = fe._json_loads(e.primary_muscles_json, [])
            sec = fe._json_loads(e.secondary_muscles_json, [])
            assert set(prim) <= fe.CANONICAL_MUSCLE_SET
            assert set(sec) <= fe.CANONICAL_MUSCLE_SET
            covered_primary.update(prim)
        assert covered_primary == fe.CANONICAL_MUSCLE_SET

        # Typo-forgiving fuzzy searches
        hits_press = fe.search_exercises(db, user, query="inclne db pres")
        assert hits_press and hits_press[0]["slug"] == "incline-dumbbell-press"

        hits_yoga = fe.search_exercises(db, user, query="surya namaskr", kind="mobility")
        assert hits_yoga and hits_yoga[0]["slug"] == "surya-namaskar"

        hits_obliques = fe.search_exercises(db, user, muscle="obliques", equipment="cable")
        assert any(h["slug"] == "cable-woodchopper" for h in hits_obliques)

        # Idempotent re-seed does not duplicate
        inserted_again = fe.seed_exercise_catalog(db)
        assert inserted_again == 0


# ---------------------------------------------------------------------------
# 2. Additive Schema Upgrade Safety on Legacy DB
# ---------------------------------------------------------------------------


def test_additive_schema_upgrade_preserves_legacy_workouts(tmp_path):
    db_file = tmp_path / "legacy_upgrade.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    # Create ONLY legacy user + workout tables
    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, Workout.__table__, WorkoutExercise.__table__, WorkoutLog.__table__],
    )
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with SessionLocal() as db:
        u = User(name="Kirtan", email="kirtan@legacy.test", timezone="Asia/Kolkata")
        db.add(u)
        db.commit()
        db.refresh(u)

        w = Workout(user_id=u.id, name="Legacy CST", focus="Chest", days_of_week="Sun")
        w.exercises.append(WorkoutExercise(position=0, name="Bench Press", sets_reps="4x6", weight="60"))
        db.add(w)
        db.commit()

        # Run additive bootstrap
        fe.ensure_fitness_ready(db)
        tables = set(inspect(engine).get_table_names())
        expected_v2 = {
            "fitness_exercises",
            "fitness_routines",
            "fitness_routine_exercises",
            "fitness_sessions",
            "fitness_sets",
            "fitness_body_metrics",
        }
        assert expected_v2 <= tables

        # Legacy workout row is 100% preserved
        legacy_rows = db.query(Workout).all()
        assert len(legacy_rows) == 1
        assert legacy_rows[0].name == "Legacy CST"
        assert legacy_rows[0].exercises[0].weight == "60"


# ---------------------------------------------------------------------------
# 3. Smart Next-Routine Picker (Weekday & A->B->C Rotation)
# ---------------------------------------------------------------------------


def test_smart_today_routine_rotation_and_weekday(tmp_path):
    _engine, SessionLocal, user = _make_isolated_db(tmp_path, "rotation.db")
    with SessionLocal() as db:
        r_a = fe.create_routine(
            db, user, name="Push A", schedule_mode="rotation", rotation_order=0,
            exercises=[{"exercise_slug": "incline-dumbbell-press", "target_sets": 3, "target_reps_min": 8, "target_reps_max": 12}],
        )
        r_b = fe.create_routine(
            db, user, name="Pull B", schedule_mode="rotation", rotation_order=1,
            exercises=[{"exercise_slug": "lat-pulldown", "target_sets": 3, "target_reps_min": 8, "target_reps_max": 12}],
        )
        r_c = fe.create_routine(
            db, user, name="Legs C", schedule_mode="rotation", rotation_order=2,
            exercises=[{"exercise_slug": "barbell-back-squat", "target_sets": 3, "target_reps_min": 6, "target_reps_max": 8}],
        )

        # First day picks A
        t1 = fe.resolve_today_routine(db, user, today=date(2026, 12, 21))
        assert t1["routine"]["id"] == r_a["id"]

        # Complete A on Monday -> skip Tuesday -> Wednesday still picks B
        s1 = fe.start_session(db, user, routine_id=r_a["id"], started_at=datetime(2026, 12, 21, 9, 0))
        fe.add_set(db, user, s1["id"], exercise_slug="incline-dumbbell-press", weight_kg=6.0, reps=12)
        fe.finish_session(db, user, s1["id"], ended_at=datetime(2026, 12, 21, 9, 45), sync_brain=False)

        t2 = fe.resolve_today_routine(db, user, today=date(2026, 12, 23))
        assert t2["routine"]["id"] == r_b["id"]

        # Complete B -> picks C
        s2 = fe.start_session(db, user, routine_id=r_b["id"], started_at=datetime(2026, 12, 23, 9, 0))
        fe.add_set(db, user, s2["id"], exercise_slug="lat-pulldown", weight_kg=35.0, reps=10)
        fe.finish_session(db, user, s2["id"], ended_at=datetime(2026, 12, 23, 9, 40), sync_brain=False)

        t3 = fe.resolve_today_routine(db, user, today=date(2026, 12, 24))
        assert t3["routine"]["id"] == r_c["id"]

        # Complete C -> wraps back to A
        s3 = fe.start_session(db, user, routine_id=r_c["id"], started_at=datetime(2026, 12, 24, 9, 0))
        fe.add_set(db, user, s3["id"], exercise_slug="barbell-back-squat", weight_kg=60.0, reps=8)
        fe.finish_session(db, user, s3["id"], ended_at=datetime(2026, 12, 24, 9, 50), sync_brain=False)

        t4 = fe.resolve_today_routine(db, user, today=date(2026, 12, 26))
        assert t4["routine"]["id"] == r_a["id"]

        # Weekday routine takes precedence on its scheduled weekday (Sunday = 6)
        r_sun = fe.create_routine(
            db, user, name="Sunday Yoga", schedule_mode="weekday", weekdays=[6],
            exercises=[{"exercise_slug": "surya-namaskar", "target_sets": 2, "target_reps_min": None, "target_reps_max": None, "target_duration_s": 120}],
        )
        t_sun = fe.resolve_today_routine(db, user, today=date(2026, 12, 27))  # Sunday
        assert t_sun["routine"]["id"] == r_sun["id"]


# ---------------------------------------------------------------------------
# 4. Deterministic Progression Engine (All 4 Rules + Stall / Deload)
# ---------------------------------------------------------------------------


def test_progression_engine_all_four_rules_and_stall_deload(tmp_path):
    _engine, SessionLocal, user = _make_isolated_db(tmp_path, "progression.db")
    with SessionLocal() as db:
        routine = fe.create_routine(
            db,
            user,
            name="Progression Test",
            schedule_mode="rotation",
            progression_rule={"rule": "double_progression"},
            exercises=[
                {
                    "exercise_slug": "incline-dumbbell-press",
                    "target_sets": 3,
                    "target_reps_min": 8,
                    "target_reps_max": 12,
                    "progression_override": {"rule": "double_progression", "increment_kg": 2.0, "stall_sessions": 3},
                },
                {
                    "exercise_slug": "flat-barbell-bench-press",
                    "target_sets": 3,
                    "target_reps_min": 5,
                    "target_reps_max": 5,
                    "progression_override": {"rule": "linear", "increment_kg": 2.5},
                },
                {
                    "exercise_slug": "barbell-overhead-press",
                    "target_sets": 3,
                    "target_reps_min": 5,
                    "target_reps_max": 8,
                    "progression_override": {"rule": "greyskull_lp", "increment_kg": 2.5, "amrap_reps": 8},
                },
                {
                    "exercise_slug": "plank",
                    "target_sets": 2,
                    "target_reps_min": None,
                    "target_reps_max": None,
                    "target_duration_s": 60,
                    "progression_override": {"rule": "added_time", "increment_s": 10},
                },
            ],
        )

        # Log session where all 4 hit their top progression criteria
        s1 = fe.start_session(db, user, routine_id=routine["id"], started_at=datetime(2026, 12, 10, 10, 0))
        for _ in range(3):
            fe.add_set(db, user, s1["id"], exercise_slug="incline-dumbbell-press", weight_kg=6.0, reps=12)
            fe.add_set(db, user, s1["id"], exercise_slug="flat-barbell-bench-press", weight_kg=50.0, reps=5)
        fe.add_set(db, user, s1["id"], exercise_slug="barbell-overhead-press", weight_kg=30.0, reps=5)
        fe.add_set(db, user, s1["id"], exercise_slug="barbell-overhead-press", weight_kg=30.0, reps=5)
        fe.add_set(db, user, s1["id"], exercise_slug="barbell-overhead-press", weight_kg=30.0, reps=9)  # AMRAP >= 8
        for _ in range(2):
            fe.add_set(db, user, s1["id"], exercise_slug="plank", duration_s=60)
        fe.finish_session(db, user, s1["id"], ended_at=datetime(2026, 12, 10, 10, 45), sync_brain=False)

        nxt = fe.compute_next_targets(db, user, routine["id"])
        by_slug = {t["exercise_slug"]: t for t in nxt["targets"]}

        assert by_slug["incline-dumbbell-press"]["target_weight_kg"] == 8.0
        assert by_slug["incline-dumbbell-press"]["target_reps"] == 8
        assert "bump to 8 kg x 8" in by_slug["incline-dumbbell-press"]["reason"]

        assert by_slug["flat-barbell-bench-press"]["target_weight_kg"] == 52.5
        assert by_slug["barbell-overhead-press"]["target_weight_kg"] == 32.5
        assert by_slug["plank"]["target_duration_s"] == 70

        # Now log 3 stalled sessions on incline-dumbbell-press @ 6kg x 9 and 2 failed sessions on Greyskull OHP @ 32.5kg x 3
        for idx, day_num in enumerate((13, 16, 19)):
            s = fe.start_session(db, user, routine_id=routine["id"], started_at=datetime(2026, 12, day_num, 10, 0))
            for _ in range(3):
                fe.add_set(db, user, s["id"], exercise_slug="incline-dumbbell-press", weight_kg=6.0, reps=9)
            if idx >= 1:
                for _ in range(3):
                    fe.add_set(db, user, s["id"], exercise_slug="barbell-overhead-press", weight_kg=32.5, reps=3)
            fe.finish_session(db, user, s["id"], ended_at=datetime(2026, 12, day_num, 10, 40), sync_brain=False)

        stalled_nxt = fe.compute_next_targets(db, user, routine["id"])
        by_slug2 = {t["exercise_slug"]: t for t in stalled_nxt["targets"]}

        assert by_slug2["incline-dumbbell-press"]["stalled"] is True
        assert by_slug2["incline-dumbbell-press"]["deload_recommended"] is True
        assert by_slug2["incline-dumbbell-press"]["target_weight_kg"] == 5.5
        assert "deload 10%" in by_slug2["incline-dumbbell-press"]["reason"].lower()

        assert by_slug2["barbell-overhead-press"]["deload_recommended"] is True
        assert by_slug2["barbell-overhead-press"]["target_weight_kg"] == 29.0


# ---------------------------------------------------------------------------
# 5. 3-Mode Muscle Map Engine (Balance, Fatigue, Strength)
# ---------------------------------------------------------------------------


def test_muscle_map_balance_fatigue_and_strength(tmp_path):
    _engine, SessionLocal, user = _make_isolated_db(tmp_path, "muscle_map.db")
    ref_now = datetime(2026, 12, 27, 12, 0, 0)
    with SessionLocal() as db:
        # Session 1: 10 days ago (previous window) for strength volume trend comparison
        s_prev = fe.start_session(db, user, title="Old Push", started_at=ref_now - timedelta(days=10))
        fe.add_set(db, user, s_prev["id"], exercise_slug="flat-barbell-bench-press", weight_kg=40.0, reps=8, completed_at=ref_now - timedelta(days=10))
        fe.finish_session(db, user, s_prev["id"], ended_at=ref_now - timedelta(days=10), sync_brain=False)

        # Session 2: 12 hours ago with 1 warmup (excluded!) + 4 hard working bench sets (RPE 9.5) + 4 bicep curls
        t_recent = ref_now - timedelta(hours=12)
        s_rec = fe.start_session(db, user, title="Fresh Push/Arms", started_at=t_recent)
        fe.add_set(db, user, s_rec["id"], exercise_slug="flat-barbell-bench-press", set_type="warmup", weight_kg=20.0, reps=12, completed_at=t_recent)
        for _ in range(4):
            fe.add_set(db, user, s_rec["id"], exercise_slug="flat-barbell-bench-press", weight_kg=60.0, reps=10, rpe=9.5, completed_at=t_recent)
        for _ in range(4):
            fe.add_set(db, user, s_rec["id"], exercise_slug="dumbbell-bicep-curl", weight_kg=10.0, reps=12, rpe=9.0, completed_at=t_recent)
        fe.finish_session(db, user, s_rec["id"], ended_at=t_recent, sync_brain=False)

        mm = fe.compute_muscle_map(db, user, window_days=7, now=ref_now)
        assert len(mm["muscles"]) == 16
        bal = mm["modes"]["balance"]
        fat = mm["modes"]["fatigue"]
        strength = mm["modes"]["strength"]

        # Warmup excluded: 4 primary chest sets, 4*0.4 = 1.6 secondary triceps/front_delts sets
        assert bal["chest"]["effective_sets"] == 4.0
        assert bal["triceps"]["effective_sets"] == pytest.approx(1.6, rel=1e-3)
        assert bal["quads"]["effective_sets"] == 0.0
        assert bal["quads"]["undertrained"] is True

        # Half-life check: small muscle biceps = 36h, large compound chest = 54h
        assert fat["biceps"]["half_life_h"] == 36.0
        assert fat["chest"]["half_life_h"] == 54.0
        assert 0.0 < fat["chest"]["score"] <= 1.0
        assert fat["quads"]["status"] == "fresh"

        # Strength trend: chest volume grew from 320 kg -> 2400 kg -> improving; e1RM = 60*(1+10/30) = 80
        assert strength["chest"]["best_e1rm"] == 80.0
        assert strength["chest"]["trend"] == "improving"
        assert strength["quads"]["trend"] == "overdue"


# ---------------------------------------------------------------------------
# 6. REST API Endpoints, Auth 401, Live Session PRs, Quick-Log, CSV Import & WS Events
# ---------------------------------------------------------------------------


def test_rest_api_auth_session_lifecycle_quick_log_csv_and_events(tmp_path):
    _engine, SessionLocal, _user = _make_isolated_db(tmp_path, "rest_v2.db")
    client = _make_client(SessionLocal)
    headers = _auth_headers()

    # Global auth guardrail: unauthenticated returns 401
    assert client.get("/api/workouts/v2/exercises").status_code == 401
    assert client.get("/api/workouts/v2/today").status_code == 401
    assert client.post("/api/workouts/v2/quick-log", json={"text": "plank 60s"}).status_code == 401

    # Exercises search & custom creation
    r_ex = client.get("/api/workouts/v2/exercises?q=incline+db+press", headers=headers)
    assert r_ex.status_code == 200
    assert r_ex.json()["items"][0]["slug"] == "incline-dumbbell-press"

    r_custom = client.post(
        "/api/workouts/v2/exercises",
        headers=headers,
        json={
            "name": "Cable Face-Down Curl",
            "kind": "strength",
            "equipment": "cable",
            "primary_muscles": ["biceps"],
            "secondary_muscles": ["forearms"],
        },
    )
    assert r_custom.status_code == 201
    assert r_custom.json()["is_custom"] is True

    # Invalid muscle rejected with 422
    assert (
        client.post(
            "/api/workouts/v2/exercises",
            headers=headers,
            json={"name": "Bad Ex", "primary_muscles": ["wing_muscles"]},
        ).status_code
        == 422
    )

    # Session lifecycle + 3 PR types (max_weight, best_e1rm, best_duration_s)
    s = client.post("/api/workouts/v2/sessions/start", headers=headers, json={"title": "Upper A"}).json()
    st1 = client.post(
        f"/api/workouts/v2/sessions/{s['id']}/sets",
        headers=headers,
        json={"exercise_slug": "flat-barbell-bench-press", "weight_kg": 60.0, "reps": 8, "rpe": 8.0},
    ).json()
    assert st1["e1rm"] == 76.0
    st2 = client.post(
        f"/api/workouts/v2/sessions/{s['id']}/sets",
        headers=headers,
        json={"exercise_slug": "plank", "duration_s": 75},
    ).json()
    # Patch & delete a spare set
    st_del = client.post(
        f"/api/workouts/v2/sessions/{s['id']}/sets",
        headers=headers,
        json={"exercise_slug": "plank", "duration_s": 30},
    ).json()
    patched = client.patch(
        f"/api/workouts/v2/sessions/{s['id']}/sets/{st_del['id']}",
        headers=headers,
        json={"duration_s": 45},
    )
    assert patched.status_code == 200 and patched.json()["duration_s"] == 45
    assert client.delete(f"/api/workouts/v2/sessions/{s['id']}/sets/{st_del['id']}", headers=headers).status_code == 204

    fin = client.post(
        f"/api/workouts/v2/sessions/{s['id']}/finish",
        headers=headers,
        json={"notes": "Great session sk-secret-1234567890abcdefghij", "sync_brain": False},
    ).json()
    assert fin["status"] == "completed"
    assert fin["total_volume_kg"] == 480.0
    assert "sk-secret-1234567890abcdefghij" not in (fin["notes"] or "")
    pr_types_seen = {pt for ev in fin["prs"] for pt in ev["pr_types"]}
    assert {"max_weight", "best_e1rm", "best_duration_s"} <= pr_types_seen

    # Quick-log preview & commit
    ql_preview = client.post(
        "/api/workouts/v2/quick-log",
        headers=headers,
        json={
            "text": "incline db press 6kg 3x12, shoulder press 6kg 3x10, lateral raises 4kg 3x15, plank 60s",
            "commit": False,
        },
    ).json()
    assert ql_preview["committed"] is False
    assert ql_preview["parsed_count"] == 4
    assert ql_preview["total_sets"] == 10
    slugs_parsed = [it["exercise_slug"] for it in ql_preview["items"]]
    assert slugs_parsed == [
        "incline-dumbbell-press",
        "seated-dumbbell-shoulder-press",
        "dumbbell-lateral-raises",
        "plank",
    ]

    ql_commit = client.post(
        "/api/workouts/v2/quick-log",
        headers=headers,
        json={"text": "incline db press 6kg 3x12, plank 60s", "commit": True},
    ).json()
    assert ql_commit["committed"] is True and ql_commit["session"]["status"] == "completed"

    # Hevy + Strong CSV import
    hevy_csv = (
        "title,start_time,exercise_title,set_index,set_type,weight_kg,reps,rpe\n"
        "Hevy Push,2026-12-20 09:00:00,Incline Dumbbell Press,0,normal,8,10,8\n"
        "Hevy Push,2026-12-20 09:00:00,Incline Dumbbell Press,1,normal,8,10,8.5\n"
    )
    r_hevy = client.post("/api/workouts/v2/import/csv", headers=headers, json={"csv_text": hevy_csv, "format": "auto"})
    assert r_hevy.status_code == 200
    assert r_hevy.json()["detected_format"] == "hevy"
    assert r_hevy.json()["sessions_imported"] == 1
    assert r_hevy.json()["sets_imported"] == 2

    strong_csv = (
        "Date,Workout Name,Exercise Name,Set Order,Weight,Reps,Seconds,RPE\n"
        "2026-12-22 08:30:00,Strong Legs,Barbell Back Squat,1,70,8,0,8\n"
        "2026-12-22 08:30:00,Strong Legs,Unique Custom Nordic Hold,1,0,0,40,7\n"
    )
    r_strong = client.post("/api/workouts/v2/import/csv", headers=headers, json={"csv_text": strong_csv, "format": "auto"})
    assert r_strong.status_code == 200
    assert r_strong.json()["detected_format"] == "strong"
    assert r_strong.json()["exercises_created"] == 1

    # Body weight upsert & overview 365-day heatmap
    bw = client.post(
        "/api/workouts/v2/body-weight",
        headers=headers,
        json={"weight_kg": 68.4, "target_weight_kg": 72.0, "recorded_date": "2026-12-27"},
    )
    assert bw.status_code == 201
    bw_get = client.get("/api/workouts/v2/body-weight", headers=headers).json()
    assert bw_get["latest_weight_kg"] == 68.4 and bw_get["target_weight_kg"] == 72.0

    overview = client.get("/api/workouts/v2/analytics/overview", headers=headers).json()
    assert len(overview["heatmap"]) == 365
    assert overview["total_sessions"] >= 4
    assert overview["pr_leaderboard"]


# ---------------------------------------------------------------------------
# 7. Unified Interface, Tool Caps, Voice Action Bus & Event Bus Compliance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unified_tools_action_bus_caps_and_events(tmp_path):
    _engine, SessionLocal, user = _make_isolated_db(tmp_path, "unified_v2.db")

    # Tool schema cap <= 25 for fitness intents
    schemas = default_registry.get_schemas_for_intent(
        "What is my gym workout routine today? Log my bench press and check muscle fatigue and body weight."
    )
    assert len(schemas) <= 25
    names = {s["name"] for s in schemas}
    assert {"get_fitness_today", "quick_log_workout", "get_fitness_analytics", "log_body_weight"} <= names

    # Gemini Live static tool declarations stay <= 12
    from app.ai.voice_bridge import UnifiedVoiceBridge

    bridge = UnifiedVoiceBridge(SessionLocal, user)
    assert len(bridge.get_callable_tools()) <= 12

    # Action Bus dispatch in spoken_mode emits ["workouts", "fitness"] and formats concisely
    event_bus.clear_subscribers()
    loop = asyncio.get_running_loop()
    q = event_bus.subscribe(loop)
    try:
        bus = UnifiedActionBus()
        with SessionLocal() as db:
            res = await bus.execute(
                user=user,
                domain="workouts",
                action="quick_log",
                params={"text": "incline db press 6kg 3x12, plank 60s", "commit": True},
                db=db,
                source="voice_live",
                spoken_mode=True,
            )
            assert res.ok is True
            assert res.mutated is True
            assert "workouts" in res.domains_affected and "fitness" in res.domains_affected
            assert len(res.spoken_text) <= 550
            assert "2 exercise" in res.spoken_text

            # Drain event bus and confirm ["workouts", "fitness"] event arrived
            events = []
            while not q.empty():
                events.append(q.get_nowait())
            assert any("workouts" in e.get("domains", []) and "fitness" in e.get("domains", []) for e in events)

            # Voice analytics query
            res_an = await bus.execute(
                user=user,
                domain="workouts",
                action="analytics",
                params={"window_days": 7},
                db=db,
                source="voice_live",
                spoken_mode=True,
            )
            assert res_an.ok is True
            assert len(res_an.spoken_text) <= 550
    finally:
        event_bus.unsubscribe(q)


# ---------------------------------------------------------------------------
# 8. Brain v2 Milestone Sync Hygiene & Graph Invariants
# ---------------------------------------------------------------------------


def test_brain_v2_milestone_sync_invariants_and_sleeping_protection(tmp_path):
    _engine, SessionLocal, user = _make_isolated_db(tmp_path, "brain_sync.db")
    with SessionLocal() as db:
        ensure_self_anchor(db)
        # Plant a sleeping node that must NEVER be mutated
        sleeping = KBNode(
            canonical_key="project:sleeping-vault",
            node_type="project",
            title="Sleeping Vault",
            summary="Dormant historical project",
            status="sleeping",
            importance=0.5,
        )
        db.add(sleeping)
        db.commit()
        sleeping_updated_before = sleeping.updated_at

        pre_stats = capture_graph_stats(db)

        # Complete a gym workout with PRs -> triggers concise milestone under Health & Fitness / Gym Workouts
        s_gym = fe.start_session(db, user, title="Push Day", session_kind="strength")
        fe.add_set(db, user, s_gym["id"], exercise_slug="flat-barbell-bench-press", weight_kg=65.0, reps=8)
        fe.add_set(db, user, s_gym["id"], exercise_slug="flat-barbell-bench-press", weight_kg=65.0, reps=8)
        fin_gym = fe.finish_session(db, user, s_gym["id"], sync_brain=True)
        assert fin_gym["brain_synced"] is True

        # Complete a yoga session with duration PR -> lands under Health & Fitness / Yoga & Mobility
        s_yoga = fe.start_session(db, user, title="Morning Yoga", session_kind="yoga")
        fe.add_set(db, user, s_yoga["id"], exercise_slug="surya-namaskar", duration_s=180)
        fin_yoga = fe.finish_session(db, user, s_yoga["id"], sync_brain=True)
        assert fin_yoga["brain_synced"] is True

        # Graph invariants must hold strictly
        assert_graph_invariants(db, pre_stats)

        # Verify curated shelf nodes exist and ZERO raw per-set nodes were created
        all_nodes = db.query(KBNode).all()
        titles = {n.title for n in all_nodes}
        assert "Health & Fitness" in titles
        assert "Gym Workouts" in titles
        assert "Yoga & Mobility" in titles

        pr_nodes = [n for n in all_nodes if (n.canonical_key or "").startswith("knowledge:fitness-pr-session-")]
        assert len(pr_nodes) == 2  # Exactly 1 summary node per milestone session, never per-set clutter

        # Sleeping node untouched
        db.refresh(sleeping)
        assert sleeping.status == "sleeping"
        assert sleeping.updated_at == sleeping_updated_before
