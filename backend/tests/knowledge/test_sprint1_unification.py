"""Sprint 1 verification suite: Unified Knowledge Brain, 3-Tool KB Interface & Standing Operator Profile."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.agent.agent import IrisAgent
from app.agent.agents.planner import PlannerAgent
from app.agent.agents.scribe import ScribeAgent
from app.agent.registry import create_default_registry
from app.agent.tools.knowledge import (
    ManageKnowledgeTool,
    SearchKnowledgeTool,
    VaultNoteTool,
    knowledge_tools,
)
from app.ai.prompts import PLANNER, with_context
from app.api.routes.voice import _load_live_voice_context
from app.coworkers.governance import CoworkerApprovalInterrupt, GovernedCoworkerRegistry
from app.intelligence.briefing import build_briefing
from app.intelligence.context import build_decision_context
from app.intelligence.personal_model import build_personal_model
from app.intelligence.situation import build_situation
from app.knowledge.profile import (
    get_standing_operator_profile,
    get_standing_profile_cache_stats,
    invalidate_standing_profile_cache,
)
from app.knowledge.service import knowledge_service
from app.knowledge.types import AccessLevel, ClaimType, NodeType, Sensitivity, VerificationStatus
from app.models.coworker import Coworker, CoworkerTask
from app.models.enums import LifeArea, TaskPriority, TaskStatus
from app.models.knowledge import KnowledgeClaim, KnowledgeReview
from app.models.task import Task
from app.models.user import User
from app.services import context_builder, task_service
from app.services.memory_service import memory_service
from app.schemas.task import TaskCreate


@pytest.fixture
def operator_user(db: Session) -> User:
    from app.core.security import get_current_user

    return get_current_user(db)


def test_exact_three_knowledge_tools_exposed():
    tools = knowledge_tools(principal="iris_core")
    names = [t.name for t in tools]
    assert names == ["search_knowledge", "manage_knowledge", "vault_note"]
    assert len(names) == 3

    default_registry = create_default_registry()
    kb_tools = [t.name for t in default_registry.list_tools() if t.category == "knowledge"]
    assert sorted(kb_tools) == ["manage_knowledge", "search_knowledge", "vault_note"]
    assert len(kb_tools) == 3


@pytest.mark.asyncio
async def test_memory_service_and_knowledge_bidirectional_unification(db: Session, operator_user: User):
    # 1. Legacy memory_service write is immediately discoverable via search_knowledge
    memory_service.store_memory(
        db=db,
        user=operator_user,
        content="Prefer concise bullet replies with zero corporate fluff.",
        category="PREFERENCE",
        key="communication_tone",
        importance=0.9,
    )

    search_tool = SearchKnowledgeTool(principal="iris_core")
    res = await search_tool.run(db, operator_user, query="concise bullet replies corporate fluff")
    assert res.success is True
    assert any("zero corporate fluff" in item["claim"] for item in res.data["claims"])

    # 2. Direct manage_knowledge capture is discoverable via legacy memory_service.search_relevant_memories
    manage_tool = ManageKnowledgeTool(principal="iris_core")
    cap = await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Nexus ICP",
        text="Our startup Nexus targets seed-stage boutique marketing agencies with 15 employees.",
        node_type="project",
        pillar="startup",
    )
    assert cap.success is True

    recalled = memory_service.search_relevant_memories(
        db=db,
        user_id=operator_user.id,
        query="seed-stage boutique marketing agencies",
        limit=8,
    )
    assert any("boutique marketing agencies" in m.content for m in recalled)


@pytest.mark.asyncio
async def test_capture_searchable_next_turn_with_zero_llm_calls(
    db: Session, operator_user: User, monkeypatch
):
    llm_calls = 0

    class ExplodingProvider:
        name = "exploding"
        model = "never-call"
        enabled = True

        async def generate_structured(self, *args, **kwargs):
            nonlocal llm_calls
            llm_calls += 1
            raise AssertionError("LLM must NOT be called synchronously during capture!")

        async def generate_text(self, *args, **kwargs):
            nonlocal llm_calls
            llm_calls += 1
            raise AssertionError("LLM must NOT be called synchronously during capture!")

    monkeypatch.setattr("app.ai.factory.get_ai_provider", lambda *a, **kw: ExplodingProvider())

    manage_tool = ManageKnowledgeTool(principal="iris_core")
    cap = await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Pricing Decision",
        text="We decided to price Nexus Pro at $99 per month for annual plans.",
        claim_type="decision",
        node_type="decision",
        pillar="startup",
    )
    assert cap.success is True
    assert llm_calls == 0

    # Immediately searchable on the very next turn (local HashEmbeddingProvider + SQL index)
    search_tool = SearchKnowledgeTool(principal="iris_core")
    found = await search_tool.run(db, operator_user, query="Nexus Pro annual pricing $99")
    assert found.success is True
    assert any("$99 per month" in c["claim"] for c in found.data["claims"])
    assert llm_calls == 0


@pytest.mark.asyncio
async def test_supersede_sets_valid_until_and_updates_standing_profile(
    db: Session, operator_user: User
):
    manage_tool = ManageKnowledgeTool(principal="iris_core")
    first = await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Startup Pricing",
        text="We decided startup pricing is $49 per month.",
        claim_type="decision",
        node_type="decision",
        pillar="startup",
    )
    old_id = first.data["claim_id"]

    profile_before = get_standing_operator_profile(db, operator_user.id, principal="iris_core")
    assert "$49 per month" in profile_before
    assert "Startup (Strategic Priority):" in profile_before

    sup = await manage_tool.run(
        db,
        operator_user,
        action="supersede",
        claim_id=old_id,
        text="We pivoted startup pricing to $149 per month with onboarding included.",
        reason="Updated after customer discovery",
    )
    assert sup.success is True
    assert sup.data["valid_until"] is not None

    old_claim = db.query(KnowledgeClaim).filter(KnowledgeClaim.id == old_id).first()
    assert old_claim is not None
    assert old_claim.valid_until is not None
    assert old_claim.verification_status == VerificationStatus.SUPERSEDED.value

    profile_after = get_standing_operator_profile(db, operator_user.id, principal="iris_core")
    assert "$49 per month" not in profile_after
    assert "$149 per month" in profile_after


@pytest.mark.asyncio
async def test_standing_profile_cache_hits_on_ordinary_mutations_and_invalidates_selectively(
    db: Session, operator_user: User
):
    invalidate_standing_profile_cache(operator_user.id)
    manage_tool = ManageKnowledgeTool(principal="iris_core")

    # Seed one standing preference
    await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Morning Deep Work",
        text="I prefer 90-minute uninterrupted deep work blocks before noon.",
        node_type="preference",
        pillar="personal",
    )

    stats0 = get_standing_profile_cache_stats()
    p1 = get_standing_operator_profile(db, operator_user.id, principal="iris_core")
    stats1 = get_standing_profile_cache_stats()
    assert "90-minute uninterrupted deep work" in p1
    assert stats1["misses"] == stats0["misses"] + 1

    # Ordinary task creation must NOT invalidate Standing Operator Profile cache
    task_service.create_task(
        db,
        operator_user.id,
        TaskCreate(
            title="Submit OS lab worksheet",
            area=LifeArea.COLLEGE,
            priority=TaskPriority.MEDIUM,
        ),
    )

    # Ordinary non-pinned observation in KB must also NOT invalidate Standing Operator Profile cache
    await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Weather Note",
        text="Observed rainy commute on Tuesday afternoon.",
        claim_type="observation",
        node_type="topic",
        pillar="personal",
    )

    p2 = get_standing_operator_profile(db, operator_user.id, principal="iris_core")
    stats2 = get_standing_profile_cache_stats()
    assert p2 == p1
    assert stats2["hits"] == stats1["hits"] + 1
    assert stats2["invalidations"] == stats1["invalidations"]

    # Adding a GOAL must invalidate Standing Operator Profile cache
    await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Q4 Revenue Goal",
        text="Goal is to close 5 paying B2B startup customers this quarter.",
        node_type="goal",
        pillar="startup",
    )
    stats3 = get_standing_profile_cache_stats()
    assert stats3["invalidations"] == stats2["invalidations"] + 1

    p3 = get_standing_operator_profile(db, operator_user.id, principal="iris_core")
    assert "close 5 paying B2B startup customers" in p3


@pytest.mark.asyncio
async def test_prompt_ordering_places_standing_profile_before_volatile_context(
    db: Session, operator_user: User
):
    manage_tool = ManageKnowledgeTool(principal="iris_core")
    await manage_tool.run(
        db,
        operator_user,
        action="capture",
        title="Strategic Rule",
        text="Always prioritize startup customer conversations over low-value busywork.",
        node_type="preference",
        pillar="startup",
        pinned=True,
    )

    standing = get_standing_operator_profile(db, operator_user.id, principal="iris_core")
    agent = IrisAgent()
    prompt = agent._build_system_prompt(
        {"user_name": operator_user.name, "user_id": operator_user.id},
        memories=[],
        standing_profile=standing,
        personal_model="WHO OPERATOR IS: observed peak 09:00-12:00",
        situation="RIGHT NOW (2026-11-29 14:32): volatile timestamp",
        knowledge="RELEVANT KNOWLEDGE SNIPPETS: volatile RAG hit",
    )

    idx_rules = prompt.index("HOW YOU OPERATE:")
    idx_standing = prompt.index("STANDING OPERATOR PROFILE")
    idx_situation = prompt.index("RIGHT NOW (2026-11-29 14:32)")
    idx_rag = prompt.index("RELEVANT KNOWLEDGE SNIPPETS")
    assert idx_rules < idx_standing < idx_situation < idx_rag

    # Also verify ai/prompts.py with_context orders Standing Operator Profile before volatile Context JSON
    ai_prompt = with_context(
        PLANNER,
        {
            "standing_operator_profile": standing,
            "current_time_utc": "2026-11-29T14:32:00Z",
        },
    )
    assert ai_prompt.index("Task: build a realistic plan") < ai_prompt.index("STANDING OPERATOR PROFILE")
    assert ai_prompt.index("STANDING OPERATOR PROFILE") < ai_prompt.index("Context:\n")


@pytest.mark.asyncio
async def test_intelligence_briefing_and_live_voice_include_kb_with_privacy_and_redaction(
    db: Session, operator_user: User
):
    # Active shareable startup decision
    startup_node, _ = knowledge_service.resolve_node(
        db,
        user_id=operator_user.id,
        name="Startup Outbound Rule",
        node_type=NodeType.DECISION.value,
        sensitivity=Sensitivity.ORDINARY.value,
        access_level=AccessLevel.SHARED.value,
    )
    knowledge_service.create_claim(
        db,
        user_id=operator_user.id,
        node=startup_node,
        text="Send startup outreach before 11 AM when reply rates peak.",
        claim_type=ClaimType.DECISION.value,
        category="decisions",
        confidence=0.95,
        verification_status=VerificationStatus.VERIFIED.value,
        sensitivity=Sensitivity.ORDINARY.value,
        access_level=AccessLevel.SHARED.value,
    )

    # Restricted / personal claim that coworker:developer must NOT see
    private_node, _ = knowledge_service.resolve_node(
        db,
        user_id=operator_user.id,
        name="Private Health Preference",
        node_type=NodeType.PREFERENCE.value,
        sensitivity=Sensitivity.SENSITIVE.value,
        access_level=AccessLevel.PERSONAL.value,
    )
    knowledge_service.create_claim(
        db,
        user_id=operator_user.id,
        node=private_node,
        text="Sensitive medical routine note for private reference.",
        claim_type=ClaimType.FACT.value,
        category="personal",
        confidence=0.95,
        verification_status=VerificationStatus.USER_STATED.value,
        sensitivity=Sensitivity.SENSITIVE.value,
        access_level=AccessLevel.PERSONAL.value,
    )

    # Credential-bearing claim is rejected at write time AND redacted at read time if present in DB
    cred_node, _ = knowledge_service.resolve_node(
        db,
        user_id=operator_user.id,
        name="Deploy Decision",
        node_type=NodeType.DECISION.value,
    )
    from app.knowledge.service import KnowledgeError

    with pytest.raises(KnowledgeError):
        knowledge_service.create_claim(
            db,
            user_id=operator_user.id,
            node=cred_node,
            text="We decided to rotate key sk-1234567890abcdefghijklmnop weekly.",
            claim_type=ClaimType.DECISION.value,
            category="decisions",
            confidence=0.9,
            verification_status=VerificationStatus.USER_STATED.value,
        )

    # Even if raw credential text exists in DB, Standing Profile & Live Voice redact it
    db.add(
        KnowledgeClaim(
            user_id=operator_user.id,
            node_id=cred_node.id,
            claim_text="We decided to rotate key sk-1234567890abcdefghijklmnop weekly.",
            fingerprint="raw-cred-test-fp",
            claim_type=ClaimType.DECISION.value,
            category="decisions",
            confidence=0.9,
            verification_status=VerificationStatus.USER_STATED.value,
            sensitivity=Sensitivity.ORDINARY.value,
            access_level=AccessLevel.SHARED.value,
        )
    )
    db.commit()
    invalidate_standing_profile_cache(operator_user.id)

    # 1. Personal model + briefing include active KB claim and redact secrets
    pm = build_personal_model(db, operator_user, principal="iris_core")
    assert "reply rates peak" in pm["standing_profile"]
    assert "sk-1234567890abcdefghijklmnop" not in pm["standing_profile"]

    sit = build_situation(db, operator_user)
    brief = build_briefing(sit, pm)
    assert any(p["kind"] == "knowledge" for p in brief["points"])

    # 2. Principal isolation: coworker:developer cannot see sensitive/personal claim
    dev_profile = get_standing_operator_profile(db, operator_user.id, principal="coworker:developer")
    assert "reply rates peak" in dev_profile
    assert "Sensitive medical routine" not in dev_profile

    # 3. Decision context & AI context builders include standing_operator_profile
    dec_ctx = build_decision_context(db, operator_user)
    assert "reply rates peak" in dec_ctx["standing_operator_profile"]

    from datetime import date

    review_ctx = context_builder.build_daily_review_context(db, operator_user, local_date=date.today())
    assert "reply rates peak" in review_ctx["standing_operator_profile"]

    # 4. Live voice context loader includes Standing Operator Profile
    loaded_user, _name, pm_text, _sit_text = _load_live_voice_context()
    assert loaded_user is not None
    assert "STANDING OPERATOR PROFILE" in pm_text
    assert "reply rates peak" in pm_text
    assert "sk-1234567890abcdefghijklmnop" not in pm_text


@pytest.mark.asyncio
async def test_planner_readonly_scribe_full_and_governed_coworker_boundaries(
    db: Session, operator_user: User
):
    planner = PlannerAgent()
    planner_tools = {t.name: t for t in planner.registry.list_tools()}
    assert "search_knowledge" in planner_tools
    assert "vault_note" in planner_tools
    assert "manage_knowledge" not in planner_tools
    assert planner_tools["vault_note"].read_only is True

    # Planner cannot mutate Vault notes
    denied_upsert = await planner_tools["vault_note"].run(
        db,
        operator_user,
        action="upsert",
        title_or_path="Unauthorized Note",
        content="Planner should not write this.",
    )
    assert denied_upsert.success is False
    assert "read-only" in (denied_upsert.error or "").lower()

    # Scribe has all 3 tools and can upsert/read Vault notes + manage_knowledge
    scribe = ScribeAgent()
    scribe_tools = {t.name: t for t in scribe.registry.list_tools()}
    assert {"search_knowledge", "manage_knowledge", "vault_note"}.issubset(scribe_tools.keys())

    created_note = await scribe_tools["vault_note"].run(
        db,
        operator_user,
        action="upsert",
        title_or_path="Startup Playbook",
        content="# Startup Playbook\nFocus on direct founder outreach.",
        links=["Nexus ICP"],
        category="projects",
    )
    assert created_note.success is True

    # Planner CAN read the note Scribe created
    read_by_planner = await planner_tools["vault_note"].run(
        db, operator_user, action="read", title_or_path="Startup Playbook"
    )
    assert read_by_planner.success is True
    assert "direct founder outreach" in read_by_planner.data["content"]
    assert "[[Nexus ICP]]" in read_by_planner.data["content"]

    # Test merge + archive + resolve_review via manage_knowledge
    manage = ManageKnowledgeTool(principal="iris_core")
    n1, _ = knowledge_service.resolve_node(db, user_id=operator_user.id, name="IRIS Labs", node_type="project")
    n2, _ = knowledge_service.resolve_node(db, user_id=operator_user.id, name="IRIS Startup", node_type="project")
    c_dup, _ = knowledge_service.create_claim(
        db, user_id=operator_user.id, node=n2, text="IRIS Startup builds personal AI OS."
    )
    review = KnowledgeReview(
        user_id=operator_user.id,
        review_type="contradiction",
        target_type="claim",
        target_id=c_dup.id,
        status="open",
        reason="Conflicting target date",
        details={},
    )
    db.add(review)
    db.commit()

    merged = await manage.run(db, operator_user, action="merge", node_id=n2.id, target_node_id=n1.id)
    assert merged.success is True
    assert merged.data["moved_claims"] == 1

    listed_reviews = await manage.run(db, operator_user, action="resolve_review")
    assert listed_reviews.success is True
    assert any(r["review_id"] == review.id for r in listed_reviews.data["pending_reviews"])

    resolved = await manage.run(
        db,
        operator_user,
        action="resolve_review",
        review_id=review.id,
        resolution="resolved",
        winning_claim_id=c_dup.id,
        reason="Confirmed by user",
    )
    assert resolved.success is True
    assert resolved.data["status"] == "resolved"

    archived = await manage.run(db, operator_user, action="archive", claim_id=c_dup.id)
    assert archived.success is True

    # GovernedCoworkerRegistry blocks unauthorized writes from restricted coworkers
    restricted_cw = Coworker(
        id="cw-restricted-1",
        user_id=operator_user.id,
        name="Restricted Analyst",
        role="Research",
        allowed_capabilities=["search_knowledge"],
        permission_profile={},
    )
    db.add(restricted_cw)
    db.flush()
    cw_task = CoworkerTask(
        id="cw-task-restricted-1",
        user_id=operator_user.id,
        coworker_id=restricted_cw.id,
        instruction="Read notes only",
        required_capabilities=["search_knowledge"],
    )
    db.add(cw_task)
    db.commit()

    gov_registry = GovernedCoworkerRegistry(db, operator_user, restricted_cw, cw_task)
    blocked = await gov_registry.execute(
        "manage_knowledge", db, operator_user, {"action": "capture", "text": "Sneaky write"}
    )
    assert blocked.success is False
    assert "not granted" in (blocked.error or "").lower()

    # Even if granted manage_knowledge, mutating calls require HITL CoworkerApprovalInterrupt
    privileged_cw = Coworker(
        id="cw-privileged-1",
        user_id=operator_user.id,
        name="Governed Scribe",
        role="Docs",
        allowed_capabilities=["manage_knowledge"],
        permission_profile={},
    )
    db.add(privileged_cw)
    db.flush()
    priv_task = CoworkerTask(
        id="cw-task-privileged-1",
        user_id=operator_user.id,
        coworker_id=privileged_cw.id,
        instruction="Capture fact",
        required_capabilities=["manage_knowledge"],
    )
    db.add(priv_task)
    db.commit()

    priv_registry = GovernedCoworkerRegistry(db, operator_user, privileged_cw, priv_task)
    with pytest.raises(CoworkerApprovalInterrupt):
        await priv_registry.execute(
            "manage_knowledge", db, operator_user, {"action": "capture", "text": "Needs approval"}
        )
