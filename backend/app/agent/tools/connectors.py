"""Wave 3B Unified External Connector Tools: Web Research, Reminders & Content Intake."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import RiskLevel, Tool
from app.models.user import User
from app.services.content_intake import ContentIntakeService, default_content_intake_service
from app.services.reminders import DEFAULT_TIMEZONE, ReminderService, default_reminder_service
from app.services.web_research import WebResearchService, default_web_research_service


class WebResearchParams(BaseModel):
    mode: Literal["search", "read_url"] = Field(
        default="search",
        description="'search' for live web search or 'read_url' to extract clean text from a specific public URL.",
    )
    query: str | None = Field(default=None, description="Search query when mode='search'.")
    url: str | None = Field(default=None, description="Public http(s) URL to read when mode='read_url'.")
    max_results: int = Field(default=5, ge=1, le=10, description="Max search results (1-10) when mode='search'.")


class WebResearchTool(Tool):
    name = "web_research"
    description = (
        "Live SSRF-safe web search and clean webpage reader. "
        "Use mode='search' with query for up-to-date facts/docs/news, or mode='read_url' with url to read a page."
    )
    parameters_schema = WebResearchParams
    read_only = True
    risk_level = RiskLevel.READ_ONLY
    category = "connectors"

    def __init__(self, service: WebResearchService | None = None) -> None:
        self._service = service

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:  # noqa: ARG002
        params = WebResearchParams.model_validate(kwargs)
        svc = self._service or default_web_research_service
        if params.mode == "read_url":
            if not (params.url or "").strip():
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error="Parameter 'url' is required when mode='read_url'.",
                    summary="Missing URL for read_url.",
                )
            data = await svc.read_url(params.url, db=db)
            if not data.get("ok"):
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    data=data,
                    error=str(data.get("error") or "Failed to read URL."),
                    summary=f"Could not read {params.url}: {data.get('error')}",
                )
            return ToolResult(
                tool_name=self.name,
                success=True,
                data=data,
                summary=f"Read '{data.get('title')}' ({data.get('chars', 0)} chars) from {data.get('domain')}.",
            )

        if not (params.query or "").strip():
            return ToolResult(
                tool_name=self.name,
                success=False,
                error="Parameter 'query' is required when mode='search'.",
                summary="Missing query for web search.",
            )
        data = await svc.search(params.query, max_results=params.max_results, db=db)
        if not data.get("ok"):
            return ToolResult(
                tool_name=self.name,
                success=False,
                data=data,
                error=str(data.get("error") or "Web search failed."),
                summary=f"Web search failed: {data.get('error')}",
            )
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=data,
            summary=f"Found {data.get('count', 0)} web results via {data.get('provider')} for '{params.query}'.",
        )


class ManageRemindersParams(BaseModel):
    action: Literal["create", "list", "snooze", "complete", "cancel"] = Field(
        default="list",
        description="Reminder action: create, list, snooze, complete, or cancel.",
    )
    title: str | None = Field(default=None, description="Reminder title (required for action='create').")
    due_at: str | None = Field(
        default=None,
        description="ISO timestamp (naive interpreted in timezone, default Asia/Kolkata).",
    )
    in_minutes: int | None = Field(
        default=None,
        ge=1,
        le=43200,
        description="Relative offset in minutes from now (e.g. 30 for 30 minutes).",
    )
    notes: str = Field(default="", description="Optional reminder notes.")
    timezone: str = Field(default=DEFAULT_TIMEZONE, description="IANA timezone (default Asia/Kolkata).")
    recurrence: Literal["none", "daily", "weekdays", "weekly"] = Field(
        default="none",
        description="Optional recurrence pattern.",
    )
    project_slug: str | None = Field(default=None, description="Optional project slug.")
    reminder_id: str | None = Field(
        default=None,
        description="Reminder ID (required for snooze, complete, cancel).",
    )
    minutes: int = Field(default=15, ge=1, le=10080, description="Snooze duration in minutes.")
    status: str | None = Field(default=None, description="Optional status filter for action='list'.")


class ManageRemindersTool(Tool):
    name = "manage_reminders"
    description = (
        "Create, list, snooze, complete, or cancel timezone-aware reminders (default Asia/Kolkata). "
        "Supports ISO timestamps or relative in_minutes offsets and daily/weekdays/weekly recurrence."
    )
    parameters_schema = ManageRemindersParams
    read_only = False
    risk_level = RiskLevel.ORDINARY_WRITE
    category = "connectors"

    def __init__(self, service: ReminderService | None = None) -> None:
        self._service = service

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:  # noqa: ARG002
        params = ManageRemindersParams.model_validate(kwargs)
        svc = self._service or default_reminder_service
        try:
            if params.action == "create":
                if not (params.title or "").strip():
                    return ToolResult(
                        tool_name=self.name,
                        success=False,
                        error="Parameter 'title' is required for action='create'.",
                        summary="Missing reminder title.",
                    )
                item = await asyncio.to_thread(
                    svc.create_reminder,
                    db,
                    title=params.title,
                    due_at=params.due_at,
                    in_minutes=params.in_minutes,
                    notes=params.notes,
                    timezone_name=params.timezone,
                    recurrence=params.recurrence,
                    project_slug=params.project_slug,
                )
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data=item,
                    summary=f"Created reminder '{item['title']}' ({item['id']}) due at {item['due_at_local']}.",
                )

            if params.action == "list":
                items = await asyncio.to_thread(svc.list_reminders, db, status=params.status)
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data={"reminders": items, "count": len(items)},
                    summary=f"Found {len(items)} reminder(s).",
                )

            if not (params.reminder_id or "").strip():
                return ToolResult(
                    tool_name=self.name,
                    success=False,
                    error=f"Parameter 'reminder_id' is required for action='{params.action}'.",
                    summary=f"Missing reminder_id for {params.action}.",
                )

            if params.action == "snooze":
                item = await asyncio.to_thread(
                    svc.snooze_reminder,
                    db,
                    params.reminder_id,
                    minutes=params.minutes,
                    until=params.due_at,
                )
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data=item,
                    summary=f"Snoozed reminder '{item['title']}' until {item['due_at_local']}.",
                )

            if params.action == "complete":
                item = await asyncio.to_thread(svc.complete_reminder, db, params.reminder_id)
                msg = (
                    f"Completed recurring reminder '{item['title']}' (next due: {item['due_at_local']})."
                    if item.get("rolled_over")
                    else f"Completed reminder '{item['title']}'."
                )
                return ToolResult(tool_name=self.name, success=True, data=item, summary=msg)

            item = await asyncio.to_thread(svc.cancel_reminder, db, params.reminder_id)
            return ToolResult(
                tool_name=self.name,
                success=True,
                data=item,
                summary=f"Cancelled reminder '{item['title']}'.",
            )
        except ValueError as exc:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=str(exc),
                summary=f"Reminder action failed: {exc}",
            )


class IngestLinkParams(BaseModel):
    url: str = Field(..., description="Public URL to save (GitHub repo, article, docs, YouTube, or Instagram reel/post).")
    note: str = Field(default="", description="Optional user note, caption, or context to attach.")
    project: str | None = Field(default=None, description="Optional project slug to anchor this knowledge under.")
    source_type: Literal["auto", "github", "article", "docs", "youtube", "instagram"] = Field(
        default="auto",
        description="Source type override or 'auto' detection.",
    )


class IngestLinkTool(Tool):
    name = "ingest_link"
    description = (
        "Save and deduplicate a GitHub repo, article, docs page, YouTube link, or Instagram reel/post "
        "(with optional note) into IRIS Brain v2 knowledge graph with automatic tech/concept bridges."
    )
    parameters_schema = IngestLinkParams
    read_only = False
    risk_level = RiskLevel.ORDINARY_WRITE
    category = "connectors"

    def __init__(self, service: ContentIntakeService | None = None) -> None:
        self._service = service

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:  # noqa: ARG002
        params = IngestLinkParams.model_validate(kwargs)
        svc = self._service or default_content_intake_service
        data = await svc.ingest_url(
            db,
            params.url,
            note=params.note,
            project=params.project,
            source_type=params.source_type,
        )
        if not data.get("ok"):
            return ToolResult(
                tool_name=self.name,
                success=False,
                data=data,
                error=str(data.get("error") or "Failed to ingest link."),
                summary=f"Could not ingest {params.url}: {data.get('error')}",
            )
        if data.get("skipped_duplicate"):
            return ToolResult(
                tool_name=self.name,
                success=True,
                data=data,
                summary=f"Link already saved in IRIS Brain (NOOP duplicate): {data.get('title')}.",
            )
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=data,
            summary=f"Saved '{data.get('title')}' ({data.get('source_type')}) into IRIS Brain under {data.get('anchor_key')}.",
        )


def connector_tools() -> list[Tool]:
    """Return all Wave 3B external connector tools."""
    return [
        WebResearchTool(),
        ManageRemindersTool(),
        IngestLinkTool(),
    ]
