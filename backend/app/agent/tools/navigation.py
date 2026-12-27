"""Self-navigation tool (`navigate_iris_ui`) emitting `iris_navigate` events over `WS /api/events`."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import RiskLevel, Tool
from app.core.egress_safety import egress_redact
from app.models.user import User
from app.services.event_bus import event_bus

_LENS_TABS: dict[str, set[str]] = {
    "horizon": {"overview", "priorities", "schedule", "routines", "projects", "finance", "fitness", "diary"},
    "vault": {"graph", "vault", "memories", "mesh"},
}

_STANDALONE_ROUTES: dict[str, str] = {
    "/agy": "/agy",
    "agy": "/agy",
    "terminal": "/agy",
    "/terminal": "/agy",
    "antigravity": "/agy",
    "/settings": "/settings",
    "settings": "/settings",
    "/startup": "/startup",
    "startup": "/startup",
    "/college": "/college",
    "college": "/college",
    "/internship": "/internship",
    "internship": "/internship",
    "/insights": "/insights",
    "insights": "/insights",
    "analytics": "/insights",
    "/modules": "/modules",
    "modules": "/modules",
}

_DRAWER_ALIASES: dict[str, str] = {
    "settings_overlay": "settings_overlay",
    "settings overlay": "settings_overlay",
    "history_drawer": "history_drawer",
    "history drawer": "history_drawer",
    "chat history": "history_drawer",
    "conversation history": "history_drawer",
    "studio_inspector": "studio_inspector",
    "studio inspector": "studio_inspector",
    "context deck": "studio_inspector",
    "context inspector": "studio_inspector",
    "agy_drawer": "agy_drawer",
    "agy drawer": "agy_drawer",
    "antigravity drawer": "agy_drawer",
    "terminal drawer": "agy_drawer",
}

_BRAIN_OBSERVATORY_ALIASES: frozenset[str] = frozenset({
    "brain_observatory",
    "brain observatory",
    "3d brain",
    "3d brain observatory",
    "observatory",
    "brain-ui",
    "brain ui",
    "knowledge graph",
    "brain graph",
    "brain",
})

_FRIENDLY_LENS_ALIASES: dict[str, tuple[str, str | None]] = {
    "home": ("home", None),
    "/home": ("home", None),
    "dashboard": ("home", None),
    "studio": ("studio", None),
    "chat": ("studio", None),
    "/chat": ("studio", None),
    "conversations": ("studio", None),
    "/conversations": ("studio", None),
    "horizon": ("horizon", "overview"),
    "today": ("horizon", "overview"),
    "/today": ("horizon", "overview"),
    "overview": ("horizon", "overview"),
    "focus": ("horizon", "overview"),
    "/focus": ("horizon", "overview"),
    "tasks": ("horizon", "priorities"),
    "/tasks": ("horizon", "priorities"),
    "priorities": ("horizon", "priorities"),
    "todo": ("horizon", "priorities"),
    "to-do": ("horizon", "priorities"),
    "schedule": ("horizon", "schedule"),
    "/schedule": ("horizon", "schedule"),
    "calendar": ("horizon", "schedule"),
    "time blocks": ("horizon", "schedule"),
    "routines": ("horizon", "routines"),
    "habits": ("horizon", "routines"),
    "projects": ("horizon", "projects"),
    "/projects": ("horizon", "projects"),
    "goals": ("horizon", "projects"),
    "/goals": ("horizon", "projects"),
    "finance": ("horizon", "finance"),
    "/finance": ("horizon", "finance"),
    "finances": ("horizon", "finance"),
    "money": ("horizon", "finance"),
    "budget": ("horizon", "finance"),
    "expenses": ("horizon", "finance"),
    "fitness": ("horizon", "fitness"),
    "gym": ("horizon", "fitness"),
    "/gym": ("horizon", "fitness"),
    "workout": ("horizon", "fitness"),
    "workouts": ("horizon", "fitness"),
    "diary": ("horizon", "diary"),
    "/diary": ("horizon", "diary"),
    "journal": ("horizon", "diary"),
    "notes": ("horizon", "diary"),
    "fleet": ("fleet", None),
    "coworkers": ("fleet", None),
    "/coworkers": ("fleet", None),
    "agents": ("fleet", None),
    "vault": ("vault", "vault"),
    "knowledge": ("vault", "vault"),
    "/knowledge": ("vault", "vault"),
    "knowledge vault": ("vault", "vault"),
    "graph": ("vault", "graph"),
    "vault graph": ("vault", "graph"),
    "memories": ("vault", "memories"),
    "memory": ("vault", "memories"),
    "/memory": ("vault", "memories"),
    "mesh": ("vault", "mesh"),
    "/mesh": ("vault", "mesh"),
    "devices": ("vault", "mesh"),
    "/devices": ("vault", "mesh"),
    "laptop": ("vault", "mesh"),
    "phone": ("vault", "mesh"),
}


def resolve_navigation_target(
    destination: str,
    *,
    tab: str | None = None,
    conversation_id: int | None = None,
    focus: str | None = None,
    source: str = "text_chat",
) -> dict[str, Any]:
    """Normalize a friendly destination alias into a canonical `iris_navigate` event payload."""
    raw_dest = (destination or "").strip()
    key = raw_dest.lower().replace("-", " ").strip()
    raw_key = raw_dest.lower().strip()
    clean_tab = (tab or "").strip().lower() or None
    clean_focus = (focus or "").strip()[:120] or None

    params: dict[str, Any] = {}
    if conversation_id and int(conversation_id) > 0:
        params["c"] = int(conversation_id)
    if clean_focus:
        params["focus"] = clean_focus

    # 1. 3D Brain Observatory (`http://127.0.0.1:5179`)
    if raw_key in _BRAIN_OBSERVATORY_ALIASES or key in _BRAIN_OBSERVATORY_ALIASES:
        obs_url = "http://127.0.0.1:5179"
        if clean_focus:
            obs_url = f"{obs_url}?{urlencode({'focus': clean_focus})}"
        return {
            "type": "iris_navigate",
            "target": "brain_observatory",
            "lens": None,
            "tab": None,
            "route": obs_url,
            "params": params,
            "label": "3D Brain Observatory",
            "source": source,
        }

    # 2. UI Drawers / Overlays
    drawer = _DRAWER_ALIASES.get(raw_key) or _DRAWER_ALIASES.get(key)
    if drawer:
        params["drawer"] = drawer
        return {
            "type": "iris_navigate",
            "target": "drawer",
            "lens": None,
            "tab": drawer,
            "route": None,
            "params": params,
            "label": drawer.replace("_", " ").title(),
            "source": source,
        }

    # 3. Standalone Routes
    standalone = _STANDALONE_ROUTES.get(raw_key) or _STANDALONE_ROUTES.get(key)
    if standalone:
        return {
            "type": "iris_navigate",
            "target": "route",
            "lens": None,
            "tab": None,
            "route": standalone,
            "params": params,
            "label": standalone.lstrip("/").title(),
            "source": source,
        }

    # 4. Lenses & Sub-Tabs (`/?lens=<lens>&tab=<tab>`)
    lens_pair = _FRIENDLY_LENS_ALIASES.get(raw_key) or _FRIENDLY_LENS_ALIASES.get(key)
    if lens_pair is None:
        # Handle "horizon/finance" or "vault/memories" slash syntax
        if "/" in raw_key and not raw_key.startswith("/"):
            parts = [p.strip() for p in raw_key.split("/", 1)]
            if parts[0] in {"home", "studio", "horizon", "fleet", "vault"}:
                lens_pair = (parts[0], parts[1] or None)

    if lens_pair is None:
        raise ValueError(
            f"Unknown IRIS destination '{destination}'. Valid targets include home, studio, tasks, "
            "schedule, finance, fitness, diary, projects, fleet, vault, memories, mesh, brain_observatory, "
            "agy_drawer, /agy, /settings, /startup, /insights."
        )

    lens, default_tab = lens_pair
    resolved_tab = clean_tab or default_tab
    if lens in _LENS_TABS and resolved_tab and resolved_tab not in _LENS_TABS[lens]:
        # Allow alias inside tab param too (e.g. tab="tasks" -> "priorities")
        tab_alias = _FRIENDLY_LENS_ALIASES.get(resolved_tab)
        if tab_alias and tab_alias[0] == lens and tab_alias[1]:
            resolved_tab = tab_alias[1]
        else:
            resolved_tab = default_tab

    query_pairs: dict[str, Any] = {"lens": lens}
    if resolved_tab:
        query_pairs["tab"] = resolved_tab
    if lens == "studio" and conversation_id and int(conversation_id) > 0:
        query_pairs["c"] = int(conversation_id)
    route = f"/?{urlencode(query_pairs)}"

    label = f"{lens.title()} ({resolved_tab})" if resolved_tab else lens.title()
    return {
        "type": "iris_navigate",
        "target": "lens",
        "lens": lens,
        "tab": resolved_tab,
        "route": route,
        "params": params,
        "label": label,
        "source": source,
    }


def emit_iris_navigation(
    destination: str,
    *,
    tab: str | None = None,
    conversation_id: int | None = None,
    focus: str | None = None,
    source: str = "text_chat",
) -> dict[str, Any]:
    """Resolve destination and broadcast `iris_navigate` over `WS /api/events`."""
    payload = resolve_navigation_target(
        destination,
        tab=tab,
        conversation_id=conversation_id,
        focus=focus,
        source=source,
    )
    safe_payload = egress_redact(payload)
    event_bus.publish(safe_payload)
    return safe_payload


class NavigateIrisUIParams(BaseModel):
    destination: str = Field(
        ...,
        description=(
            "Target IRIS screen, lens, drawer, or observatory (e.g. 'finance', 'tasks', 'schedule', "
            "'projects', 'fitness', 'diary', 'studio', 'home', 'fleet', 'vault', 'memories', 'mesh', "
            "'brain_observatory', 'agy_drawer', 'history_drawer', 'settings_overlay', '/agy', '/settings', '/startup')."
        ),
    )
    tab: str | None = Field(default=None, description="Optional sub-tab within Horizon or Vault lens.")
    conversation_id: int | None = Field(default=None, description="Optional chat thread ID when opening Studio.")
    focus: str | None = Field(default=None, description="Optional focus query/node when opening Brain Observatory.")
    source: str = Field(default="text_chat", description="Origin channel ('text_chat' or 'voice_live').")


class NavigateIrisUITool(Tool):
    name = "navigate_iris_ui"
    description = (
        "Navigate the live IRIS interface to any lens, tab, standalone route, UI drawer/overlay, "
        "or the 3D Brain Observatory in real time."
    )
    parameters_schema = NavigateIrisUIParams
    read_only = True
    risk_level = RiskLevel.READ_ONLY

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:  # noqa: ARG002
        params = NavigateIrisUIParams.model_validate(kwargs)
        try:
            payload = emit_iris_navigation(
                params.destination,
                tab=params.tab,
                conversation_id=params.conversation_id,
                focus=params.focus,
                source=params.source or "text_chat",
            )
        except ValueError as exc:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=str(exc),
                summary=str(exc),
            )
        label = payload.get("label") or params.destination
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=payload,
            summary=f"Navigated IRIS UI to {label}.",
        )


def navigation_tools() -> list[Tool]:
    return [NavigateIrisUITool()]
