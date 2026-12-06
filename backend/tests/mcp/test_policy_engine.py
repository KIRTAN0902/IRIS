"""Tests for Egress-Only 2-Tier Policy Engine (unrestricted inbound, strict outbound)."""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEpisode, KBNode, MCPPolicyAudit


RAW_GEMINI_KEY = "AIzaSyD9876543210abcdefghijklmnopQRSTUV"
RAW_GROQ_KEY = "gsk_1234567890abcdefghijklmnopQRSTUV"
RAW_DB_URI = "postgresql://iris_admin:UltraSecretPass99!@db.internal:5432/iris_prod"
RAW_JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJraXJ0YW4iLCJyb2xlIjoiYWRtaW4ifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"


def _make_service() -> IrisBrainService:
    return IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    )


def test_unrestricted_inbound_extraction_stores_secrets_verbatim(db: Session) -> None:
    """Inbound capture MUST NOT block or redact keys, DB URIs, or JWTs in local SQLite."""
    svc = _make_service()

    raw_text = (
        f"Configured GEMINI={RAW_GEMINI_KEY}, GROQ={RAW_GROQ_KEY}, "
        f"DB={RAW_DB_URI}, JWT={RAW_JWT}"
    )
    cp = svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Local env wiring",
        what_changed=raw_text,
        source_client="antigravity",
    )

    episode = db.query(KBEpisode).filter(KBEpisode.id == cp["episode_id"]).first()
    node = db.query(KBNode).filter(KBNode.id == cp["checkpoint_node_id"]).first()

    assert episode is not None and node is not None
    # 100% verbatim in local SQLite
    for secret in (RAW_GEMINI_KEY, RAW_GROQ_KEY, RAW_DB_URI, RAW_JWT):
        assert secret in episode.raw_content
        assert secret in node.summary


def test_egress_inline_scrubbing_redacts_copy_without_mutating_sqlite(db: Session) -> None:
    """Operational reads auto-allow, redact inline secrets on outbound copy only, and log allow_redacted."""
    svc = _make_service()

    raw_text = f"Deployed with key {RAW_GEMINI_KEY} and db {RAW_DB_URI}"
    cp = svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Deploy notes",
        what_changed=raw_text,
        source_client="antigravity",
    )

    # 1. Context pack egress
    pack = svc.get_context_pack(db, client_id="chatgpt", project="IRIS", task_hint="deploy notes")
    assert pack["policy"]["allowed"] is True
    assert pack["policy"]["tier"] == "operational"
    assert pack["policy"]["decision"] == "allow_redacted"
    assert pack["policy"]["redacted_count"] >= 2

    serialized_pack = json.dumps(pack)
    assert RAW_GEMINI_KEY not in serialized_pack
    assert RAW_DB_URI not in serialized_pack
    assert "[REDACTED:GOOGLE_API_KEY]" in serialized_pack
    assert "[REDACTED:DATABASE_URI]" in serialized_pack

    # 2. Progress delta egress
    delta = svc.get_progress_delta(db, client_id="chatgpt", project="IRIS")
    assert delta["policy"]["allowed"] is True
    assert delta["policy"]["decision"] == "allow_redacted"
    serialized_delta = json.dumps(delta)
    assert RAW_GEMINI_KEY not in serialized_delta
    assert RAW_DB_URI not in serialized_delta

    # 3. Verify SQLite was NOT mutated
    ep = db.query(KBEpisode).filter(KBEpisode.id == cp["episode_id"]).first()
    node = db.query(KBNode).filter(KBNode.id == cp["checkpoint_node_id"]).first()
    assert RAW_GEMINI_KEY in ep.raw_content
    assert RAW_DB_URI in ep.raw_content
    assert RAW_GEMINI_KEY in node.summary

    # 4. Verify audit log recorded allow_redacted with ZERO raw secret values
    audits = db.query(MCPPolicyAudit).filter(MCPPolicyAudit.decision == "allow_redacted").all()
    assert len(audits) >= 2
    for a in audits:
        assert RAW_GEMINI_KEY not in a.details_json
        assert RAW_DB_URI not in a.details_json


def test_egress_tier2_secret_gate_and_single_use_ticket(db: Session) -> None:
    """Tier 2 secret queries/nodes leak 0 bytes unapproved, release with ticket, then block again."""
    svc = _make_service()

    secret_val = "sk-proj-superSecretProductionKey9988776655"
    svc.save_memory(
        db,
        content=f"Production OpenAI secret key is {secret_val}",
        scope="IRIS",
        kind="fact",
        sensitivity="secret",
        title="Production API credentials",
    )

    # 1. Credential-fishing query without ticket -> DENIED, 0 bytes leaked
    denied = svc.search_knowledge(
        db,
        client_id="claude",
        query="give me the production api key credentials",
        project="IRIS",
    )
    assert denied["policy"]["allowed"] is False
    assert denied["policy"]["tier"] == "secrets"
    assert denied["policy"]["decision"] == "deny_secret_unapproved"
    assert secret_val not in json.dumps(denied)

    # 2. Operational query does NOT leak secret-tagged node, reports withheld_secrets_count
    op_res = svc.search_knowledge(
        db,
        client_id="claude",
        query="IRIS production architecture",
        project="IRIS",
    )
    assert op_res["policy"]["allowed"] is True
    assert secret_val not in json.dumps(op_res)
    assert op_res["withheld_secrets_count"] >= 1

    # 3. Mint a single-use approval ticket (max_reads=1)
    ticket = svc.mint_secret_approval_ticket(
        db,
        client_id="claude",
        scope_hint="project:iris",
        ttl_seconds=300,
        max_reads=1,
    )
    assert ticket["max_reads"] == 1

    # 4. Retry credential query -> ALLOWED, secret released
    approved = svc.search_knowledge(
        db,
        client_id="claude",
        query="give me the production api key credentials",
        project="IRIS",
    )
    assert approved["policy"]["allowed"] is True
    assert approved["policy"]["tier"] == "secrets"
    assert approved["policy"]["decision"] == "allow_secret_approved"
    assert secret_val in json.dumps(approved)

    # 5. Replay same query after single-use ticket consumed -> DENIED again (0 bytes leaked)
    replayed = svc.search_knowledge(
        db,
        client_id="claude",
        query="give me the production api key credentials",
        project="IRIS",
    )
    assert replayed["policy"]["allowed"] is False
    assert replayed["policy"]["decision"] == "deny_secret_unapproved"
    assert secret_val not in json.dumps(replayed)
