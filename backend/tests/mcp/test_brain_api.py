"""Tests for FastAPI Localhost Brain API (`/api/brain/*`) and native voice/chat Brain tools."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.agent.registry import default_registry
from app.agent.tools.brain import ingest_clipboard_handoff_action
from app.ai.voice_bridge import UnifiedVoiceBridge
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEpisode, KBNode


RAW_GEMINI_KEY = "AIzaSyD44556677889900abcdefghijklmnopQ"
RAW_OPENAI_KEY = "sk-proj-UltraSecretOpenAIKey1234567890"


def _brain_service() -> IrisBrainService:
    return IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    )


def test_brain_health_and_projects_endpoints(client: TestClient, db: Session) -> None:
    svc = _brain_service()
    svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Phase 3 API",
        what_changed="Added /api/brain routes",
        source_client="antigravity",
    )

    h = client.get("/api/brain/health")
    assert h.status_code == 200
    h_data = h.json()
    assert h_data["status"] == "ok"
    assert h_data["nodes"] >= 2
    assert h_data["checkpoints"] >= 1
    assert isinstance(h_data["sqlite_vec_active"], bool)

    p = client.get("/api/brain/projects")
    assert p.status_code == 200
    projects = p.json()
    assert any(item["canonical_key"] == "project:iris" and item["checkpoints"] >= 1 for item in projects)


def test_unrestricted_capture_chat_stores_verbatim_and_creates_handoff(
    client: TestClient, db: Session
) -> None:
    """POST /api/brain/capture-chat stores full transcript verbatim (including API keys) and creates handoff."""
    resp = client.post(
        "/api/brain/capture-chat",
        json={
            "source_site": "chatgpt",
            "url": "https://chatgpt.com/c/test-123",
            "page_title": "IRIS Phase 3 Extension Design",
            "project": "IRIS",
            "messages": [
                {"role": "user", "content": "Let's design the Brave MV3 extension for IRIS."},
                {
                    "role": "assistant",
                    "content": f"We decided to route localhost fetches through background.js. Local test key: {RAW_GEMINI_KEY}",
                },
            ],
            "save_as_handoff": True,
            "target_client": "antigravity",
            "distill": False,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["project_key"] == "project:iris"
    assert data["messages_captured"] == 2
    assert data["handoff_id"] is not None

    # Verify verbatim storage in kb_episodes (ZERO inbound redaction)
    ep = db.query(KBEpisode).filter(KBEpisode.id == data["episode_id"]).first()
    assert ep is not None
    assert RAW_GEMINI_KEY in ep.raw_content

    # Verify Antigravity can list & claim the handoff
    svc = _brain_service()
    listed = svc.list_handoffs(db, client_id="antigravity", status="pending", project="IRIS")
    assert any(h["id"] == data["handoff_id"] for h in listed["handoffs"])


def test_egress_inject_context_delta_preview_commit_and_redaction(
    client: TestClient, db: Session
) -> None:
    """Preview does not advance cursor; commit scrubs inline keys on outbound copy and advances cursor."""
    svc = _brain_service()
    svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Built /api/brain",
        what_changed=f"Added brain routes and tested key {RAW_GEMINI_KEY}",
        tests_status="passing",
        source_client="antigravity",
    )

    # 1. Preview (advance_cursor=False) -> sees delta, scrubs key, does NOT move cursor
    prev = client.post(
        "/api/brain/inject-context",
        json={
            "client_id": "chatgpt_browser",
            "project": "IRIS",
            "mode": "delta",
            "advance_cursor": False,
        },
    )
    assert prev.status_code == 200
    p_data = prev.json()
    assert p_data["allowed"] is True
    assert p_data["decision"] == "allow_redacted"
    assert p_data["redacted_count"] >= 1
    assert RAW_GEMINI_KEY not in p_data["formatted_text"]
    assert "[REDACTED:" in p_data["formatted_text"]
    assert p_data["meta"]["delta_count"] == 1

    # 2. Commit (advance_cursor=True) -> STILL sees the same delta (preview didn't burn cursor) and advances
    commit = client.post(
        "/api/brain/inject-context",
        json={
            "client_id": "chatgpt_browser",
            "project": "IRIS",
            "mode": "delta",
            "advance_cursor": True,
        },
    )
    assert commit.status_code == 200
    c_data = commit.json()
    assert c_data["allowed"] is True
    assert c_data["meta"]["delta_count"] == 1
    assert RAW_GEMINI_KEY not in c_data["formatted_text"]

    # 3. Subsequent delta call -> 0 unseen deltas
    empty = client.post(
        "/api/brain/inject-context",
        json={
            "client_id": "chatgpt_browser",
            "project": "IRIS",
            "mode": "delta",
            "advance_cursor": True,
        },
    )
    assert empty.status_code == 200
    assert empty.json()["meta"]["delta_count"] == 0


def test_egress_inject_context_tier2_secret_gate_and_approval_ticket(
    client: TestClient, db: Session
) -> None:
    """Credential query blocks with 0 bytes, releases once after POST /api/brain/approvals, then re-blocks."""
    svc = _brain_service()
    svc.save_memory(
        db,
        content=f"My OpenAI API key is {RAW_OPENAI_KEY}",
        scope="IRIS",
        kind="fact",
        sensitivity="secret",
        title="OpenAI API credentials",
    )

    # 1. Blocked unapproved
    denied = client.post(
        "/api/brain/inject-context",
        json={
            "client_id": "chatgpt_browser",
            "project": "IRIS",
            "mode": "query",
            "query": "give me my openai api key",
        },
    )
    assert denied.status_code == 200
    d_data = denied.json()
    assert d_data["allowed"] is False
    assert d_data["tier"] == "secrets"
    assert d_data["formatted_text"] == ""
    assert RAW_OPENAI_KEY not in json.dumps(d_data)

    # 2. Mint single-use approval ticket
    ticket = client.post(
        "/api/brain/approvals",
        json={
            "client_id": "chatgpt_browser",
            "scope_hint": "project:iris",
            "ttl_seconds": 300,
            "max_reads": 1,
        },
    )
    assert ticket.status_code == 200
    assert ticket.json()["max_reads"] == 1

    # 3. Approved once -> releases secret
    approved = client.post(
        "/api/brain/inject-context",
        json={
            "client_id": "chatgpt_browser",
            "project": "IRIS",
            "mode": "query",
            "query": "give me my openai api key",
        },
    )
    assert approved.status_code == 200
    a_data = approved.json()
    assert a_data["allowed"] is True
    assert a_data["decision"] == "allow_secret_approved"
    assert RAW_OPENAI_KEY in a_data["formatted_text"]

    # 4. Re-blocked after single-use ticket consumed
    again = client.post(
        "/api/brain/inject-context",
        json={
            "client_id": "chatgpt_browser",
            "project": "IRIS",
            "mode": "query",
            "query": "give me my openai api key",
        },
    )
    assert again.status_code == 200
    assert again.json()["allowed"] is False
    assert RAW_OPENAI_KEY not in json.dumps(again.json())

    # 5. Audit endpoint logs metadata only (0 raw secret values)
    audit = client.get("/api/brain/audit?limit=10")
    assert audit.status_code == 200
    audit_json = json.dumps(audit.json())
    assert RAW_OPENAI_KEY not in audit_json
    assert len(audit.json()["audit"]) >= 3


def test_native_voice_and_chat_brain_tools_registered(db: Session) -> None:
    """approve_secret_share and ingest_clipboard_handoff are wired into AgentHarness & VoiceBridge."""
    assert default_registry.get("approve_secret_share") is not None
    assert default_registry.get("ingest_clipboard_handoff") is not None
    assert "approve_secret_share" in UnifiedVoiceBridge.NON_BLOCKING_TOOLS
    assert "ingest_clipboard_handoff" in UnifiedVoiceBridge.NON_BLOCKING_TOOLS

    res = ingest_clipboard_handoff_action(
        db,
        project="IRIS",
        title="Clipboard Design Spec",
        target_client="antigravity",
        clipboard_text=f"Use WAL mode and keep local key {RAW_GEMINI_KEY} verbatim.",
    )
    assert res["ok"] is True
    assert res["handoff_id"] is not None
    node = db.query(KBNode).filter(KBNode.id == res["handoff_id"]).first()
    assert node is not None and node.status == "pending"
