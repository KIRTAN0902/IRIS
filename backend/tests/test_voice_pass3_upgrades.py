"""Offline tests for Voice Pass 3: 3-point voice latency telemetry & one-shot Morning Briefing."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.ai.voice_bridge import UnifiedVoiceBridge
from app.api.routes.voice import schedule_voice_telemetry
from app.core.database import Base
from app.models.enums import TaskPriority, TaskStatus
from app.models.knowledge_brain import KBNode
from app.models.task import Task
from app.models.user import User
from app.services.telemetry import TelemetryService

_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def _make_temp_session_factory(tmp_path: Path):
    db_file = tmp_path / "voice_pass3_test.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine), db_file, engine


def test_telemetry_voice_turn_three_point_rollup(tmp_path: Path) -> None:
    factory, db_file, engine = _make_temp_session_factory(tmp_path)
    svc = TelemetryService()
    try:
        with factory() as db:
            assert svc.record_event(
                db,
                event_type="voice_turn",
                name="gemini-4-live",
                latency_ms=420.0,
                success=True,
                tokens_in=800,
                tokens_out=120,
                tool_schema_count=12,
                meta={
                    "mode": "LIVE_WS",
                    "tpm_used": 920,
                    "vad_to_audio_end_ms": 380.0,
                    "audio_end_to_first_audio_ms": 420.0,
                    "tool_call_ms": 65.0,
                },
            )
            assert svc.record_event(
                db,
                event_type="voice_turn",
                name="gemini-4-live",
                latency_ms=680.0,
                success=True,
                tokens_in=950,
                tokens_out=180,
                tool_schema_count=12,
                meta={
                    "mode": "LIVE_WS",
                    "tpm_used": 2050,
                    "vad_to_audio_end_ms": 400.0,
                    "audio_end_to_first_audio_ms": 680.0,
                    "tool_call_ms": 140.0,
                },
            )
            summary = svc.get_summary(db, window_hours=24, db_path=db_file)
            vt = summary["voice_turns"]
            assert vt["count"] == 2
            assert vt["vad_to_audio_end_p50_ms"] == 380.0
            assert vt["audio_end_to_first_audio_p50_ms"] == 420.0
            assert vt["audio_end_to_first_audio_p95_ms"] == 680.0
            assert vt["tool_call_p50_ms"] == 65.0
            assert vt["tool_call_p95_ms"] == 140.0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_schedule_voice_telemetry_persists_three_points(tmp_path: Path) -> None:
    factory, _, engine = _make_temp_session_factory(tmp_path)
    pending: set[asyncio.Task] = set()
    try:
        task = schedule_voice_telemetry(
            model_name="gemini-4-live",
            latency_ms=515.5,
            tokens_in=640,
            tokens_out=90,
            tool_schema_count=12,
            tpm_used=730,
            vad_to_audio_end_ms=390.0,
            audio_end_to_first_audio_ms=515.5,
            tool_call_ms=82.4,
            pending_tasks=pending,
            db_factory=factory,
        )
        assert task is not None
        await task
        with factory() as db:
            row = db.execute(
                text(
                    "SELECT event_type, name, latency_ms, meta_json "
                    "FROM iris_telemetry_events ORDER BY id DESC LIMIT 1"
                )
            ).fetchone()
            assert row is not None
            assert row[0] == "voice_turn"
            assert row[1] == "gemini-4-live"
            assert float(row[2]) == pytest.approx(515.5, abs=0.1)
            meta = json.loads(row[3])
            assert meta["mode"] == "LIVE_WS"
            assert meta["tpm_used"] == 730
            assert meta["vad_to_audio_end_ms"] == 390.0
            assert meta["audio_end_to_first_audio_ms"] == 515.5
            assert meta["tool_call_ms"] == 82.4
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_get_today_overview_morning_briefing_spoken_ready(tmp_path: Path) -> None:
    factory, _, engine = _make_temp_session_factory(tmp_path)
    try:
        with factory() as db:
            user = User(email="kirtan@local.iris", name="Kirtan")
            db.add(user)
            db.flush()

            db.add(
                Task(
                    user_id=user.id,
                    title="Ship AudioWorklet ring buffer",
                    status=TaskStatus.TODO.value,
                    priority=TaskPriority.HIGH.value,
                )
            )
            db.add(
                KBNode(
                    node_type="handoff",
                    canonical_key="handoff:pass3-voice-telemetry",
                    title="Review Pass 3 voice telemetry 123e4567-e89b-12d3-a456-426614174000",
                    summary="Verify p50/p95 rollup",
                    status="pending",
                    sensitivity="normal",
                )
            )
            db.add(
                KBNode(
                    node_type="project",
                    canonical_key="project:iris-voice-engine",
                    title="IRIS Voice Engine",
                    summary="AudioWorklet + earcons",
                    status="active",
                    sensitivity="normal",
                )
            )
            db.commit()
            db.refresh(user)
            db.expunge(user)

        bridge = UnifiedVoiceBridge(factory, user, None)
        result = await bridge.get_today_overview(include_briefing=True)
        assert isinstance(result, str)
        assert len(result) <= 550
        assert not _UUID_RE.search(result)
        assert "Ship AudioWorklet ring buffer" in result
        assert "Unclaimed handoffs" in result
    finally:
        engine.dispose()
