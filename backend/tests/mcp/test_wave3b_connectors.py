"""Wave 3B Offline Verification Suite: Web Research, Reminders/Calendar & Content Intake.

Runs 100% offline on isolated tmp_path SQLite DBs with mocked httpx.MockTransport
and deterministic DNS resolvers (zero live network calls).
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine, event, or_, text
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401
from app.agent.registry import create_default_registry
from app.agent.tools.connectors import IngestLinkTool, ManageRemindersTool, WebResearchTool
from app.ai.voice_bridge import UnifiedVoiceBridge
from app.core.database import Base, begin_immediate_write
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5
from app.models.recurring_schedule import RecurringSchedule
from app.models.user import User
from app.services.content_intake import ContentIntakeService, canonicalize_url
from app.services.proactive_briefing import MAX_BRIEFING_CHARS, ProactiveBriefingService
from app.services.reminders import ReminderService, compute_next_recurrence, parse_ics_events
from app.services.web_research import SSRFError, WebResearchService, validate_public_url


@pytest.fixture()
def isolated_db(tmp_path: Path):
    """Create an isolated WAL-mode SQLite DB with full IRIS schema + FTS5."""
    db_file = tmp_path / "test_wave3b.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        ensure_kb_fts5(conn)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with SessionLocal() as db:
        user = User(name="Kirtan", email="kirtan@iris.local", timezone="Asia/Kolkata")
        db.add(user)
        db.commit()
        db.refresh(user)
    try:
        yield SessionLocal, user
    finally:
        engine.dispose()


def _public_resolver(host: str) -> list[str]:
    if host in ("rebind-local.test",):
        return ["127.0.0.1"]
    return ["93.184.216.34"]


# ---------------------------------------------------------------------------
# Pillar 1: SSRF Guard & Live Web Research (Chat + Voice)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1",
        "http://127.0.0.1:8000/api/health",
        "http://localhost:8000",
        "http://sub.localhost/test",
        "http://169.254.169.254/latest/meta-data",
        "http://192.168.1.10/admin",
        "http://10.0.0.5/internal",
        "http://172.16.0.1/status",
        "http://[::1]:8000",
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
        "http://user:pass@example.com/",
        "http://rebind-local.test/secret",
    ],
)
def test_ssrf_guard_blocks_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(SSRFError):
        validate_public_url(bad_url, resolver=_public_resolver)


@pytest.mark.asyncio
async def test_ssrf_guard_blocks_redirect_to_loopback() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/secret"})
        return httpx.Response(200, text="should never reach")

    svc = WebResearchService(
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver,
    )
    res = await svc.read_url("https://public.example/start")
    assert res["ok"] is False
    assert res.get("ssrf_blocked") is True
    assert "127.0.0.1" in res["error"] or "non-public" in res["error"].lower()


@pytest.mark.asyncio
async def test_web_research_search_read_scrub_and_telemetry(isolated_db, monkeypatch) -> None:
    SessionLocal, user = isolated_db
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    ddg_html = """
    <html><body>
      <div class="result">
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Ffastapi">FastAPI Async Guide</a>
        <a class="result__snippet">Learn async FastAPI patterns with secret sk-ant-api03-ABCDEF123456789012345678901234567890 scrubbed.</a>
      </div>
      <div class="result">
        <a class="result__a" href="https://sqlite.org/wal.html">SQLite WAL Mode</a>
        <div class="result__snippet">Write-Ahead Logging for concurrent readers.</div>
      </div>
    </body></html>
    """
    article_html = (
        "<html><head>"
        "<title>Fallback Title</title>"
        '<meta property="og:title" content="SQLite WAL Deep Dive" />'
        '<meta property="og:description" content="How WAL improves concurrency." />'
        '<meta property="og:site_name" content="SQLite Docs" />'
        "<style>.hidden{display:none}</style>"
        "<script>window.evil = 'should not appear';</script>"
        "</head><body>"
        "<nav>Navigation menu boilerplate</nav>"
        "<main><h1>SQLite WAL</h1><p>" + ("Clean readable content. " * 200) + "</p></main>"
        "<footer>Footer boilerplate</footer>"
        "</body></html>"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if "duckduckgo.com" in str(request.url):
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text=ddg_html)
        if "docs.example.com" in str(request.url):
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text=article_html)
        return httpx.Response(404, text="Not found")

    svc = WebResearchService(transport=httpx.MockTransport(_handler), resolver=_public_resolver)

    with SessionLocal() as db:
        search_res = await svc.search("fastapi sqlite wal", max_results=5, db=db)
        assert search_res["ok"] is True
        assert search_res["provider"] == "duckduckgo"
        assert search_res["count"] == 2
        assert search_res["results"][0]["url"] == "https://docs.example.com/fastapi"
        assert search_res["results"][0]["domain"] == "docs.example.com"
        # Verify egress secret scrubbing
        assert "sk-ant-api03-ABCDEF" not in json.dumps(search_res)

        read_res = await svc.read_url("https://docs.example.com/fastapi", max_chars=500, db=db)
        assert read_res["ok"] is True
        assert read_res["title"] == "SQLite WAL Deep Dive"
        assert read_res["og"]["site_name"] == "SQLite Docs"
        assert "window.evil" not in read_res["content"]
        assert "Navigation menu boilerplate" not in read_res["content"]
        assert "Footer boilerplate" not in read_res["content"]
        assert len(read_res["content"]) <= 500

        # Verify TelemetryService recorded both web_research events
        rows = db.execute(
            text("SELECT event_type, name, success FROM iris_telemetry_events WHERE event_type = 'web_research'")
        ).fetchall()
        assert len(rows) == 2
        assert all(r[2] == 1 for r in rows)

        # Verify unified chat tool execution
        tool = WebResearchTool(service=svc)
        t_res = await tool.execute(db, user, mode="search", query="sqlite wal", max_results=2)
        assert t_res.success is True
        assert t_res.data["count"] == 2


@pytest.mark.asyncio
async def test_intent_routing_budget_and_voice_dispatch(isolated_db) -> None:
    SessionLocal, user = isolated_db
    reg = create_default_registry()

    prompts = [
        "search the web for latest sqlite-vec release",
        "read url https://example.com/docs and save link",
        "remind me in 30 minutes to review PR",
        "check my emails, schedule, finances, habits, code repo, slack notifications, and search web",
    ]
    for prompt in prompts:
        schemas = reg.get_schemas_for_intent(prompt)
        assert len(schemas) <= 25, f"Exceeded 25-tool cap ({len(schemas)}) for prompt: {prompt}"

    web_names = {s["name"] for s in reg.get_schemas_for_intent("search web for latest fastapi docs")}
    assert "web_research" in web_names
    assert "ingest_link" in web_names

    rem_names = {s["name"] for s in reg.get_schemas_for_intent("set a reminder for 5pm")}
    assert "manage_reminders" in rem_names

    # Verify UnifiedVoiceBridge registration & dispatch
    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text='<a class="result__a" href="https://example.org/news">Example News</a><div class="result__snippet">Fresh update</div>',
        )

    bridge = UnifiedVoiceBridge(SessionLocal, user)
    bridge._web_research_service = WebResearchService(
        transport=httpx.MockTransport(_handler),
        resolver=_public_resolver,
    )
    callable_names = {fn.__name__ for fn in bridge.get_callable_tools()}
    assert "web_research" in callable_names
    assert "manage_reminders" in callable_names

    v_web = await bridge.dispatch_tool_call("web_research", {"mode": "search", "query": "example news"})
    assert v_web["ok"] is True
    assert v_web["count"] == 1

    v_rem = await bridge.dispatch_tool_call(
        "manage_reminders",
        {"action": "create", "title": "Call Mom", "in_minutes": 20},
    )
    assert v_rem["title"] == "Call Mom"
    assert v_rem["timezone"] == "Asia/Kolkata"


# ---------------------------------------------------------------------------
# Pillar 2: Proactive Reminders, Recurrence, .ics Calendar & Briefing
# ---------------------------------------------------------------------------


def test_reminders_crud_idempotent_triggers_recurrence_ics_and_briefing(isolated_db) -> None:
    SessionLocal, user = isolated_db
    svc = ReminderService()

    # Fixed Friday 2026-12-04 10:00 IST == 2026-12-04 04:30 UTC
    base_utc = datetime(2026, 12, 4, 4, 30, 0, tzinfo=timezone.utc)

    with SessionLocal() as db:
        # 1. Create one-shot reminder due in 10 mins + recurring weekdays reminder due now
        r1 = svc.create_reminder(
            db,
            title="Submit Wave 3B report",
            in_minutes=10,
            notes="Double-check audit score",
            now=base_utc,
        )
        r2 = svc.create_reminder(
            db,
            title="Weekday standup",
            due_at="2026-12-04T10:00:00",  # naive -> interpreted in Asia/Kolkata == 04:30 UTC
            recurrence="weekdays",
            now=base_utc,
        )
        r3 = svc.create_reminder(
            db,
            title="Daily hydration",
            due_at="2026-12-04T10:00:00",
            recurrence="daily",
            now=base_utc,
        )
        assert len(svc.list_reminders(db)) == 3

        # Add a recurring_schedules block starting at 10:10 IST on Friday
        sched = RecurringSchedule(
            user_id=user.id,
            name="Deep Work Sprint",
            days_of_week="Mon,Tue,Wed,Thu,Fri",
            start_time="10:10",
            end_time="12:00",
            status="ACTIVE",
        )
        db.add(sched)
        db.commit()

        # Mocked .ics event starting at 04:40 UTC (10:10 IST)
        ics_sample = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "BEGIN:VEVENT",
                "UID:ev-wave3b-1",
                "SUMMARY:Architecture Sync",
                "LOCATION:Google Meet",
                "DTSTART:20261204T044000Z",
                "DTEND:20261204T051000Z",
                "END:VEVENT",
                "END:VCALENDAR",
            ]
        )
        parsed_events = parse_ics_events(ics_sample)
        assert len(parsed_events) == 1
        assert parsed_events[0]["title"] == "Architecture Sync"

        # 2. Evaluate due reminders + schedule + .ics (first call)
        ev1 = svc.evaluate_due_reminders(
            db,
            now=base_utc,
            lookahead_minutes=15,
            ics_content=ics_sample,
        )
        # 3 reminders + 1 recurring_schedule + 1 ics event = 5 notifications
        assert ev1["created_count"] == 5
        assert r2["id"] in ev1["rolled_over_ids"]
        assert r3["id"] in ev1["rolled_over_ids"]

        # 3. Calling evaluate_due_reminders a second time yields 0 new notifications (strict idempotency)
        ev2 = svc.evaluate_due_reminders(
            db,
            now=base_utc,
            lookahead_minutes=15,
            ics_content=ics_sample,
        )
        assert ev2["created_count"] == 0

        total_notifs = db.execute(text("SELECT COUNT(*) FROM iris_proactive_notifications")).scalar()
        assert total_notifs == 5

        # 4. Verify recurrence rollover:
        # Weekday standup rolled from Friday 2026-12-04 -> Monday 2026-12-07 10:00 IST
        rems_by_id = {r["id"]: r for r in svc.list_reminders(db, include_completed=True)}
        assert rems_by_id[r2["id"]]["due_at_local"].startswith("2026-12-07T10:00:00")
        assert rems_by_id[r2["id"]]["status"] == "pending"
        # Daily hydration rolled from 2026-12-04 -> 2026-12-05 10:00 IST
        assert rems_by_id[r3["id"]]["due_at_local"].startswith("2026-12-05T10:00:00")

        # 5. Snooze, complete, cancel lifecycle
        snoozed = svc.snooze_reminder(db, r1["id"], minutes=30, now=base_utc)
        assert snoozed["status"] == "snoozed"
        completed = svc.complete_reminder(db, r1["id"], now=base_utc)
        assert completed["status"] == "completed"
        cancelled = svc.cancel_reminder(db, r3["id"])
        assert cancelled["status"] == "cancelled"

        # 6. Verify ProactiveBriefingService includes today's reminders & scheduled blocks (<= 2500 chars)
        r_today = svc.create_reminder(
            db,
            title="Evening review checklist",
            due_at="2026-12-04T19:00:00",
            now=base_utc,
        )
        brief = ProactiveBriefingService().generate_briefing(
            db,
            kind="morning",
            now=base_utc.replace(tzinfo=None),
        )
        assert len(brief["body"]) <= MAX_BRIEFING_CHARS
        assert "Evening review checklist" in brief["body"]
        assert "Deep Work Sprint" in brief["body"]
        assert r_today["id"] is not None


# ---------------------------------------------------------------------------
# Pillar 3: Tech, Article & Instagram Content Intake Pipeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_content_intake_github_article_instagram_batch_dedup_sleeping_and_zero_orphans(
    isolated_db,
) -> None:
    SessionLocal, _user = isolated_db

    readme_b64 = base64.b64encode(
        b"# FastAPI Vector Starter\nBuilt with Python, FastAPI, SQLite WAL, and Hybrid Vector Search."
    ).decode("ascii")

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str == "https://api.github.com/repos/tiangolo/fastapi":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={
                    "full_name": "tiangolo/fastapi",
                    "description": "FastAPI framework, high performance, easy to learn, ready for production",
                    "language": "Python",
                    "topics": ["python", "fastapi", "websockets"],
                    "stargazers_count": 82000,
                },
            )
        if url_str == "https://api.github.com/repos/tiangolo/fastapi/readme":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"encoding": "base64", "content": readme_b64},
            )
        if "blog.example.com/knowledge-graphs" in url_str:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text=(
                    "<html><head>"
                    '<meta property="og:title" content="Local-First Knowledge Graph Architecture" />'
                    '<meta property="og:description" content="Using SQLite FTS5 and sqlite-vec for hybrid vector search." />'
                    "</head><body><main><p>Knowledge graph retrieval with Python and SQLite WAL.</p></main></body></html>"
                ),
            )
        if "instagram.com/reel/" in url_str:
            # Simulate Instagram login wall / 403 block
            return httpx.Response(403, headers={"Content-Type": "text/html"}, text="<html><title>Login • Instagram</title></html>")
        return httpx.Response(404, text="not found")

    web_svc = WebResearchService(transport=httpx.MockTransport(_handler), resolver=_public_resolver)
    intake = ContentIntakeService(web_research=web_svc)

    with SessionLocal() as db:
        # Seed a SLEEPING project to verify status preservation
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        with begin_immediate_write(db):
            sleeping_proj = org.resolve_or_create_node(
                db,
                "project",
                "Legacy Bot",
                canonical_key="project:legacy-bot",
                summary="Archived side project on hold.",
                status="sleeping",
                source_client="test",
            )
            # Connect sleeping_proj to self:kirtan so the seeded graph starts with 0 orphans
            from app.mcp.bridges import ensure_self_anchor

            self_node = ensure_self_anchor(db, org)
            org.link_nodes(db, sleeping_proj.id, self_node.id, "BELONGS_TO")

        # 1. Dry-run preview writes 0 episodes
        dry = await intake.ingest_url(
            db,
            "https://github.com/tiangolo/fastapi?utm_source=twitter",
            note="Reference for async API design",
            dry_run=True,
        )
        assert dry["ok"] is True
        assert dry["status"] == "DRY_RUN"
        assert db.query(KBEpisode).filter(KBEpisode.source_type == "content_intake").count() == 0

        # 2. GitHub intake anchored to the SLEEPING project
        gh_res = await intake.ingest_url(
            db,
            "https://github.com/tiangolo/fastapi?utm_source=twitter",
            note="Reference for async API design",
            project="legacy-bot",
        )
        assert gh_res["ok"] is True
        assert gh_res["status"] == "INGESTED"
        assert gh_res["source_client"] == "github_intake"
        assert "tech:python" in gh_res["bridges"]["tech"]
        assert "tech:fastapi" in gh_res["bridges"]["tech"]

        # Sleeping project MUST remain sleeping
        refreshed_proj = db.query(KBNode).filter(KBNode.canonical_key == "project:legacy-bot").first()
        assert refreshed_proj is not None
        assert refreshed_proj.status == "sleeping"

        # 3. Replay idempotency (same canonical URL with different tracking param -> NOOP)
        gh_dup = await intake.ingest_url(
            db,
            "https://www.github.com/tiangolo/fastapi/?ref=bookmarks",
            note="Reference for async API design",
            project="legacy-bot",
        )
        assert gh_dup["ok"] is True
        assert gh_dup["status"] == "NOOP"
        assert gh_dup["skipped_duplicate"] is True
        assert db.query(KBEpisode).filter(KBEpisode.source_type == "content_intake").count() == 1

        # 4. Article intake (no project -> anchored to self:kirtan + global tech/concept bridges)
        art_res = await intake.ingest_url(
            db,
            "https://blog.example.com/knowledge-graphs",
            note="Great pattern for IRIS Brain",
        )
        assert art_res["ok"] is True
        assert art_res["source_client"] == "article_intake"
        assert art_res["anchor_key"] == "self:kirtan"
        assert "concept:knowledge-graph" in art_res["bridges"]["concept"]

        # 5. Instagram login-wall graceful degradation with DM note
        ig_res = await intake.ingest_url(
            db,
            "https://www.instagram.com/reel/Cx12345ABC/?igsh=xyz999",
            note="Great Python + PyTorch computer vision pipeline demo",
        )
        assert ig_res["ok"] is True
        assert ig_res["source_type"] == "instagram"
        assert ig_res["source_client"] == "instagram_intake"
        assert ig_res["degraded_fallback"] is True
        assert "tech:python" in ig_res["bridges"]["tech"]

        # 6. Batch intake (1 duplicate Instagram + 1 new Instagram)
        batch_res = await intake.ingest_batch(
            db,
            [
                {
                    "url": "https://instagram.com/reel/Cx12345ABC",
                    "dm_text": "Great Python + PyTorch computer vision pipeline demo",
                },
                {
                    "url": "https://instagram.com/reel/Dy99999XYZ",
                    "caption": "FastAPI + WebSockets real-time audio trick",
                },
            ],
        )
        assert batch_res["ok"] is True
        assert batch_res["total"] == 2
        assert batch_res["duplicates"] == 1
        assert batch_res["ingested"] == 1

        # 7. Recent intake listing
        recent = intake.list_recent_intake(db, limit=10)
        assert len(recent) == 4

        # 8. Graph Hygiene: strictly ZERO DEGREE=0 orphan nodes
        all_nodes = db.query(KBNode).filter(KBNode.status != "archived").all()
        orphans = []
        for node in all_nodes:
            deg = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    or_(KBEdge.source_node_id == node.id, KBEdge.target_node_id == node.id),
                )
                .count()
            )
            if deg == 0:
                orphans.append(node.canonical_key)
        assert orphans == [], f"Found DEGREE=0 orphan nodes: {orphans}"


def test_canonicalize_url_strips_tracking() -> None:
    u1 = canonicalize_url("https://www.instagram.com/reel/ABC123/?igsh=abc&utm_source=ig_web_copy_link")
    u2 = canonicalize_url("https://instagram.com/reel/ABC123")
    assert u1 == u2 == "https://instagram.com/reel/ABC123"
