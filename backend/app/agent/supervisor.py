"""IrisSupervisor: Orchestrator for multi-agent delegation and deterministic fast-paths.

The user talks ONLY with IRIS Core (the Orchestrator).
The Orchestrator:
1. Intercepts fast-path state queries & actions deterministically with 0 LLM latency and 0 rate-limit usage:
   - "what's my task?" / "what should I do?" -> instant contextual recommendation
   - "task done" / "completed task" -> instant task completion + next recommendation
   - "gym done" / "workout completed" -> instant habit/workout tick-off
   - "lock pc" / "ring phone" / "launch agy" -> direct workstation execution
2. For domain-specific complex instructions, delegates to specialized sub-agents:
   - Operator: Workstation CLI, files, app launching, autonomous coding
   - Planner: Chronos schedule planning, calendar time blocks, task management
   - Scribe: Diary & notes notebook, workout/habit logs, finance & startup tracking
   - BUBBA: Gmail triage & drafting, Google Drive search & reading
3. Synthesizes reports into a unified, transparent user response.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.agent.agents.base_agent import SubAgentReport
from app.agent.agents.bubba import get_bubba_agent
from app.agent.agents.developer import get_developer_agent
from app.agent.agents.notification import get_notification_agent
from app.agent.agents.operator import get_operator_agent
from app.agent.agents.planner import get_planner_agent
from app.agent.agents.scribe import get_scribe_agent
from app.agent.agents.workspace import get_workspace_agent
from app.agent.schemas import AgentResponseSchema
from app.agent.tools.mesh import LockWorkstationTool, RingMyPhoneTool
from app.agent.tools.tasks import CompleteTaskTool
from app.ai.deadline import get_current_deadline
from app.core.config import settings
from app.core.logging import get_logger
from app.intelligence.decision_engine import deterministic_decision
from app.models.ai_memory import AIMemory
from app.models.enums import TaskStatus, TimeBlockStatus
from app.models.task import Task
from app.models.time_block import TimeBlock
from app.models.user import User
from app.services import habit_service
from app.services.agy_bridge import NATIVE_SLASH_COMMANDS, AgyError, agy_manager
from app.services.memory_service import memory_service
from app.utils.datetime import to_local, utcnow

logger = get_logger("iris.agent.supervisor")


class IrisSupervisor:
    """Supervises and coordinates sub-agent workers while managing fast-path queries."""

    def __init__(self) -> None:
        pass

    def recommend_coworker(self, db: Session, user: User, instruction: str,
                           required_capabilities: list[str] | None = None) -> dict[str, Any] | None:
        """Select an available configured worker; IRIS Supervisor retains routing authority."""
        # Computer control is strictly an IRIS Core tool, not a coworker
        inst_lower = instruction.lower()
        comp_phrases = {
            "notepad", "calculator", "calc", "calc.exe", "chrome", "edge", "browser", "type ", "click ", "press key", "press enter", "hotkey",
            "screenshot", "screen capture", "focus window", "close window", "minimize window",
            "maximize window", "computer control", "open application", "open app", "paste clipboard",
            "copy to clipboard", "clipboard", "switch between", "switch window", "observe screen",
        }
        if any(p in inst_lower for p in comp_phrases):
            return None

        from app.models.coworker import Coworker, CoworkerTask

        required = set(required_capabilities or [])
        candidates = db.query(Coworker).filter_by(user_id=user.id, availability=True).all()
        scored: list[tuple[int, Coworker]] = []
        words = set(re.findall(r"[a-z]{4,}", instruction.lower()))
        role_terms = {
            "developer": {"code", "coding", "implement", "debug", "software", "feature", "tests", "git", "repo", "refactor"},
            "workspace": {"email", "emails", "gmail", "inbox", "drive", "gdrive", "slack", "channel", "draft", "document"},
            "notification": {"notification", "notifications", "gpay", "google pay", "upi", "event", "listener"},
            "scribe": {"write", "draft", "documentation", "prose", "report", "adr", "notes", "notebook", "summary", "summarise", "summarize"},
            "analyst": {"data", "analyse", "analyze", "numbers", "compare", "comparison", "metrics", "dataset"},
            "researcher": {"research", "sources", "evidence", "references", "investigate", "findings"},
            "writer": {"write", "draft", "documentation", "prose", "report", "wording"},
            "project manager": {"plan", "planning", "coordinate", "dependencies", "sequence", "schedule"},
        }
        for coworker in candidates:
            if coworker.status in {"working", "waiting_approval", "waiting_input", "paused", "stopped"}:
                continue
            available = set(coworker.allowed_capabilities or [])
            if not required.issubset(available):
                continue
            profile = " ".join([coworker.role, coworker.specialisation, coworker.description,
                                *(coworker.responsibilities or [])]).lower()
            overlap = len(words.intersection(set(re.findall(r"[a-z]{4,}", profile))))
            for role, terms in role_terms.items():
                if role in coworker.role.lower(): overlap += len(words.intersection(terms))
            active = db.query(CoworkerTask).filter_by(user_id=user.id, coworker_id=coworker.id).filter(
                CoworkerTask.status.in_(["queued", "running", "waiting_approval", "waiting_input", "paused"])
            ).count()
            scored.append((overlap * 10 - active, coworker))
        if not scored:
            return None
        scored.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
        score, chosen = scored[0]
        ambiguous = len(scored) > 1 and scored[1][0] == score
        return {"coworker_id": chosen.id, "name": chosen.name, "role": chosen.role,
                "specialisation": chosen.specialisation, "score": score,
                "requires_user_choice": ambiguous,
                "alternatives": [{"coworker_id": c.id, "name": c.name, "role": c.role}
                                 for _, c in scored[:5]]}

    # --- 1. Deterministic Fast-Path Interceptor -------------------------------

    def try_fast_path(
        self,
        db: Session,
        user: User,
        context: dict[str, Any],
        user_message: str,
    ) -> tuple[AgentResponseSchema | None, list[dict[str, Any]]]:
        """Try to answer or execute immediately via deterministic engine.

        Returns (response_schema, actions_executed) if handled; otherwise (None, []).
        """
        resp, actions = self._try_fast_path_impl(db, user, context, user_message)
        if resp is not None:
            resp.fast_path = True
            for a in actions:
                if isinstance(a, dict):
                    a["fast_path"] = True
        return resp, actions

    def _try_fast_path_impl(
        self,
        db: Session,
        user: User,
        context: dict[str, Any],
        user_message: str,
    ) -> tuple[AgentResponseSchema | None, list[dict[str, Any]]]:
        msg = user_message.strip()
        msg_lower = msg.lower()
        clean_msg = msg_lower.rstrip("?.! ").strip()
        norm_msg = re.sub(
            r"^(?:hey\s+iris[,:\s]*|iris[,:\s]*|can\s+you\s+(?:please\s+)?|could\s+you\s+(?:please\s+)?|would\s+you\s+(?:please\s+)?|will\s+you\s+(?:please\s+)?|please\s+)+",
            "",
            clean_msg,
            flags=re.IGNORECASE,
        ).strip()

        # A0. Persistent Antigravity terminal fast-paths (0 LLM tokens)
        session_words = msg.split()
        native_command = (
            session_words[0].lower() if session_words and session_words[0].startswith("/") else ""
        )
        if native_command in NATIVE_SLASH_COMMANDS:
            return self._fast_agy_slash(db, user, native_command)

        agy_match = re.match(r"^agy(?:\s+(.*))?$", msg, re.IGNORECASE | re.DOTALL)
        if agy_match:
            return self._fast_agy_command(db, user, (agy_match.group(1) or "").strip())

        bare_attach_match = re.match(
            r"^(?:attach(?:\s+to)?|switch(?:\s+to)?|cd(?:\s+into|\s+to)?|use)\s+(.+)$",
            clean_msg,
            re.IGNORECASE | re.DOTALL,
        )
        if bare_attach_match and not any(w in clean_msg.lower() for w in ("between", "window", "windows", "notepad", "calculator")):
            target_arg = bare_attach_match.group(1).strip()
            if target_arg.lower() in {
                "antigravity",
                "agy",
                "session",
                "agy session",
                "antigravity session",
                "workspace",
            }:
                return self._fast_agy_command(db, user, "")
            return self._fast_agy_command(db, user, f"attach {target_arg}")

        if clean_msg in {
            "attach antigravity",
            "attach agy",
            "open antigravity session",
            "start agy session",
        }:
            return self._fast_agy_command(db, user, "")

        changes_match = re.match(
            r"^(?:what did we change in|what changed in|last changes in|show agy diff for|show changes for)\s+(.+)$",
            clean_msg,
        )
        if changes_match:
            return self._fast_agy_changes(db, user, changes_match.group(1))

        expense_match = re.match(
            r"^(?:spent|paid|expense)\s+(\d+(?:\.\d+)?)\s+(?:on|for)\s+(.+)$",
            clean_msg,
        )
        if expense_match:
            return self._fast_log_expense(db, user, expense_match.group(1), expense_match.group(2))

        if "reflow schedule" in clean_msg or "pushed back by" in clean_msg:
            return self._fast_reflow_schedule(db, user, clean_msg)

        # A0.0 Desktop Execution Approval Interceptor
        approval_match = re.match(r"^(?:approve|authorized?|confirm|yes\s+execute)\s+(appr_[a-f0-9]{32})$", clean_msg, re.IGNORECASE)
        if approval_match:
            appr_token = approval_match.group(1).lower()
            from app.execution.policy import default_policy
            from app.execution.registry import desktop_executor
            from app.execution.contracts import ExecutionRequest
            rec = default_policy._approvals.get(appr_token)
            if not rec:
                return (
                    AgentResponseSchema(
                        thought="Approval token not found.",
                        actions=[],
                        message=f"❌ Approval token `{appr_token}` was not found or has expired.",
                        actions_summary=["Approval token invalid"],
                    ),
                    [{"tool_name": "approve_command", "success": False, "summary": "Invalid token"}],
                )
            req = ExecutionRequest(
                capability="shell_command",
                command=rec["command"],
                working_dir=rec["cwd"],
                approval_token=appr_token,
            )
            exec_res = desktop_executor.execute(req)
            status_emoji = "✅" if exec_res.is_success else "❌"
            out = (exec_res.stdout or exec_res.stderr or "Executed with no output.").strip()
            return (
                AgentResponseSchema(
                    thought=f"Authorized and executed approved command: {rec['command']}",
                    actions=[],
                    message=f"{status_emoji} **Authorized Execution Completed** (Exit {exec_res.exit_code}):\n```\n{out}\n```",
                    actions_summary=[f"Executed approved command {rec['command']}"],
                    evidence=[f"Approved token: {appr_token}"],
                ),
                [{"tool_name": "approve_command", "success": exec_res.is_success, "summary": f"Executed {rec['command']}"}],
            )

        # A0.1 Windows Computer Control Emergency Stop and Direct Task Interceptor
        if norm_msg in {
            "emergency stop",
            "kill switch",
            "emergency stop computer",
            "stop computer control",
            "abort computer control",
            "kill computer control",
        }:
            from app.computer.session import session_manager
            session_manager.trigger_kill_switch(source="chat_emergency_stop")
            return (
                AgentResponseSchema(
                    thought="Emergency kill switch triggered by user chat command.",
                    actions=[],
                    message="🚨 **Emergency Kill-Switch Engaged**: Computer control terminated immediately. All active sessions revoked.",
                    actions_summary=["Triggered emergency kill switch"],
                    evidence=["Kill-switch source: chat_emergency_stop"],
                ),
                [{"tool_name": "emergency_computer_stop", "success": True, "summary": "Kill switch engaged"}],
            )

        # Pattern 0: Open Notepad, type, and save to disk
        if re.match(
            r"(?i)^(?:open|launch)\s+notepad[\s,]+(?:and\s+)?(?:type|write)\s+.+[\s,]+(?:and\s+)?save\b",
            user_message.strip(),
            re.DOTALL,
        ):
            return self._fast_computer_task(user_message.strip())

        # Pattern 1: Open app and type
        comp_open_type_match = re.match(
            r"^(?:open|launch)\s+([a-zA-Z0-9_\-\.\s]+?)\s+(?:and\s+)?type\s+(.+)$",
            user_message.strip(),
            re.IGNORECASE | re.DOTALL,
        )
        if comp_open_type_match:
            app_target = comp_open_type_match.group(1).strip()
            text_target = comp_open_type_match.group(2).strip()
            if app_target.lower() in {"notepad", "calculator", "calc", "wordpad", "paint", "mspaint", "chrome", "edge"}:
                return self._fast_computer_task(f"open {app_target} and type {text_target}")

        # Pattern 1b: Chrome / Edge multi-step search, navigation, or comparison
        if re.match(
            r"(?i)^(?:open\s+(?:chrome|edge|browser)\s*(?:,?\s*and\s+)?|in\s+(?:chrome|edge|browser)\s+)(?:search|find|look\s*up|research|compare|go\s+to|navigate\s+to|visit)\b",
            user_message.strip(),
        ):
            return self._fast_computer_task(user_message.strip())

        # Pattern 2: Open desktop app
        comp_open_match = re.match(
            r"^(?:open|launch|start)\s+([a-zA-Z0-9_\-\.\s]+?)$",
            user_message.strip(),
            re.IGNORECASE,
        )
        if comp_open_match:
            app_target = comp_open_match.group(1).strip()
            if app_target.lower() in {"notepad", "calculator", "calc", "wordpad", "paint", "mspaint", "chrome", "edge"}:
                return self._fast_computer_task(f"open {app_target}")

        # Pattern 3: Copy to clipboard
        comp_copy_match = re.match(
            r"^(?:copy|set clipboard)\s+['\"]?(.+?)['\"]?(?:\s+(?:to|into)\s+(?:the\s+|my\s+)?clipboard)?$",
            user_message.strip(),
            re.IGNORECASE,
        )
        if comp_copy_match and not norm_msg.startswith("copy file"):
            return self._fast_computer_task(user_message.strip())

        # Pattern 4: Paste into app
        if re.match(r"(?i)^(?:paste(?:\s+clipboard(?:\s+text)?)?\s+(?:in|into|to)\s+([a-z0-9_\-\.\s]+?))$", norm_msg):
            return self._fast_computer_task(user_message.strip())

        # Pattern 5: Switch between windows
        if re.search(r"(?i)\bswitch between (?:two |two application |open )*windows\b", norm_msg) or re.match(r"(?i)^switch\s+(?:between\s+)?[a-z0-9_\-\.\s]+?\s+and\s+[a-z0-9_\-\.\s]+?$", norm_msg):
            return self._fast_computer_task(user_message.strip())

        # A. Quick Time / Date queries
        time_triggers = {
            "what time is it",
            "what's the time",
            "current time",
            "what day is today",
            "what date is today",
            "what is the time",
            "time please",
            "tell me the time",
        }
        if clean_msg in time_triggers:
            local_dt = to_local(utcnow(), user.timezone or "UTC")
            time_str = local_dt.strftime("%I:%M %p")
            date_str = local_dt.strftime("%A, %B %d, %Y")
            return (
                AgentResponseSchema(
                    thought="Direct local time query.",
                    actions=[],
                    message=f"🕒 It is currently **{time_str}** on {date_str} ({user.timezone or 'UTC'}).",
                    actions_summary=[],
                    evidence=[f"Current time: {time_str}"],
                ),
                [],
            )

        # B0. Direct "What are my today's tasks?" / "Today's tasks"
        today_tasks_triggers = {
            "what are my today's tasks",
            "what are my todays tasks",
            "what are my tasks for today",
            "what are my tasks today",
            "what are today's tasks",
            "what are todays tasks",
            "what are the tasks for today",
            "what are the tasks today",
            "today's tasks",
            "todays tasks",
            "today tasks",
            "my today's tasks",
            "my todays tasks",
            "my tasks today",
            "my tasks for today",
            "show today's tasks",
            "show todays tasks",
            "show my today's tasks",
            "show my todays tasks",
            "show my tasks for today",
            "show tasks for today",
            "show tasks today",
            "list today's tasks",
            "list todays tasks",
            "list my tasks for today",
            "list tasks for today",
            "list today tasks",
            "get today's tasks",
            "get todays tasks",
            "view today's tasks",
            "view todays tasks",
            "today's task list",
            "today task list",
        }
        is_today_tasks = (
            clean_msg in today_tasks_triggers
            or norm_msg in today_tasks_triggers
            or (("today" in norm_msg or "today's" in norm_msg) and any(w in norm_msg for w in ["tasks", "task list", "my tasks"]))
        )
        if is_today_tasks:
            tz_str = user.timezone or "UTC"
            now_local = to_local(utcnow(), tz_str)
            from app.utils.datetime import localize_date_boundaries
            today_start_utc, today_end_utc = localize_date_boundaries(now_local.date(), tz_str)

            open_tasks = (
                db.query(Task)
                .filter(Task.user_id == user.id, Task.status.in_([TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]))
                .order_by(Task.deadline.asc().nullslast(), Task.priority.desc())
                .all()
            )

            completed_today = (
                db.query(Task)
                .filter(
                    Task.user_id == user.id,
                    Task.status == TaskStatus.COMPLETED.value,
                    Task.completed_at >= today_start_utc,
                    Task.completed_at <= today_end_utc,
                )
                .order_by(Task.completed_at.desc())
                .all()
            )

            today_date_str = now_local.strftime("%A, %d %B")
            if not open_tasks and not completed_today:
                return (
                    AgentResponseSchema(
                        thought="Queried today's tasks: none found.",
                        actions=[],
                        message=f"📋 You have no open tasks scheduled or due for today ({today_date_str}). Would you like to create one?",
                        actions_summary=["Checked today's tasks"],
                        evidence=["0 open tasks in database"],
                    ),
                    [{"tool_name": "get_today_tasks", "success": True, "summary": "No tasks found for today"}],
                )

            lines = [f"📋 **Your Tasks for Today ({today_date_str}):**\n"]
            priority_emojis = {
                "CRITICAL": "🔴",
                "HIGH": "🟡",
                "MEDIUM": "⚪",
                "LOW": "🟢",
            }

            if open_tasks:
                for t in open_tasks:
                    emoji = priority_emojis.get(t.priority, "⚪")
                    dur = f" ({t.estimated_duration}m)" if t.estimated_duration else ""
                    due = ""
                    if t.deadline:
                        d_loc = to_local(t.deadline, tz_str)
                        if t.deadline < today_start_utc:
                            due = " — ⚠️ *Overdue*"
                        elif t.deadline <= today_end_utc:
                            due = f" — Due {d_loc.strftime('%H:%M')}"
                        else:
                            due = f" — Due {d_loc.strftime('%a %d %b')}"
                    status_badge = " *(In Progress)*" if t.status == TaskStatus.IN_PROGRESS.value else ""
                    lines.append(f"• {emoji} **[{t.priority}]** {t.title}{dur}{due}{status_badge}")
            else:
                lines.append("• *No pending open tasks remaining!*")

            if completed_today:
                lines.append(f"\n✅ **Completed Today ({len(completed_today)}):**")
                for c in completed_today:
                    c_time = to_local(c.completed_at, tz_str).strftime("%H:%M") if c.completed_at else ""
                    time_str = f" at {c_time}" if c_time else ""
                    lines.append(f"• ~~{c.title}~~{time_str}")

            rec = deterministic_decision(db, user)
            if rec and rec.task_id:
                lines.append(f"\n🎯 Recommended focus right now: **{rec.title}** ({rec.duration_minutes}m)")

            return (
                AgentResponseSchema(
                    thought="Instant deterministic today's tasks list.",
                    actions=[],
                    message="\n".join(lines),
                    actions_summary=[f"Found {len(open_tasks)} open tasks and {len(completed_today)} completed"],
                    evidence=[f"Active tasks: {len(open_tasks)}, Completed today: {len(completed_today)}"],
                ),
                [{
                    "tool_name": "get_today_tasks",
                    "success": True,
                    "summary": f"Found {len(open_tasks)} open tasks for today",
                    "data": {
                        "open_count": len(open_tasks),
                        "completed_today_count": len(completed_today),
                    },
                }],
            )

        # B0.1 Direct Task Creation: "create task ...", "add task ...", "create daily task ..."
        create_task_match = re.match(
            r"^(?:create|add|new)\s+(?:a\s+)?(?:daily\s+)?task(?:\s*[:\-])?\s+(?:to\s+)?(.+)$",
            norm_msg,
            re.IGNORECASE,
        )
        if create_task_match and not any(k in norm_msg for k in ["what", "show", "list", "view"]):
            cand_title = create_task_match.group(1).strip()
            # Avoid matching coding commands or long complex paragraphs
            if len(cand_title) < 200 and not any(cand_title.lower().startswith(p) for p in ["coding", "terminal", "branch", "pr "]):
                from app.schemas.task import TaskCreate
                from app.services import task_service
                from app.models.enums import LifeArea, TaskPriority

                # Detect priority if mentioned in title
                cand_priority = TaskPriority.MEDIUM
                for pri in [TaskPriority.CRITICAL, TaskPriority.HIGH, TaskPriority.LOW]:
                    if pri.value.lower() in cand_title.lower():
                        cand_priority = pri
                        cand_title = re.sub(rf"\b(?:priority\s+)?{pri.value}\b", "", cand_title, flags=re.IGNORECASE).strip()
                        break

                # Detect area if mentioned in title
                cand_area = LifeArea.PERSONAL
                for a in [LifeArea.COLLEGE, LifeArea.INTERNSHIP, LifeArea.STARTUP]:
                    if a.value.lower() in cand_title.lower():
                        cand_area = a
                        cand_title = re.sub(rf"\b(?:area\s+)?{a.value}\b", "", cand_title, flags=re.IGNORECASE).strip()
                        break

                # Clean punctuation
                clean_title = cand_title.strip(":- \t\r\n").capitalize()
                if clean_title:
                    task_in = TaskCreate(
                        title=clean_title,
                        area=cand_area,
                        priority=cand_priority,
                    )
                    created_task = task_service.create_task(db, user.id, task_in)
                    msg_reply = f"✅ Created task #{created_task.id}: **{created_task.title}** ({created_task.area.title()} · {created_task.priority.title()} priority)."
                    return (
                        AgentResponseSchema(
                            thought=f"Directly created task #{created_task.id}.",
                            actions=[],
                            message=msg_reply,
                            actions_summary=[f"Created task '{created_task.title}'"],
                            evidence=[f"Task #{created_task.id} created in database"],
                        ),
                        [{
                            "tool_name": "create_task",
                            "success": True,
                            "data": {"task_id": created_task.id, "title": created_task.title},
                            "summary": msg_reply,
                        }],
                    )

        # B. Direct "What's my task?" / "What should I do?" queries
        task_query_triggers = {
            "what's my task",
            "what is my task",
            "what is my next task",
            "what's my next task",
            "what should i do",
            "what should i do now",
            "what should i do right now",
            "what do i do now",
            "what to do",
            "what's next",
            "what is next",
            "what's on my plate",
            "what should i focus on",
            "next task",
            "current task",
        }
        if clean_msg in task_query_triggers or any(
            clean_msg.startswith(t) and len(clean_msg) < len(t) + 12 for t in ["what's my task", "what should i do", "what is my task"]
        ):
            rec = deterministic_decision(db, user)
            evidence = rec.evidence or []
            if rec.opportunity_cost:
                evidence.append(f"Trade-off: {rec.opportunity_cost}")

            # Check if there is an open task in DB
            open_task = (
                db.query(Task)
                .filter(Task.user_id == user.id, Task.status.in_([TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]))
                .order_by(Task.deadline.asc().nullslast(), Task.priority.desc())
                .first()
            )

            if rec.task_id:
                reply = (
                    f"🎯 Your top priority right now is: **{rec.title}** ({rec.duration_minutes}m).\n"
                    f"{rec.reason}"
                )
                task_title = rec.title
                task_id = rec.task_id
                duration = rec.duration_minutes
                dec_type = rec.decision_type
                reason = rec.reason
            elif open_task:
                task_title = open_task.title
                task_id = open_task.id
                duration = open_task.estimated_duration or 30
                dec_type = None
                reason = open_task.description or "Highest priority open task"
                reply = f"🎯 Your top priority pending task is: **{open_task.title}** ({duration}m)."
                if "sleep" in rec.title.lower() or "rest" in rec.title.lower():
                    reply += f"\nNote: You are currently within your scheduled {rec.title}. {rec.reason}"
            else:
                reply = f"🎉 {rec.title}. {rec.reason}"
                task_title = rec.title
                task_id = None
                duration = None
                dec_type = rec.decision_type
                reason = rec.reason

            return (
                AgentResponseSchema(
                    thought="Instant deterministic task recommendation.",
                    actions=[],
                    message=reply,
                    actions_summary=["Checked top priority task"],
                    evidence=evidence[:4],
                    recommended_action={
                        "task_id": task_id,
                        "title": task_title,
                        "duration_minutes": duration,
                        "decision_type": dec_type,
                        "reason": reason,
                    }
                    if task_id
                    else None,
                ),
                [],
            )

        # C. Direct "Task done" / "Completed task"
        is_task_done = (
            clean_msg in {"task done", "completed task", "finished task", "mark task done", "done with task", "finished my task", "task completed"}
            or clean_msg.startswith("mark done ")
            or clean_msg.startswith("completed ")
            or clean_msg.startswith("finished ")
        ) and not any(w in clean_msg for w in ["gym", "workout", "exercise", "routine"])

        if is_task_done:
            # Check if a specific task title or ID was provided
            target_task: Task | None = None
            # Check if task ID is in message
            id_match = re.search(r"#?(\d+)", user_message)
            if id_match:
                task_id = int(id_match.group(1))
                target_task = db.query(Task).filter(Task.id == task_id, Task.user_id == user.id).first()

            # Otherwise, find top active / in-progress task
            if not target_task:
                rec = deterministic_decision(db, user)
                if rec and rec.task_id:
                    target_task = db.query(Task).filter(Task.id == rec.task_id, Task.user_id == user.id).first()

            if not target_task:
                target_task = (
                    db.query(Task)
                    .filter(Task.user_id == user.id, Task.status != TaskStatus.COMPLETED.value)
                    .order_by(Task.deadline.asc().nullslast(), Task.priority.desc())
                    .first()
                )

            if target_task:
                target_task.status = TaskStatus.COMPLETED.value
                target_task.completed_at = utcnow()
                db.commit()
                db.refresh(target_task)

                action_record = {
                    "tool_name": "complete_task",
                    "success": True,
                    "summary": f"Completed task #{target_task.id}: {target_task.title}",
                    "data": {"task_id": target_task.id, "title": target_task.title},
                }

                # Get the next recommendation
                new_rec = deterministic_decision(db, user)
                next_part = ""
                if new_rec and new_rec.task_id:
                    next_part = f"\n\nNext up: **{new_rec.title}** ({new_rec.duration_minutes}m). {new_rec.reason}"
                else:
                    next_part = "\n\nAll current priority tasks are completed. Great work!"

                return (
                    AgentResponseSchema(
                        thought=f"Marked task #{target_task.id} '{target_task.title}' complete.",
                        actions=[],
                        message=f"✅ Marked **'{target_task.title}'** as complete!{next_part}",
                        actions_summary=[f"Completed '{target_task.title}'"],
                        evidence=[f"Task #{target_task.id} marked COMPLETED"],
                        recommended_action={
                            "task_id": new_rec.task_id,
                            "title": new_rec.title,
                            "duration_minutes": new_rec.duration_minutes,
                            "decision_type": new_rec.decision_type,
                        }
                        if new_rec and new_rec.task_id
                        else None,
                    ),
                    [action_record],
                )
            else:
                return (
                    AgentResponseSchema(
                        thought="No open tasks found to complete.",
                        actions=[],
                        message="You don't have any pending tasks right now. Would you like to create one or plan your schedule?",
                        actions_summary=[],
                        evidence=["No open tasks found in database"],
                    ),
                    [],
                )

        # D. Direct "Gym done" / "Workout completed" / "Yoga done"
        fitness_triggers = {
            "gym done", "finished gym", "workout done", "completed workout", "done with gym",
            "chest day done", "leg day done",
            "yoga done", "finished yoga", "completed yoga", "yoga completed", "done with yoga", "asana done",
        }
        is_fitness_completion = clean_msg in fitness_triggers or (
            any(w in clean_msg for w in ["gym", "workout", "yoga"]) and any(w in clean_msg for w in ["done", "finished", "completed"])
        )
        if is_fitness_completion:
            is_yoga = "yoga" in clean_msg or "asana" in clean_msg
            routine = None
            if is_yoga:
                routine = habit_service.find(db, user, "yoga") or habit_service.find(db, user, "asana")
            if not routine:
                routine = habit_service.find(db, user, "gym") or habit_service.find(db, user, "workout") or habit_service.find(db, user, "yoga")

            actions_executed: list[dict[str, Any]] = []
            streak_info = ""
            if routine:
                try:
                    checked = habit_service.check(db, user, routine.id, done=True)
                    streak_info = f" ({checked.streak}-day streak! 🔥)" if checked.streak > 1 else ""
                    actions_executed.append({
                        "tool_name": "check_routine",
                        "success": True,
                        "summary": f"Marked {routine.name} done{streak_info}",
                    })
                except Exception:
                    pass

            item_label = "yoga session" if is_yoga else "gym/workout session"
            reply_icon = "🧘 Namaste!" if is_yoga else "💪 Awesome work!"
            reply = f"{reply_icon} Logged your {item_label} as completed for today{streak_info}."
            return (
                AgentResponseSchema(
                    thought=f"Instant {item_label} completion handler.",
                    actions=[],
                    message=reply,
                    actions_summary=[f"Logged {item_label} completion"],
                    evidence=[f"Routine: {item_label} marked done"],
                ),
                actions_executed,
            )

        # E. Fast Workstation Commands: Lock Workstation & Ring Phone
        lock_triggers = {"lock workstation", "lock pc", "lock laptop", "lock my workstation", "lock my laptop", "lock my pc"}
        if clean_msg in lock_triggers or norm_msg in lock_triggers:
            from app.services import mesh_service as ms
            from app.services import mesh_relay_service as mrs

            if mrs.is_local_windows_host():
                success = ms.lock_windows_pc()
            else:
                if not mrs.is_host_laptop_online(db, user.id, threshold_seconds=300.0):
                    return (
                        AgentResponseSchema(
                            thought="Laptop offline for lock command.",
                            actions=[],
                            message="⚠️ Your Windows laptop is currently offline or unreachable on the IRIS mesh. Please ensure your laptop is powered on with the IRIS daemon running.",
                            actions_summary=["Laptop offline"],
                        ),
                        [{"tool_name": "lock_workstation", "success": False, "summary": "Laptop offline"}],
                    )
                mrs.push_relay_message(
                    db=db,
                    user_id=user.id,
                    sender_device_id="mobile_assistant",
                    target_device_id=mrs.LAPTOP_HOST_DEVICE_ID,
                    msg_type="REMOTE_COMMAND",
                    payload={"command": "LOCK_PC"},
                )
                success = True

            action_rec = {
                "tool_name": "lock_workstation",
                "success": success,
                "summary": "Locked Windows workstation.",
            }
            msg_reply = "🔒 Workstation locked successfully." if success else "Failed to lock workstation."
            return (
                AgentResponseSchema(
                    thought="Executed workstation lock.",
                    actions=[],
                    message=msg_reply,
                    actions_summary=["Locked Windows workstation"],
                    evidence=["LockWorkstation: Executed on host"],
                ),
                [action_rec],
            )

        ring_triggers = {"ring my phone", "find my phone", "ring phone"}
        if clean_msg in ring_triggers or norm_msg in ring_triggers:
            # Trigger ring alert
            import asyncio
            from app.services import mesh_service as ms
            from app.services import mesh_relay_service as mrs

            msg_obj = ms.MeshMessage(
                type="REMOTE_COMMAND",
                sender_device="iris_agent",
                payload={"command": "RING_PHONE"},
            )
            # Create task to broadcast in background
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(ms.hub.broadcast(msg_obj, exclude_sender=False))
            except RuntimeError:
                pass

            mrs.push_relay_message(
                db=db,
                user_id=user.id,
                sender_device_id="iris_agent",
                target_device_id=None,
                msg_type="REMOTE_COMMAND",
                payload={"command": "RING_PHONE"},
            )

            action_rec = {
                "tool_name": "ring_my_phone",
                "success": True,
                "summary": "Triggered Find My Phone alert across IRIS mesh.",
            }
            return (
                AgentResponseSchema(
                    thought="Triggered ring alert on connected phone.",
                    actions=[],
                    message="🔔 Ringing your phone now across the IRIS mesh at full volume!",
                    actions_summary=["Ringing phone"],
                    evidence=["Find My Phone: Sound alert broadcasted"],
                ),
                [action_rec],
            )

        # F. Universal Dynamic Peer Action Dispatcher (Zero Hardcoding, Millisecond Execution)
        req_clean = norm_msg
        is_multistep_desktop = bool(
            re.search(
                r"(?i)(,|;|\bthen\b|\band\s+(?:wait|inspect|type|click|save|close|read|verify|list|capture)\b|\bui\s+automation\b)",
                req_clean,
            )
        )
        app_launch_match = (
            None
            if is_multistep_desktop
            else re.match(
                r"^(?:open|launch|start|spawn|bring up)\s+(.+?)(?:\s+(?:on|in|at)\s+(?:my\s+)?(laptop|phone|pc|mobile|computer|workstation|desktop))?$",
                req_clean,
                re.IGNORECASE,
            )
        )
        if app_launch_match:
            raw_target_app = app_launch_match.group(1).strip()
            device_hint = (app_launch_match.group(2) or "").lower().strip()

            from app.services import mesh_service as ms
            from app.services import mesh_relay_service as mrs

            # Extract directory preserving original casing from user_message
            target_directory = None
            if re.search(r'\b(?:in|at|into)\s+(?:my\s+)?iris(?:\s+repo|\s+repository|\s+workspace)?\b', user_message, re.IGNORECASE):
                target_directory = r"C:\kirtan\IRIS"
                clean_app = re.sub(r'\b(?:in|at|into)\s+.*$', '', raw_target_app, flags=re.IGNORECASE).strip()
            elif re.search(r'\b(?:in|at|into)\s+(?:my\s+)?downloads(?:\s+folder)?\b', user_message, re.IGNORECASE):
                target_directory = "Downloads"
                clean_app = re.sub(r'\b(?:in|at|into)\s+.*$', '', raw_target_app, flags=re.IGNORECASE).strip()
            elif re.search(r'\b(?:in|at|into)\s+(?:my\s+)?desktop(?:\s+folder)?\b', user_message, re.IGNORECASE):
                target_directory = "Desktop"
                clean_app = re.sub(r'\b(?:in|at|into)\s+.*$', '', raw_target_app, flags=re.IGNORECASE).strip()
            elif re.search(r'\b(?:in|at|into)\s+(?:my\s+)?documents(?:\s+folder)?\b', user_message, re.IGNORECASE):
                target_directory = "Documents"
                clean_app = re.sub(r'\b(?:in|at|into)\s+.*$', '', raw_target_app, flags=re.IGNORECASE).strip()
            else:
                orig_dir_match = re.search(
                    r'\b(?:in|at|into)\s+(?:the\s+|my\s+)?([a-zA-Z]:\\[^\s"\'`]+|[a-zA-Z]:/[^\s"\'`]+|[a-zA-Z0-9_\-\\.]+)',
                    user_message,
                    re.IGNORECASE,
                )
                if orig_dir_match:
                    cand_dir = orig_dir_match.group(1).strip().strip("'\"`")
                    if cand_dir.lower() not in ["terminal", "cli", "powershell", "cmd", "console", "wt", "window", "tab", "laptop", "pc", "phone", "my", "the"]:
                        target_directory = cand_dir
                        clean_app = re.sub(r'\b(?:in|at|into)\s+.*$', '', raw_target_app, flags=re.IGNORECASE).strip()
                    else:
                        clean_app = raw_target_app
                else:
                    clean_app = raw_target_app

            clean_app = re.sub(r"\s+(?:for\s+me|please)$", "", clean_app, flags=re.IGNORECASE).strip()
            clean_app_low = clean_app.lower()

            # Dynamic Target Device Resolution: Phone vs Laptop via Capability Resolver
            from app.devices.contracts import DeviceType
            from app.devices.registry import default_registry
            from app.devices.target_resolver import default_target_resolver

            resolution = default_target_resolver.resolve(user_message, client_device=device_hint or None)
            is_phone_target = resolution.target_device == DeviceType.ANDROID_PHONE

            if is_phone_target:
                is_phone_online = default_registry.is_device_online(DeviceType.ANDROID_PHONE, db=db, user_id=str(user.id))
                if not is_phone_online:
                    msg_reply = "⚠️ Your Android phone (Realme GT 7T) is currently offline or unreachable on Sovereign Mesh."
                    return (
                        AgentResponseSchema(
                            thought=f"Android phone is offline for {clean_app}.",
                            actions=[],
                            message=msg_reply,
                            actions_summary=["Phone offline"],
                        ),
                        [{"tool_name": "launch_mobile_app", "success": False, "summary": msg_reply}],
                    )

                # Dispatch dynamically to Mobile Phone Companion
                msg_obj = ms.MeshMessage(
                    type="LAUNCH_APP",
                    sender_device="iris_agent",
                    payload={"app": clean_app, "target": "mobile"}
                )
                try:
                    import asyncio
                    loop = asyncio.get_running_loop()
                    loop.create_task(ms.hub.broadcast(msg_obj, exclude_sender=False))
                except RuntimeError:
                    pass

                mrs.push_relay_message(
                    db=db,
                    user_id=user.id,
                    sender_device_id="iris_agent",
                    target_device_id=None,
                    msg_type="LAUNCH_APP",
                    payload={"app": clean_app, "target": "mobile"},
                )
                msg_reply = f"📱 Opening **{clean_app.title()}** on your phone."
                return (
                    AgentResponseSchema(
                        thought=f"Dispatched dynamic launch for {clean_app} to mobile companion.",
                        actions=[],
                        message=msg_reply,
                        actions_summary=[f"Opened {clean_app.title()} on phone"],
                        evidence=[f"Phone App: {clean_app.title()}"],
                    ),
                    [{"tool_name": "launch_mobile_app", "success": True, "app": clean_app, "summary": msg_reply}],
                )

            else:
                # Dispatch dynamically to Windows Laptop Workstation
                is_agy_cli = clean_app_low in ["agy", "antigravity", "antigravity cli", "agy cli"] or "cli" in clean_app_low
                is_terminal = clean_app_low in ["terminal", "powershell", "wt", "cmd", "windows terminal"]
                target_dir = target_directory
                prompt_text = None
                should_resume = False

                if clean_app_low in ["downloads", "downloads folder", "my downloads", "my downloads folder"]:
                    clean_app = "explorer"
                    target_dir = target_dir or "Downloads"
                elif clean_app_low in ["desktop", "desktop folder", "my desktop", "my desktop folder"]:
                    clean_app = "explorer"
                    target_dir = target_dir or "Desktop"
                elif clean_app_low in ["documents", "documents folder", "my documents", "my documents folder"]:
                    clean_app = "explorer"
                    target_dir = target_dir or "Documents"
                elif clean_app_low in ["vs code", "vscode", "code"]:
                    clean_app = "vscode"
                elif clean_app_low in ["chrome", "google chrome", "browser"]:
                    clean_app = "chrome"

                if is_agy_cli:
                    target_dir, prompt_text, should_resume = ms.parse_antigravity_cli_intent(user_message, default_dir=r"C:\kirtan\IRIS")
                    clean_app = "antigravity_cli"
                elif is_terminal:
                    clean_app = "terminal"

                if mrs.is_local_windows_host():
                    if is_agy_cli:
                        res = ms.launch_windows_app(
                            "antigravity_cli",
                            directory=target_dir,
                            prompt=prompt_text,
                            resume=should_resume,
                        )
                        app_title = res.get("app", "Antigravity CLI")
                    elif is_terminal:
                        res = ms.launch_windows_app("terminal", directory=target_dir)
                        app_title = res.get("app", "Terminal")
                    else:
                        res = ms.launch_windows_app(
                            clean_app,
                            directory=target_dir,
                            prompt=prompt_text,
                            resume=should_resume,
                        )
                        app_title = res.get("app", clean_app.title())

                    if is_terminal and res.get("success"):
                        if target_dir:
                            msg_reply = f"💻 Opened Terminal in `{target_dir}` (from home directory) on your Windows laptop."
                        else:
                            msg_reply = "💻 Opened Terminal in your home directory on your Windows laptop."
                    elif res.get("success"):
                        if "browser" in res:
                            msg_reply = f"🌐 Opened **{clean_app.title()}** in {res.get('browser')} at `{res.get('url')}` on your Windows laptop."
                        else:
                            folder_str = f" in `{target_dir}`" if target_dir else ""
                            msg_reply = f"💻 Opened **{app_title}**{folder_str} on your Windows laptop."
                    else:
                        msg_reply = f"⚠️ Could not launch {clean_app}: {res.get('error', 'Not installed')}"
                        return (
                            AgentResponseSchema(
                                thought=f"Failed to launch {clean_app}: {res.get('error')}",
                                actions=[],
                                message=msg_reply,
                                actions_summary=[f"Failed to open {clean_app}"],
                            ),
                            [{"tool_name": "launch_laptop_app", "success": False, "summary": msg_reply}],
                        )
                else:
                    if not mrs.is_host_laptop_online(db, user.id, threshold_seconds=300.0):
                        return (
                            AgentResponseSchema(
                                thought="Laptop offline for dynamic app launch.",
                                actions=[],
                                message="⚠️ Your Windows laptop is currently offline or unreachable on the IRIS mesh. Please ensure your laptop is powered on with the IRIS daemon running.",
                                actions_summary=["Laptop offline"],
                            ),
                            [{"tool_name": "launch_laptop_app", "success": False, "summary": "Laptop offline"}],
                        )
                    mrs.push_relay_message(
                        db=db,
                        user_id=user.id,
                        sender_device_id="mobile_assistant",
                        target_device_id=mrs.LAPTOP_HOST_DEVICE_ID,
                        msg_type="REMOTE_COMMAND",
                        payload={
                            "command": "LAUNCH_APP",
                            "app": clean_app,
                            "directory": target_dir,
                            "prompt": prompt_text,
                            "resume": should_resume,
                        },
                    )
                    app_title = clean_app.replace("_", " ").title()
                    folder_str = f" in `{target_dir}`" if target_dir else ""
                    msg_reply = f"💻 Opened **{app_title}**{folder_str} on your Windows laptop."

                return (
                    AgentResponseSchema(
                        thought=f"Dispatched dynamic launch for {clean_app} to laptop workstation.",
                        actions=[],
                        message=msg_reply,
                        actions_summary=[f"Opened {clean_app.title()} on laptop"],
                        evidence=[f"Laptop App: {clean_app.title()}"],
                    ),
                    [{"tool_name": "launch_laptop_app", "success": True, "summary": msg_reply}],
                )

        # G. Dynamic Command Execution on Laptop
        cmd_exec_match = re.match(
            r"^(?:run|exec|execute|powershell|cmd)\s+(?:command\s+)?[\"']?(.+?)[\"']?(?:\s+(?:on|in)\s+(?:my\s+)?(laptop|pc|computer))?$",
            req_clean,
            re.IGNORECASE,
        )
        if cmd_exec_match:
            candidate_cmd = cmd_exec_match.group(1).strip()
            from app.services import mesh_service as ms
            from app.services import mesh_relay_service as mrs

            if candidate_cmd.lower() in ["terminal", "powershell", "wt", "cmd", "windows terminal"]:
                if mrs.is_local_windows_host():
                    res = ms.launch_windows_app("terminal")
                    msg_reply = "💻 Opened **Terminal** on your Windows laptop." if res.get("success") else f"Could not launch Terminal: {res.get('error')}"
                else:
                    if not mrs.is_host_laptop_online(db, user.id, threshold_seconds=300.0):
                        return (
                            AgentResponseSchema(
                                thought="Laptop offline for terminal launch.",
                                actions=[],
                                message="⚠️ Your Windows laptop is currently offline or unreachable on the IRIS mesh. Please ensure your laptop is powered on with the IRIS daemon running.",
                                actions_summary=["Laptop offline"],
                            ),
                            [{"tool_name": "launch_laptop_app", "success": False, "summary": "Laptop offline"}],
                        )
                    mrs.push_relay_message(
                        db=db,
                        user_id=user.id,
                        sender_device_id="mobile_assistant",
                        target_device_id=mrs.LAPTOP_HOST_DEVICE_ID,
                        msg_type="REMOTE_COMMAND",
                        payload={"command": "LAUNCH_APP", "app": "terminal"},
                    )
                    msg_reply = "💻 Opened **Terminal** on your Windows laptop."
                return (
                    AgentResponseSchema(
                        thought="Dispatched terminal launch to laptop workstation.",
                        actions=[],
                        message=msg_reply,
                        actions_summary=["Opened Terminal on laptop"],
                        evidence=["Laptop App: Terminal"],
                    ),
                    [{"tool_name": "launch_laptop_app", "success": True, "summary": msg_reply}],
                )

            if candidate_cmd and not any(candidate_cmd.lower().startswith(w) for w in ["app", "today", "tasks"]):
                from app.computer.contracts import ActionRiskLevel, ComputerAction, ComputerActionType
                from app.computer.security import security_policy as comp_security

                comp_action = ComputerAction(
                    action_type=ComputerActionType.SHELL_EXECUTE,
                    params={"command": candidate_cmd},
                    description=f"Execute command: {candidate_cmd[:60]}",
                )
                risk, reason = comp_security.classify_action(comp_action)
                if risk == ActionRiskLevel.DESTRUCTIVE:
                    return (
                        AgentResponseSchema(
                            thought="Blocked destructive shell command under computer security policy.",
                            actions=[],
                            message=f"🛑 **Blocked Destructive Command**: {reason}",
                            actions_summary=["Blocked destructive command"],
                            evidence=[f"Policy blocked: {candidate_cmd}"],
                        ),
                        [{"tool_name": "run_laptop_terminal_command", "success": False, "summary": reason or "Blocked"}],
                    )
                if risk == ActionRiskLevel.SENSITIVE:
                    appr_token = comp_security.issue_approval_token(comp_action, reason or "Command requires HITL confirmation")
                    return (
                        AgentResponseSchema(
                            thought="Sensitive command requires explicit HITL approval before execution.",
                            actions=[],
                            message=(
                                f"⏸️ **Approval Required Before Continuing**\n\n{reason}\n\n"
                                f"Reply `approve {appr_token}` or confirm explicitly in the UI to proceed."
                            ),
                            actions_summary=["Paused for HITL approval"],
                            evidence=[f"Approval required token={appr_token}"],
                        ),
                        [{"tool_name": "run_laptop_terminal_command", "success": False, "approval_required": True, "approval_token": appr_token, "summary": reason}],
                    )

                if mrs.is_local_windows_host():
                    res = ms.execute_terminal_command(candidate_cmd)
                    output = (res.get("stdout") or res.get("stderr") or "Command executed.").strip()
                    msg_reply = f"💻 Executed `{candidate_cmd}` on your laptop:\n```\n{output[:1500]}\n```"
                else:
                    if not mrs.is_host_laptop_online(db, user.id, threshold_seconds=300.0):
                        return (
                            AgentResponseSchema(
                                thought="Laptop offline for command execution.",
                                actions=[],
                                message="⚠️ Your Windows laptop is currently offline or unreachable on the IRIS mesh.",
                                actions_summary=["Laptop offline"],
                            ),
                            [{"tool_name": "run_laptop_terminal_command", "success": False, "summary": "Laptop offline"}],
                        )
                    mrs.push_relay_message(
                        db=db,
                        user_id=user.id,
                        sender_device_id="mobile_assistant",
                        target_device_id=mrs.LAPTOP_HOST_DEVICE_ID,
                        msg_type="TERMINAL_EXEC",
                        payload={"command": candidate_cmd, "timeout": 20},
                    )
                    msg_reply = f"💻 Dispatched command `{candidate_cmd}` to execute on your Windows laptop."

                return (
                    AgentResponseSchema(
                        thought=f"Executed command {candidate_cmd} on laptop.",
                        actions=[],
                        message=msg_reply,
                        actions_summary=[f"Executed `{candidate_cmd}` on laptop"],
                        evidence=[f"Command: {candidate_cmd}"],
                    ),
                    [{"tool_name": "run_laptop_terminal_command", "success": True, "summary": msg_reply}],
                )

        # G. Memory search / recall quick queries
        mem_queries = [
            "what do you remember",
            "what do you know about me",
            "my preferences",
            "do you remember",
            "what did i say",
            "recall my",
            "stored memory",
            "my memories",
        ]
        if any(mq in msg_lower for mq in mem_queries):
            recalled = memory_service.search_relevant_memories(db, user.id, user_message, limit=6)
            k_claims: list[dict[str, Any]] = []
            try:
                from app.knowledge.retrieval import knowledge_retrieval

                k_res = knowledge_retrieval.search(
                    db,
                    user_id=user.id,
                    query=user_message,
                    principal="iris_core",
                    limit=6,
                )
                k_claims = k_res.get("results", [])
            except Exception:
                k_claims = []

            items: list[str] = []
            if recalled:
                items.extend([f"- [{m.category}] {m.content}" for m in recalled])
            if k_claims:
                items.extend(
                    [
                        f"- [{c['claim_type'].title()} · {c['verification_status']}] {c['claim_text']}"
                        for c in k_claims
                    ]
                )

            if items:
                bullets = "\n".join(items)
                return (
                    AgentResponseSchema(
                        thought="Returned stored memories and knowledge.",
                        actions=[],
                        message=f"Here is what I currently know and remember from our conversations:\n{bullets}",
                        actions_summary=["Recalled memories and knowledge"],
                        evidence=[f"Recalled {len(items)} items"],
                    ),
                    [],
                )
            else:
                return (
                    AgentResponseSchema(
                        thought="No stored memories found.",
                        actions=[],
                        message="I don't have any specific memories stored yet. Tell me about your preferences, routine, or projects and I will remember them across all our conversations.",
                        actions_summary=[],
                        evidence=["Memory store is currently empty"],
                    ),
                    [],
                )

        if msg_lower.startswith("remember that") or msg_lower.startswith("keep in mind that") or msg_lower.startswith("note that"):
            extracted = memory_service._heuristic_extract(user_message)
            if extracted:
                saved = [
                    memory_service.store_memory(
                        db,
                        user,
                        item["content"],
                        category=item["category"],
                        key=item.get("key"),
                        importance=item.get("importance", 0.8),
                        source="CONVERSATION_EXTRACTED",
                    )
                    for item in extracted
                ]
                try:
                    from app.knowledge.pipeline import capture_text

                    capture_text(
                        db,
                        user_id=user.id,
                        text=user_message,
                        source_type="user_explicit",
                        title=user_message[:60],
                        origin="user",
                    )
                except Exception:
                    pass
                content_preview = "; ".join(f"'{m.content}'" for m in saved)
                return (
                    AgentResponseSchema(
                        thought="Stored memory explicitly.",
                        actions=[],
                        message=f"Understood. I have committed this to memory: {content_preview}.",
                        actions_summary=["Saved context to memory"],
                        evidence=[f"Stored memory #{m.id}" for m in saved],
                    ),
                    [{"tool_name": "save_memory", "success": True, "summary": f"Stored {len(saved)} memory item(s)"}],
                )

        return (None, [])

    # --- 1b. Antigravity & deterministic action helpers ---------------------

    def _agy_response(
        self,
        message: str,
        summary: str,
        evidence: list[str] | None = None,
        actions: list[dict[str, Any]] | None = None,
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        return (
            AgentResponseSchema(
                thought=summary,
                actions=[],
                message=message,
                actions_summary=[summary],
                evidence=evidence or [summary],
                fast_path=True,
            ),
            actions or [],
        )

    def _coding_project(self, db: Session, user: User, target: str | None, *, write: bool = False):
        from pathlib import Path
        from app.models.coding_project import CodingProject

        projects = db.query(CodingProject).filter_by(user_id=user.id, active=True).all()
        needle = (target or "").strip().casefold()
        if needle:
            path_match = None
            try:
                candidate = Path(target).expanduser()
                if candidate.is_absolute():
                    resolved = str(candidate.resolve()).casefold()
                    path_match = [p for p in projects if str(Path(p.directory).resolve()).casefold() == resolved]
            except (OSError, RuntimeError):
                path_match = []
            matches = path_match or [p for p in projects if needle in [p.name.casefold(), *(a.casefold() for a in (p.aliases or []))]]
        else:
            matches = [p for p in projects if p.is_active]
        if len(matches) != 1:
            raise AgyError("Select one registered active coding project before using Antigravity")
        project = matches[0]
        if not project.read_access or (write and (not project.write_access or not project.command_access)):
            raise AgyError("The selected project does not grant the required Antigravity permissions")
        return project

    def _ensure_agy_session(self, db: Session, user: User):
        session = agy_manager.find_session(agy_manager.current_session_key)
        if session is not None and session.alive:
            self._coding_project(db, user, session.directory, write=True)
            return session
        project = self._coding_project(db, user, None, write=True)
        return agy_manager.spawn_or_attach(project.directory, project.name, governed=True)

    def _fast_agy_slash(
        self, db: Session, user: User, command: str
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        try:
            session = self._ensure_agy_session(db, user)
            agy_manager.send_raw_input(session.key, command)
        except AgyError as exc:
            return self._agy_response(
                f"⚠️ Antigravity is unavailable: {exc}",
                "Antigravity attach failed",
                [str(exc)],
            )
        if command == "/clear":
            session.buffer.clear()
        output = session.recent(24).strip()
        body = f"**Antigravity · {session.alias} · `{command}`**"
        if output:
            body += f"\n\n```text\n{output}\n```"
        return self._agy_response(
            body,
            f"Ran {command} in {session.alias}",
            [f"Session: {session.directory}", f"Command: {command}"],
            [
                {
                    "tool_name": "agy_run_slash_command",
                    "success": True,
                    "summary": f"Ran {command} in {session.alias}",
                }
            ],
        )

    def _fast_agy_command(
        self, db: Session, user: User, rest: str
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        try:
            target = re.match(
                r"^(?:attach(?:\s+to)?|switch(?:\s+to)?|cd(?:\s+into|\s+to)?|use)\s+(.+)$",
                rest,
                re.IGNORECASE | re.DOTALL,
            )
            if target:
                project = self._coding_project(db, user, target.group(1).strip(), write=True)
                session = agy_manager.spawn_or_attach(project.directory, project.name, governed=True)
                return self._agy_response(
                    f"🔗 Attached to Antigravity session **{session.alias}** in `{session.directory}`.",
                    f"Attached to {session.alias}",
                    [f"Directory: {session.directory}"],
                    [
                        {
                            "tool_name": "agy_attach_directory",
                            "success": True,
                            "summary": f"Attached to {session.alias}",
                            "data": {
                                "key": session.key,
                                "alias": session.alias,
                                "directory": session.directory,
                            },
                        }
                    ],
                )
            session = self._ensure_agy_session(db, user)
            if not rest:
                return self._agy_response(
                    f"🔗 Antigravity session **{session.alias}** is ready in `{session.directory}`. "
                    "Send a prompt or a native command such as `/models`.",
                    f"Attached to {session.alias}",
                    [f"Directory: {session.directory}"],
                    [
                        {
                            "tool_name": "agy_attach_directory",
                            "success": True,
                            "summary": f"Attached to {session.alias}",
                            "data": {
                                "key": session.key,
                                "alias": session.alias,
                                "directory": session.directory,
                            },
                        }
                    ],
                )
            if rest.startswith("/"):
                return self._fast_agy_slash(db, user, rest.split()[0].lower())
            return self._agy_response(
                "I did not send that coding instruction. IRIS requires a reviewed brief before starting coding work. Open Coding Projects, select the registered workspace, and review the brief there.",
                "Coding brief review required",
                [f"Selected workspace: {session.directory}"],
                [{"tool_name":"agy_execute_prompt","success":False,"summary":"Prompt not sent; reviewed coding brief required"}],
            )
            return self._agy_response(
                f"⚡ Sent to Antigravity in **{session.alias}**: `{rest[:240]}`\n"
                "It is working now; I will report the git summary when it settles.",
                f"Sent prompt to {session.alias}",
                [f"Session: {session.directory}"],
                [
                    {
                        "tool_name": "agy_execute_prompt",
                        "success": True,
                        "summary": f"Sent prompt to {session.alias}",
                    }
                ],
            )
        except AgyError as exc:
            target_err = re.match(
                r"^(?:attach(?:\s+to)?|switch(?:\s+to)?|cd(?:\s+into|\s+to)?|use)\s+(.+)$",
                rest,
                re.IGNORECASE | re.DOTALL,
            )
            action_list = []
            if target_err or not rest:
                action_list.append(
                    {
                        "tool_name": "agy_attach_directory",
                        "success": False,
                        "summary": f"Failed to attach: {exc}",
                        "error": str(exc),
                    }
                )
            return self._agy_response(
                f"⚠️ Antigravity is unavailable: {exc}",
                "Antigravity command failed",
                [str(exc)],
                action_list if action_list else None,
            )

    def _fast_agy_changes(
        self, db: Session, user: User, raw_project: str
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        project = re.sub(r"\b(project|repo|repository|code|workspace)\b", "", raw_project).strip()
        project = project or raw_project.strip()
        slug = re.sub(r"\s+", "_", project.lower())
        memory = (
            db.query(AIMemory)
            .filter(
                AIMemory.user_id == user.id,
                AIMemory.category.ilike("coding_session"),
                AIMemory.key.ilike(f"agy:{slug}:%"),
            )
            .order_by(AIMemory.updated_at.desc())
            .first()
        )
        if memory is None:
            memory = (
                db.query(AIMemory)
                .filter(
                    AIMemory.user_id == user.id,
                    AIMemory.category.ilike("coding_session"),
                    AIMemory.content.ilike(f"%{project}%"),
                )
                .order_by(AIMemory.updated_at.desc())
                .first()
            )
        if memory is None:
            session = agy_manager.find_session(slug) or agy_manager.find_session(project)
            if session and session.last_summary:
                return self._agy_response(
                    f"**{session.alias}** · {session.last_summary}\n\n```text\n{session.last_diff_stat or 'No diff stat'}\n```",
                    f"Read live diff for {session.alias}",
                    [f"Session: {session.directory}"],
                )
            return self._agy_response(
                f"I have no harvested coding changes for **{project}** yet. "
                f"Say `agy switch {project}` and give me a task.",
                f"No coding memory for {project}",
                [f"Project: {project}"],
            )
        try:
            payload = json.loads(memory.content)
        except (TypeError, ValueError):
            payload = {"summary": memory.content[:800]}
        summary = payload.get("summary") or "No summary stored."
        prompt = payload.get("prompt") or ""
        diff_stat = payload.get("diff_stat") or ""
        body = f"**{project} · last Antigravity task**\n{summary}"
        if prompt:
            body += f"\n\n> {prompt[:400]}"
        if diff_stat:
            body += f"\n\n```text\n{diff_stat[:2000]}\n```"
        return self._agy_response(
            body,
            f"Recalled changes for {project}",
            [f"Memory #{memory.id}", f"Project: {project}"],
        )

    def _fast_log_expense(
        self, db: Session, user: User, amount_raw: str, clue: str
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        amount = float(amount_raw)
        if amount <= 0:
            return self._agy_response(
                "Expense amount must be greater than zero.",
                "Rejected zero expense",
            )
        clue = " ".join(clue.split()).strip(" .")
        try:
            from app.schemas.finance import TransactionCreate
            from app.services import finance_service

            txn = finance_service.create_transaction(
                db,
                user,
                TransactionCreate(
                    kind="EXPENSE",
                    amount=amount,
                    category=clue[:60],
                    note=clue[:255],
                ),
            )
            today = finance_service.today_for(user)
            todays_total = sum(
                t.amount
                for t in finance_service.list_transactions(
                    db, user, kind="EXPENSE", limit=500
                )
                if t.occurred_on == today
            )
        except Exception as exc:
            logger.warning("Fast expense path failed: %s", exc)
            return self._agy_response(
                f"Could not log that expense: {exc}",
                "Expense logging failed",
                [str(exc)],
            )
        return self._agy_response(
            f"💸 Logged **₹{amount:,.2f}** for **{clue}**.\nToday's expenses: **₹{todays_total:,.2f}**.",
            f"Logged ₹{amount:,.2f} expense for {clue}",
            [f"Transaction #{txn.id}", f"Category: {txn.category}"],
            [
                {
                    "tool_name": "log_expense",
                    "success": True,
                    "summary": f"Logged ₹{amount:,.2f} for {clue}",
                    "data": {"transaction_id": txn.id, "amount": amount},
                }
            ],
        )

    def _fast_reflow_schedule(
        self, db: Session, user: User, clean_msg: str
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        match = re.search(
            r"(?:pushed back by|reflow schedule(?: by)?)\s*(\d+)\s*(?:m|min|mins|minutes)?",
            clean_msg,
        )
        minutes = int(match.group(1)) if match else 15
        minutes = max(5, min(minutes, 480))
        now = utcnow()
        try:
            from app.services import schedule_service

            blocks = schedule_service.list_time_blocks(db, user.id, start=now)
            movable = [
                block
                for block in blocks
                if block.status == TimeBlockStatus.SCHEDULED.value and block.start_time >= now
            ]
            delta = timedelta(minutes=minutes)
            for block in movable:
                block.start_time += delta
                block.end_time += delta
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("Fast schedule reflow failed: %s", exc)
            return self._agy_response(
                f"Could not reflow the schedule: {exc}",
                "Schedule reflow failed",
            )
        if not movable:
            return self._agy_response(
                f"No upcoming scheduled blocks to push back by {minutes}m.",
                "No movable schedule blocks",
            )
        nxt = min(movable, key=lambda block: block.start_time)
        local_start = to_local(nxt.start_time, user.timezone or "UTC").strftime("%a %I:%M %p")
        return self._agy_response(
            f"⏩ Pushed **{len(movable)}** upcoming block(s) back by **{minutes}m** "
            f"(movable only). Next up at **{local_start}**.",
            f"Reflowed {len(movable)} blocks by {minutes}m",
            [f"Moved {len(movable)} SCHEDULED blocks", f"Delta: {minutes}m"],
            [
                {
                    "tool_name": "reflow_schedule",
                    "success": True,
                    "summary": f"Pushed {len(movable)} blocks back by {minutes}m",
                    "data": {"blocks": len(movable), "minutes": minutes},
                }
            ],
        )

    def _fast_computer_task(
        self,
        instruction: str,
        mode: str = "interactive",
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        """Execute a desktop computer control task directly through the ComputerControlEngine."""
        from app.computer.contracts import ComputerTaskRequest
        from app.computer.engine import computer_engine

        req = ComputerTaskRequest(
            instruction=instruction,
            auto_activate=True,
            verify_result=True,
            mode=mode,
        )
        res = computer_engine.execute_task(req)
        if res.status == "approval_required":
            status_icon = "⏸️"
            msg = f"{status_icon} **Approval Required Before Continuing**\n\n{res.summary}"
        else:
            status_icon = "✅" if res.status == "success" else "❌"
            msg = f"{status_icon} **Desktop Operation Completed**\n\n{res.summary}"
            if res.verified and res.verification_summary:
                msg += f"\n\n🔍 **Verification**: {res.verification_summary}"

        # Include concise verified browser search / comparison summary when present
        artifacts = res.artifacts or {}
        compared = artifacts.get("compared_options") or []
        results = artifacts.get("results") or []
        if compared:
            lines = []
            scored: list[tuple[float, dict[str, Any]]] = []
            for idx, opt in enumerate(compared[:5], start=1):
                title = opt.get("title") or opt.get("url") or f"Option {idx}"
                url = opt.get("url") or ""
                raw_excerpt = (opt.get("page_excerpt") or opt.get("search_snippet") or "").strip()
                snippet = raw_excerpt[:220]
                lines.append(f"{idx}. **{title}** ({url})\n   {snippet}")
                rating_match = re.search(r"\b([34]\.\d|5\.0)\b", f"{title} {raw_excerpt}")
                score = float(rating_match.group(1)) if rating_match else 0.0
                score += min(1.0, len(raw_excerpt) / 500.0)
                scored.append((score, opt))
            msg += "\n\n**Compared Results:**\n" + "\n".join(lines)
            scored.sort(key=lambda item: item[0], reverse=True)
            best_opt = scored[0][1]
            best_title = best_opt.get("title") or best_opt.get("url") or "Option 1"
            best_reason = (best_opt.get("page_excerpt") or best_opt.get("search_snippet") or "").strip()[:180]
            msg += f"\n\n**Best Match from Extracted Pages:** **{best_title}** — {best_reason}"
        elif results:
            lines = []
            for idx, item in enumerate(results[:5], start=1):
                lines.append(f"{idx}. **{item.get('title', 'Result')}** — {item.get('url', '')}\n   {(item.get('snippet') or '')[:180]}")
            msg += "\n\n**Search Results:**\n" + "\n".join(lines)

        return (
            AgentResponseSchema(
                thought=f"Executed computer control task: {instruction}",
                actions=[],
                message=msg,
                actions_summary=[res.summary],
                evidence=[res.verification_summary or "Action executed"],
            ),
            [
                {
                    "tool_name": "computer_control",
                    "success": res.status == "success",
                    "summary": res.summary,
                    "data": res.to_dict(),
                }
            ],
        )

    # --- 2. Intent Routing ----------------------------------------------------

    def route_intent(self, user_message: str) -> list[str]:
        """Classify which specialized domain(s) should handle this request.

        Returns list containing one or more of: ['operator', 'planner', 'scribe', 'bubba'].
        Empty list means general turn handled directly by the Orchestrator.
        """
        msg = user_message.lower()

        # Computer control is strictly an IRIS Core capability; never delegate to subagents
        comp_phrases = {
            "notepad", "calculator", "calc", "chrome", "edge", "browser", "type ", "click ", "press key", "press enter", "hotkey",
            "computer control", "open application", "open app", "paste clipboard",
            "copy to clipboard", "switch window", "focus window", "switch between",
            "observe screen", "describe screen",
        }
        if any(p in msg for p in comp_phrases):
            return []

        matched: list[str] = []

        # Developer / Operator triggers: Terminal, PowerShell, OS files, App launchers, Coding, Git
        developer_keywords = [
            "run command", "terminal", "powershell", "execute command", "exec ",
            "surf file", "read file", "show file", "cat ", "view file",
            "surf files", "list files", "show files", "what files", "browse files",
            "write file", "save file", "create file", "search files", "open file",
            "vscode", "vs code", "explorer", "antigravity", "agy",
            "start autonomous coding", "coding task", "run tests", "pytest", "npm run",
            "lock workstation", "lock laptop", "lock pc", "ring phone", "sync clipboard",
            "laptop screen", "computer screen", "screen capture", "screenshot of laptop",
            "see my screen", "look at my laptop", "check my laptop", "what's on my laptop",
            "what is on my laptop", "capture laptop screen",
            "git ", "git commit", "git push", "git branch", "worktree", "pull request", "pr ",
            "fix bug", "debug", "refactor", "software", "repository", "repo", "implement feature",
        ]
        if any(k in msg for k in developer_keywords):
            matched.append("developer")

        # Planner triggers: Chronos, Schedule time blocks, Calendar, Task planning, Goals
        planner_keywords = [
            "plan my day", "plan today", "plan tomorrow", "plan schedule", "plan the day",
            "time block", "timeblock", "create schedule", "reschedule", "chronos",
            "organize my day", "schedule block", "calendar", "free time", "available time",
            "recurring schedule", "my goals", "create goal", "update goal",
            "create task", "delete task", "update task", "reorder tasks",
        ]
        if any(k in msg for k in planner_keywords):
            matched.append("planner")

        # Scribe triggers: Technical Documentation, ADRs, Reports, Notes Notebook
        scribe_keywords = [
            "diary", "my notes", "take a note", "save note", "write note", "note in diary",
            "journal", "reflection", "write in diary", "read diary",
            "technical report", "prepare report", "write report", "adr", "architecture decision",
            "draft document", "write documentation", "polish writing", "edit text", "scribe",
            "documentation", "readme", "write deliverable",
        ]
        if any(k in msg for k in scribe_keywords):
            matched.append("scribe")

        # Workspace triggers: Gmail, Inbox, Emails, Google Drive, Slack
        workspace_keywords = [
            "email", "emails", "gmail", "inbox", "unread email", "unread emails",
            "draft email", "send email", "check email", "search emails",
            "google drive", "gdrive", "drive files", "drive document", "upload to drive",
            "search drive", "read drive",
            "slack", "slack channel", "slack message", "slack messages", "slack discussion",
            "summarise slack", "summarize slack", "search slack",
        ]
        if any(k in msg for k in workspace_keywords):
            matched.append("workspace")

        # Notification triggers: GPay transaction events, Android notification listener
        notification_keywords = [
            "gpay notification", "google pay notification", "payment notification",
            "notification listener", "notification events", "ingest notification",
            "gpay event", "upi notification", "android notification",
        ]
        if any(k in msg for k in notification_keywords):
            matched.append("notification")

        return matched

    async def route_intent_async(self, user_message: str) -> list[str]:
        """Classify which specialized domain(s) should handle this request.

        Two-tier routing architecture (Jev alternative):
        1. Instant deterministic keyword check (0ms, 0 API calls).
        2. Fast Groq LPU System 1 Decision Classifier (~400ms, calibrated JSON output).
        """
        # Tier 1: Deterministic fast check (0ms)
        deterministic_matches = self.route_intent(user_message)
        if deterministic_matches:
            return deterministic_matches

        # If user message is too short or simple chitchat, avoid unnecessary API calls
        msg_clean = user_message.strip().lower()
        if len(msg_clean) < 6 or msg_clean in {
            "hi", "hello", "hey", "yo", "sup", "thanks", "thank you", "bye", "good morning", "good evening"
        }:
            return []

        # Tier 2: System 1 Decision Engine (Jev Principle: single forward pass, 0 tool schemas)
        router_spec = (settings.ai_router_model or "").strip()
        if not router_spec and settings.groq_api_key:
            router_spec = f"groq:{settings.groq_model or 'qwen/qwen3.8-27b'}"

        if router_spec.startswith("nvidia:"):
            router_base_url = settings.nvidia_base_url
            router_api_key = settings.nvidia_api_key or os.environ.get("NVIDIA_API_KEY")
            router_model = router_spec.replace("nvidia:", "").strip()
        elif router_spec.startswith("groq:"):
            router_base_url = settings.groq_base_url or "https://api.groq.com/openai/v1"
            router_api_key = settings.groq_api_key or os.environ.get("GROQ_API_KEY")
            router_model = router_spec.replace("groq:", "").strip()
        elif router_spec.startswith("gemini:") or not router_spec or router_spec.startswith("google/"):
            router_base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
            router_api_key = (
                settings.gemini_api_key
                or settings.ai_api_key
                or os.environ.get("GEMINI_API_KEY")
            )
            raw_m = router_spec.replace("gemini:", "").strip()
            # If default gemma-4-31b-it on Google Developer endpoint, use gemini-3.1-flash-lite to avoid 47s thinking latency
            if not raw_m or "gemma-4-31b" in raw_m.lower():
                router_model = "gemini-3.1-flash-lite"
            else:
                router_model = f"models/{raw_m}" if raw_m.startswith("gemma-") and not raw_m.startswith("models/") else raw_m
        else:
            router_base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
            router_api_key = (
                settings.gemini_api_key
                or settings.ai_api_key
                or os.environ.get("GEMINI_API_KEY")
            )
            raw_m = router_spec.replace("gemini:", "").strip()
            router_model = raw_m or "gemini-3.1-flash-lite"

        if not router_api_key:
            return []

        system_prompt = (
            "Classify user intent into exactly one category:\n"
            "[A] Operator (terminal/shell commands, file operations, desktop apps, autonomous coding)\n"
            "[B] Planner (calendar, schedule timeblocks, task management, goals)\n"
            "[C] Scribe (notes, diary, daily tasks, action items, workout/gym log, habits, finance/expenses)\n"
            "[D] BUBBA (emails, Gmail triage, Google Drive docs)\n"
            "[E] Chat (general chitchat, greetings, questions directly to IRIS)\n\n"
            "Reply with ONLY the single uppercase letter [A/B/C/D/E]."
        )

        payload: dict[str, Any] = {
            "model": router_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "temperature": 0.0,
            "max_tokens": 10,
        }
        # chat_template_kwargs is supported by vLLM/NVIDIA NIM endpoints to disable thinking,
        # but Google Gemini (googleapis.com) strictly rejects unknown fields with HTTP 400.
        if "googleapis.com" not in router_base_url.lower():
            if any(k in router_model.lower() for k in ("nemotron", "gemma", "qwen")) or "nvidia" in router_base_url.lower():
                payload["chat_template_kwargs"] = {"enable_thinking": False}

        dl = get_current_deadline()
        router_timeout = min(dl.per_attempt_timeout(4.0), 4.0) if dl is not None else 4.0

        try:
            async with httpx.AsyncClient(timeout=router_timeout) as client:
                resp = await client.post(
                    f"{router_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {router_api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    raw_text = data["choices"][0]["message"]["content"].strip()
                    cleaned = raw_text.strip("[]() :.\"'").upper()
                    mapping = {
                        "A": ["developer"],
                        "B": ["planner"],
                        "C": ["scribe"],
                        "D": ["workspace"],
                        "E": [],
                    }
                    if cleaned and cleaned[0] in mapping:
                        return mapping[cleaned[0]]
        except Exception as exc:
            logger.debug("System 1 Decision Router skipped/timed out: %s", exc)

        return []

    # --- 3. Sub-Agent Dispatch -----------------------------------------------

    def slice_context_for_domain(
        self,
        db: Session,
        user: User,
        domain: str,
        context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Give each sub-agent only the state slice it needs.

        Keeps routing latency and prompt tokens bounded by the agent's domain
        instead of serializing the entire life OS on every delegation.
        """
        tz = user.timezone or "UTC"
        now = utcnow()
        shared: dict[str, Any] = {
            "user_name": user.name,
            "timezone": tz,
            "now_local": to_local(now, tz).isoformat(),
        }

        if domain in {"operator", "developer"}:
            session = agy_manager.find_session(agy_manager.current_session_key)
            coding_memories = (
                db.query(AIMemory)
                .filter(AIMemory.user_id == user.id, AIMemory.category.ilike("coding_session"))
                .order_by(AIMemory.updated_at.desc())
                .limit(5)
                .all()
            )
            shared.update(
                {
                    "platform": os.name,
                    "working_directory": session.directory
                    if session
                    else settings.agy_default_directory,
                    "agy_sessions": [
                        {
                            "alias": item.alias,
                            "directory": item.directory,
                            "state": item.state,
                            "last_summary": item.last_summary,
                        }
                        for item in agy_manager.active_sessions.values()
                    ],
                    "recent_coding_sessions": [
                        {
                            "key": item.key,
                            "content": item.content[:1200],
                            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
                        }
                        for item in coding_memories
                    ],
                }
            )
            try:
                from app.knowledge.retrieval import knowledge_retrieval
                inst = (context.get("instruction") if context else "") or "software architecture and technical decisions"
                tech_ctx = knowledge_retrieval.build_context(
                    db,
                    user_id=user.id,
                    query=inst,
                    principal="coworker:developer",
                    limit=5,
                )
                if tech_ctx:
                    shared["knowledge_context"] = tech_ctx
            except Exception:
                pass
        elif domain == "planner":
            from app.services import schedule_service

            blocks = schedule_service.list_time_blocks(
                db, user.id, start=now, end=now + timedelta(days=2)
            )
            tasks = (
                db.query(Task)
                .filter(
                    Task.user_id == user.id,
                    Task.status.in_([TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]),
                )
                .order_by(Task.deadline.asc().nullslast(), Task.priority.desc())
                .limit(20)
                .all()
            )
            shared.update(
                {
                    "upcoming_blocks": [
                        {
                            "id": block.id,
                            "title": block.task.title if block.task else block.type,
                            "start": block.start_time.isoformat(),
                            "end": block.end_time.isoformat(),
                            "status": block.status,
                        }
                        for block in blocks
                    ],
                    "open_tasks": [
                        {
                            "id": task.id,
                            "title": task.title,
                            "status": task.status,
                            "priority": task.priority,
                            "deadline": task.deadline.isoformat() if task.deadline else None,
                            "estimated_duration": task.estimated_duration,
                        }
                        for task in tasks
                    ],
                }
            )
        elif domain == "scribe":
            from app.models.lead import Lead
            from app.models.startup import Startup
            from app.services import diary_service, finance_service

            brief = habit_service.situation_brief(db, user) or []
            transactions = finance_service.list_transactions(db, user, limit=10)
            lead_counts: dict[str, int] = {}
            rows = (
                db.query(Lead.status)
                .join(Startup, Lead.startup_id == Startup.id)
                .filter(Startup.user_id == user.id)
                .all()
            )
            for (status_value,) in rows:
                lead_counts[status_value] = lead_counts.get(status_value, 0) + 1
            shared.update(
                {
                    "habits": brief[:10],
                    "recent_expenses": [
                        {
                            "amount": txn.amount,
                            "category": txn.category,
                            "kind": txn.kind,
                            "occurred_on": txn.occurred_on.isoformat() if txn.occurred_on else None,
                        }
                        for txn in transactions
                    ],
                    "diary": diary_service.get_diary_summary(db, user.id),
                    "crm_pipeline": lead_counts,
                }
            )
            try:
                from app.knowledge.retrieval import knowledge_retrieval
                inst = (context.get("instruction") if context else "") or "project documentation notes"
                scribe_ctx = knowledge_retrieval.build_context(
                    db,
                    user_id=user.id,
                    query=inst,
                    principal="coworker:scribe",
                    limit=5,
                )
                if scribe_ctx:
                    shared["knowledge_context"] = scribe_ctx
            except Exception:
                pass
        elif domain in {"bubba", "workspace"}:
            from app.models.email_account import EmailAccount
            from app.models.lead import Lead
            from app.models.startup import Startup

            accounts = (
                db.query(EmailAccount)
                .filter(EmailAccount.user_id == user.id, EmailAccount.is_active.is_(True))
                .all()
            )
            followups = (
                db.query(Lead)
                .join(Startup, Lead.startup_id == Startup.id)
                .filter(
                    Startup.user_id == user.id,
                    Lead.next_follow_up.isnot(None),
                    Lead.next_follow_up <= now,
                )
                .order_by(Lead.next_follow_up.asc())
                .limit(10)
                .all()
            )
            shared.update(
                {
                    "email_accounts": [
                        {
                            "alias": account.alias,
                            "email_address": account.email_address,
                            "provider": account.provider,
                        }
                        for account in accounts
                    ],
                    "leads_needing_follow_up": [
                        {
                            "id": lead.id,
                            "name": lead.name,
                            "company": lead.company,
                            "status": lead.status,
                            "next_follow_up": lead.next_follow_up.isoformat()
                            if lead.next_follow_up
                            else None,
                        }
                        for lead in followups
                    ],
                }
            )
            try:
                from app.knowledge.retrieval import knowledge_retrieval
                inst = (context.get("instruction") if context else "") or "workspace documents and projects"
                bubba_ctx = knowledge_retrieval.build_context(
                    db,
                    user_id=user.id,
                    query=inst,
                    principal="coworker:workspace",
                    limit=5,
                )
                if bubba_ctx:
                    shared["knowledge_context"] = bubba_ctx
            except Exception:
                pass
        elif domain == "notification":
            from app.services.notification_coworker_service import notification_coworker_service

            shared.update(
                {
                    "listener_status": notification_coworker_service.get_status(db, user.id),
                    "recent_events": notification_coworker_service.get_recent_events(limit=5),
                }
            )

        if context:
            for key in ("force_agent", "conversation_id"):
                if key in context:
                    shared[key] = context[key]
        return shared

    async def dispatch_to_subagent(
        self,
        domain: str,
        db: Session,
        user: User,
        instruction: str,
        context: dict[str, Any],
        history: list[Any] | None = None,
    ) -> SubAgentReport:
        """Execute the sub-agent corresponding to the given domain."""
        if domain in {"developer", "operator"}:
            agent = get_developer_agent()
        elif domain == "planner":
            agent = get_planner_agent()
        elif domain == "scribe":
            agent = get_scribe_agent()
        elif domain in {"workspace", "bubba"}:
            agent = get_workspace_agent()
        elif domain == "notification":
            agent = get_notification_agent()
        else:
            return SubAgentReport(
                agent_name="Supervisor",
                success=False,
                summary=f"Unknown sub-agent domain: '{domain}'",
                error="Invalid domain",
            )

        sliced_context = self.slice_context_for_domain(db, user, domain, context)
        return await agent.execute(
            db=db, user=user, instruction=instruction, context=sliced_context, history=history
        )

    # --- 4. Synthesis & Response Formatting ----------------------------------

    def synthesize_reports(
        self,
        reports: list[SubAgentReport],
        user_message: str,
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        """Synthesize sub-agent report(s) into a unified AgentResponseSchema."""
        all_actions: list[dict[str, Any]] = []
        messages: list[str] = []
        evidence: list[str] = []
        actions_summary: list[str] = []

        for r in reports:
            all_actions.extend(r.actions_executed)
            if r.success:
                prefix = f"[{r.agent_name}]" if len(reports) > 1 else ""
                content = f"{prefix} {r.summary}".strip()
                messages.append(content)
                evidence.append(f"{r.agent_name}: Completed successfully ({len(r.actions_executed)} actions)")
            else:
                messages.append(f"[{r.agent_name}] Encountered an error: {r.error or r.summary}")
                evidence.append(f"{r.agent_name}: Error occurred")

            for a in r.actions_executed:
                if a.get("summary"):
                    actions_summary.append(a["summary"])

        unified_message = "\n\n".join(messages) if messages else "Execution completed."
        return (
            AgentResponseSchema(
                thought=f"Delegated to {', '.join(r.agent_name for r in reports)} sub-agent(s).",
                actions=[],
                message=unified_message,
                actions_summary=actions_summary,
                evidence=evidence,
            ),
            all_actions,
        )

    @classmethod
    async def process(
        cls,
        db: Session,
        user: User,
        user_message: str,
        conversation_id: int | None = None,
        voice: bool = False,
        skip_fast_path: bool = False,
        extra_metadata: dict[str, Any] | None = None,
    ) -> tuple[AgentResponseSchema, list[dict[str, Any]]]:
        """Unified entry point for reasoning & executing user requests across all channels.

        Guarantees that voice, visual perception, and text chat share the exact same
        intelligence, capability registry, memory, and execution infrastructure.
        """
        from app.agent.agent import default_agent
        from app.services.screen_perception_service import screen_perception_service

        # 1. Check for screen perception intent if explicitly requested
        clean_msg = user_message.lower().strip()
        screen_patterns = [
            "what is on my screen",
            "what's on my screen",
            "look at my screen",
            "inspect my screen",
            "examine my screen",
            "describe my screen",
            "describe the screen",
            "describe current screen",
            "read my screen",
            "see my screen",
            "observe the current screen",
            "observe my screen",
            "observe the screen",
            "observe screen",
        ]
        if any(p in clean_msg for p in screen_patterns):
            success, msg, vision_res = await screen_perception_service.capture_and_analyze(
                db=db,
                user=user,
                question=user_message,
            )
            raw_text = getattr(vision_res, "extracted_text_or_code", None) or getattr(vision_res, "ocr_text", "")
            resp = AgentResponseSchema(
                thought="Captured and analyzed current screen display.",
                actions=[],
                message=vision_res.summary if (success and vision_res) else msg,
                evidence=[raw_text[:200]] if raw_text else [],
            )
            return resp, []

        # 2. Check for active visual context to ground follow-up questions
        visual_ctx = screen_perception_service.format_perception_context_for_prompt(user.id)
        effective_message = user_message
        if visual_ctx and "[📷 ACTIVE VISUAL CONTEXT]" not in user_message:
            followup_indicators = [
                "button", "click", "tap", "screen", "error", "select", "this", "that", "where", "icon", "press",
            ]
            if any(ind in clean_msg for ind in followup_indicators):
                effective_message = f"{visual_ctx}\n\nUser request regarding visible screen:\n{user_message}"

        # 3. Route through default_agent for unified reasoning, tools, and execution
        msg_out, _ = await default_agent.run_turn(
            db=db,
            user=user,
            user_message=effective_message,
            conversation_id=conversation_id,
            voice=voice,
            skip_fast_path=skip_fast_path,
            persisted_user_message=user_message,
            extra_metadata=extra_metadata,
        )

        resp = AgentResponseSchema(
            thought="",
            actions=[],
            message=msg_out.content,
            actions_summary=[a.get("summary", "") for a in msg_out.actions_taken if a.get("summary")],
            evidence=msg_out.evidence,
            recommended_action=msg_out.recommended_action,
            fast_path=msg_out.fast_path,
        )
        return resp, msg_out.actions_taken


_supervisor_instance: IrisSupervisor | None = None


def get_iris_supervisor() -> IrisSupervisor:
    """Return singleton IrisSupervisor."""
    global _supervisor_instance
    if _supervisor_instance is None:
        _supervisor_instance = IrisSupervisor()
    return _supervisor_instance
