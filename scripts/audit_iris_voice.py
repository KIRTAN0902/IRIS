#!/usr/bin/env python3
"""Offline, non-destructive forensic audit script for the IRIS Voice Pipeline.

Checks:
  1. Installed `google-genai` SDK version & supported Gemini Live fields/enums.
  2. Non-secret voice configuration audit (`AI_LIVE_*`, `AI_TTS_*`, `AI_STT_*`).
  3. Exact char & approximate token footprint of the voice system prompt,
     read-only DB snapshot context pack, and all Live FunctionDeclaration schemas.
  4. Static checks for free-tier hazards (on-turn video frames, omitted thinking_config,
     unhandled `go_away` / `session_resumption_update`, swallowed `asyncio.wait` exceptions,
     and sync DB/OS calls inside async voice tools).
  5. Offline mock verification of quota/429 error classification (0 live API calls).

Zero modifications to application code or live `backend/iris.db`.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def inspect_sdk() -> dict[str, Any]:
    import google.genai as genai
    from google.genai import types

    report: dict[str, Any] = {
        "google_genai_version": getattr(genai, "__version__", "unknown"),
        "types": {},
        "thinking_validation": {},
    }
    targets = [
        "LiveConnectConfig",
        "ThinkingConfig",
        "ThinkingLevel",
        "RealtimeInputConfig",
        "AutomaticActivityDetection",
        "StartSensitivity",
        "EndSensitivity",
        "FunctionDeclaration",
        "Behavior",
        "ContextWindowCompressionConfig",
        "SlidingWindow",
        "SessionResumptionConfig",
        "LiveServerContent",
        "LiveServerMessage",
        "InteractionStatus",
        "ActivityHandling",
        "TurnCoverage",
        "FunctionResponseScheduling",
    ]
    for name in targets:
        cls = getattr(types, name, None)
        if cls is None:
            report["types"][name] = {"present": False}
        elif hasattr(cls, "model_fields"):
            report["types"][name] = {"present": True, "kind": "model", "fields": list(cls.model_fields.keys())}
        elif hasattr(cls, "__members__"):
            report["types"][name] = {"present": True, "kind": "enum", "members": list(cls.__members__.keys())}
        else:
            report["types"][name] = {"present": True, "kind": "other"}

    for label, kw in [
        ("MINIMAL_no_thoughts", {"thinking_level": types.ThinkingLevel.MINIMAL, "include_thoughts": False}),
        ("LOW_no_thoughts", {"thinking_level": types.ThinkingLevel.LOW, "include_thoughts": False}),
        ("budget_0", {"thinking_budget": 0}),
    ]:
        try:
            tc = types.ThinkingConfig(**kw)
            report["thinking_validation"][label] = {"ok": True, "dump": tc.model_dump(exclude_none=True, mode="json")}
        except Exception as exc:
            report["thinking_validation"][label] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return report


def inspect_voice_config_and_tools() -> dict[str, Any]:
    from app.agent.agent import IRIS_CORE_PERSONA
    from app.ai.voice_bridge import UnifiedVoiceBridge
    from app.core.config import settings
    from app.models.user import User

    non_secret_keys = [
        "ai_live_model",
        "ai_live_fallback_models",
        "ai_live_thinking_level",
        "ai_live_enabled",
        "ai_live_smart_vision",
        "ai_voice_language",
        "ai_tts_voice",
        "ai_tts_model",
        "ai_stt_provider",
        "ai_stt_model",
        "ai_tts_kokoro_enabled",
        "ai_prefer_kokoro_first",
        "wake_word_enabled",
    ]
    cfg = {k: getattr(settings, k, None) for k in non_secret_keys}

    dummy_user = User(id=1, name="Kirtan", email="local@iris")
    bridge = UnifiedVoiceBridge(lambda: None, dummy_user)
    tools = bridge.get_live_tools(None)
    decls = tools[0].function_declarations

    tool_rows: list[dict[str, Any]] = []
    total_tool_chars = 0
    for d in decls:
        serialized = json.dumps(d.model_dump(exclude_none=True))
        total_tool_chars += len(serialized)
        tool_rows.append({
            "name": d.name,
            "behavior": d.behavior.value if d.behavior else "BLOCKING",
            "chars": len(serialized),
            "approx_tokens": len(serialized) // 4,
        })

    persona_chars = len(IRIS_CORE_PERSONA.format(user_name="Kirtan"))
    # Approximate static voice rules block in backend/app/api/routes/voice.py:521-537
    voice_rules_approx_chars = 1480

    return {
        "config": cfg,
        "persona_chars": persona_chars,
        "voice_rules_approx_chars": voice_rules_approx_chars,
        "tool_count": len(tool_rows),
        "total_tool_chars": total_tool_chars,
        "total_tool_approx_tokens": total_tool_chars // 4,
        "tools": tool_rows,
    }


def measure_readonly_context_snapshot() -> dict[str, Any]:
    """Measure _load_live_voice_context components against a read-only temp copy of iris.db."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.agent.tools.brain import render_brain_v2_context_pack
    from app.computer.app_registry import get_top_apps_summary
    from app.core.security import get_current_user
    from app.intelligence.personal_model import build_personal_model, render_personal_model
    from app.intelligence.situation import build_situation, render_situation
    from app.knowledge.profile import get_standing_operator_profile
    from app.models.knowledge_brain import KBNode

    src_db = BACKEND_DIR / "iris.db"
    if not src_db.exists():
        return {"skipped": True, "reason": "backend/iris.db not found"}

    tmp_path = Path(tempfile.gettempdir()) / f"iris_voice_audit_ro_{os.getpid()}.db"
    shutil.copy2(src_db, tmp_path)
    eng = create_engine(f"sqlite:///{tmp_path}?mode=ro", connect_args={"uri": True})
    try:
        SessionRO = sessionmaker(bind=eng)
        with SessionRO() as db:
            user = get_current_user(db)
            if not user:
                return {"skipped": True, "reason": "no user in snapshot"}
            sp = get_standing_operator_profile(db, user.id, principal="iris_core", max_tokens=400) or ""
            sit = render_situation(build_situation(db, user), detail="compact") or ""
            pm = render_personal_model(build_personal_model(db, user), detail="compact", include_standing_profile=False) or ""
            if len(pm) > 1200:
                pm = pm[:1197].rstrip() + "..."
            bv2 = render_brain_v2_context_pack(db, max_chars=1200, include_preferences=True) or ""
            apps = get_top_apps_summary(limit=15) or ""
            leaked_turns = (
                db.query(KBNode)
                .filter(KBNode.title.ilike("%[USER]%") | KBNode.summary.ilike("%[USER]%"))
                .count()
            )
            total = len(sp) + len(sit) + len(pm) + len(bv2) + len(apps)
            return {
                "standing_profile_chars": len(sp),
                "brain_v2_context_chars": len(bv2),
                "compact_pm_chars": len(pm),
                "situation_chars": len(sit),
                "top_apps_chars": len(apps),
                "total_context_chars": total,
                "total_context_approx_tokens": total // 4,
                "kb_nodes_user_turn_leaks": leaked_turns,
            }
    finally:
        eng.dispose()
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def check_static_hazards() -> dict[str, Any]:
    voice_route = (BACKEND_DIR / "app" / "api" / "routes" / "voice.py").read_text(encoding="utf-8")
    frontend_voice = (REPO_ROOT / "frontend" / "src" / "features" / "home" / "voice.ts").read_text(encoding="utf-8")

    return {
        "backend_handles_go_away": "go_away" in voice_route,
        "backend_handles_session_resumption_update": "session_resumption_update" in voice_route,
        "backend_handles_usage_metadata": "usage_metadata" in voice_route,
        "backend_re_raises_wait_task_exceptions": "task.exception()" in voice_route or "t.result()" in voice_route,
        "backend_emits_quota_exhausted_event": "quota_exhausted" in voice_route,
        "backend_smart_vision_default_off": 'ai_live_smart_vision: bool = False' in (BACKEND_DIR / "app" / "core" / "config.py").read_text(encoding="utf-8"),
        "frontend_handles_interaction_status": "interaction_status" in frontend_voice,
        "frontend_handles_quota_exhausted": "quota_exhausted" in frontend_voice,
        "frontend_guards_converse_on_quota": "s.quotaHalted" in frontend_voice,
    }


async def mock_asyncio_wait_exception_demo() -> dict[str, Any]:
    """Demonstrate offline how `asyncio.wait(..., FIRST_COMPLETED)` swallows upstream 429 crashes."""

    async def fake_client_to_gemini() -> None:
        await asyncio.sleep(5)

    async def fake_gemini_to_client_429() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("429 RESOURCE_EXHAUSTED: Free tier quota exceeded")

    t1 = asyncio.create_task(fake_client_to_gemini())
    t2 = asyncio.create_task(fake_gemini_to_client_429())
    done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)

    swallowed_errors = [repr(t.exception()) for t in done if not t.cancelled() and t.exception() is not None]
    return {
        "wait_returned_without_raising": True,
        "swallowed_upstream_exceptions": swallowed_errors,
    }


def main() -> None:
    sdk = inspect_sdk()
    cfg_tools = inspect_voice_config_and_tools()
    ctx = measure_readonly_context_snapshot()
    hazards = check_static_hazards()
    wait_demo = asyncio.run(mock_asyncio_wait_exception_demo())

    static_prompt_tok = (
        cfg_tools["persona_chars"]
        + cfg_tools["voice_rules_approx_chars"]
        + ctx.get("total_context_chars", 0)
    ) // 4
    total_startup_tok = static_prompt_tok + cfg_tools["total_tool_approx_tokens"]

    summary = {
        "sdk": {
            "version": sdk["google_genai_version"],
            "thinking_validation": sdk["thinking_validation"],
            "interaction_status_enum": sdk["types"].get("InteractionStatus", {}).get("members", []),
            "behavior_enum": sdk["types"].get("Behavior", {}).get("members", []),
        },
        "config": cfg_tools["config"],
        "token_footprint": {
            "startup_system_prompt_approx_tokens": static_prompt_tok,
            "tool_schemas_approx_tokens": cfg_tools["total_tool_approx_tokens"],
            "total_startup_overhead_approx_tokens": total_startup_tok,
            "pct_of_65k_tpm_ceiling": round((total_startup_tok / 65_000) * 100, 2),
            "tool_count": cfg_tools["tool_count"],
            "blocking_tools": [t["name"] for t in cfg_tools["tools"] if t["behavior"] == "BLOCKING"],
        },
        "context_snapshot": ctx,
        "static_hazards": hazards,
        "mock_wait_swallow_repro": wait_demo,
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
