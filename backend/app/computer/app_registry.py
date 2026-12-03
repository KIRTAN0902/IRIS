"""Dynamic Native Windows App Registry, SQLite Cache, Usage Awareness & Fast-Path Launcher.

Discovers installed Windows apps dynamically with zero hardcoding:
1. Store / UWP / Edge & Chrome PWAs via `Get-StartApps` (exact AppID / AUMID)
2. Start Menu `.lnk` shortcuts (User AppData + ProgramData)
3. Taskbar pinned `.lnk` apps (marked `is_pinned=True`)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any

from app.computer.session import session_manager
from app.core.logging import get_logger

logger = get_logger("iris.computer.app_registry")

_LAUNCH_TYPE_PRIORITY = {
    "aumid": 3,
    "shortcut": 2,
    "exe": 1,
}

_SKIP_SHORTCUT_TOKENS = (
    "uninstall",
    "unins000",
    "remove",
    "readme",
    "license",
    "help",
    "manual",
    "documentation",
    "release notes",
    "website",
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SHORTCUT_SUFFIX_RE = re.compile(r"\s*(?:-\s*shortcut|\(\d+\))\s*$", re.IGNORECASE)


def _default_registry_db_path() -> Path:
    """Return local per-machine SQLite path for the Windows system_apps cache."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "IRIS"
    else:
        base = Path.home() / ".iris"
    base.mkdir(parents=True, exist_ok=True)
    return base / "system_apps.db"


def normalize_app_name(name: str) -> str:
    """Normalize an app display name into a compact alphanumeric lookup key."""
    cleaned = _SHORTCUT_SUFFIX_RE.sub("", (name or "").strip())
    cleaned = re.sub(r"\.(?:exe|lnk|appref-ms)$", "", cleaned, flags=re.IGNORECASE)
    return _NON_ALNUM_RE.sub("", cleaned.lower())


def build_app_aliases(name: str, extra: list[str] | None = None) -> list[str]:
    """Generate clean search aliases from an application display name without hardcoding apps."""
    aliases: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = (val or "").strip()
        if not v:
            return
        low = v.lower()
        if low not in seen:
            seen.add(low)
            aliases.append(low)

    cleaned = _SHORTCUT_SUFFIX_RE.sub("", (name or "").strip())
    _add(cleaned)
    norm = normalize_app_name(cleaned)
    if norm:
        _add(norm)

    # Space-separated words (e.g., "Visual Studio Code" -> "visual studio code", "vsc")
    words = [w for w in _NON_ALNUM_RE.split(cleaned.lower()) if w]
    if len(words) > 1:
        _add(" ".join(words))
        acronym = "".join(w[0] for w in words if w)
        if len(acronym) >= 2:
            _add(acronym)

    for item in extra or []:
        _add(item)

    return aliases


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


@dataclass
class SystemAppRecord:
    """A dynamically discovered Windows application indexed in SQLite."""

    name: str
    normalized_name: str
    launch_type: str  # 'aumid' | 'shortcut' | 'exe'
    target: str
    aliases: list[str] = field(default_factory=list)
    is_pinned: bool = False
    launch_count: int = 0
    last_used_at: str | None = None
    updated_at: str = field(default_factory=_utc_now_iso)
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "normalized_name": self.normalized_name,
            "aliases": list(self.aliases),
            "launch_type": self.launch_type,
            "target": self.target,
            "is_pinned": self.is_pinned,
            "launch_count": self.launch_count,
            "last_used_at": self.last_used_at,
            "updated_at": self.updated_at,
        }


def parse_start_apps_json(raw_json: str) -> list[dict[str, str]]:
    """Parse JSON output from `Get-StartApps | ConvertTo-Json -Compress`."""
    text = (raw_json or "").strip()
    if not text:
        return []
    # Strip any UTF-8 BOM if present
    text = text.lstrip("\ufeff")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []

    if isinstance(parsed, dict):
        items = [parsed]
    elif isinstance(parsed, list):
        items = parsed
    else:
        return []

    results: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        app_id = str(item.get("AppID") or item.get("appId") or item.get("app_id") or "").strip()
        if not name or not app_id:
            continue
        if any(tok in name.lower() for tok in _SKIP_SHORTCUT_TOKENS):
            continue
        results.append({"name": name, "app_id": app_id})
    return results


def _run_get_start_apps() -> list[dict[str, str]]:
    """Run PowerShell Get-StartApps and return parsed Name + AppID entries."""
    if os.name != "nt":
        return []
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        "$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            logger.debug("Get-StartApps exited %s: %s", proc.returncode, (proc.stderr or "")[:300])
            return []
        return parse_start_apps_json(proc.stdout or "")
    except Exception as exc:
        logger.debug("Get-StartApps discovery failed: %s", exc)
        return []


def _scan_shortcut_dirs(dirs: list[Path], *, recursive: bool = True) -> list[dict[str, str]]:
    """Scan directories for `.lnk` application shortcuts."""
    found: list[dict[str, str]] = []
    for base_dir in dirs:
        if not base_dir.exists():
            continue
        try:
            iterator = base_dir.rglob("*.lnk") if recursive else base_dir.glob("*.lnk")
            for lnk in iterator:
                if not lnk.is_file():
                    continue
                stem = _SHORTCUT_SUFFIX_RE.sub("", lnk.stem.strip())
                if not stem:
                    continue
                low = stem.lower()
                if any(tok in low for tok in _SKIP_SHORTCUT_TOKENS):
                    continue
                found.append({"name": stem, "target": str(lnk)})
        except Exception as exc:
            logger.debug("Shortcut scan notice for %s: %s", base_dir, exc)
    return found


def default_start_menu_dirs() -> list[Path]:
    dirs: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        dirs.append(Path(appdata) / r"Microsoft\Windows\Start Menu\Programs")
    allusers = os.environ.get("ALLUSERSPROFILE") or os.environ.get("ProgramData")
    if allusers:
        dirs.append(Path(allusers) / r"Microsoft\Windows\Start Menu\Programs")
    return dirs


def default_taskbar_pin_dir() -> Path | None:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / r"Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar"


class SystemAppRegistry:
    """SQLite-backed native Windows application registry with sub-ms in-memory fuzzy lookup."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else _default_registry_db_path()
        self._lock = threading.RLock()
        self._cache: dict[str, SystemAppRecord] = {}
        self._loaded = False
        self._init_db()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS system_apps (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        normalized_name TEXT NOT NULL UNIQUE,
                        aliases_json TEXT NOT NULL DEFAULT '[]',
                        launch_type TEXT NOT NULL CHECK(launch_type IN ('aumid', 'shortcut', 'exe')),
                        target TEXT NOT NULL,
                        is_pinned INTEGER NOT NULL DEFAULT 0,
                        launch_count INTEGER NOT NULL DEFAULT 0,
                        last_used_at TEXT,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_system_apps_rank "
                    "ON system_apps (is_pinned DESC, launch_count DESC, last_used_at DESC)"
                )
                conn.commit()

    def load_cache(self) -> list[SystemAppRecord]:
        """Load all rows from SQLite into the in-memory lookup cache."""
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT * FROM system_apps").fetchall()
            cache: dict[str, SystemAppRecord] = {}
            for r in rows:
                try:
                    aliases = json.loads(r["aliases_json"] or "[]")
                    if not isinstance(aliases, list):
                        aliases = []
                except Exception:
                    aliases = []
                rec = SystemAppRecord(
                    id=int(r["id"]),
                    name=str(r["name"]),
                    normalized_name=str(r["normalized_name"]),
                    aliases=[str(a) for a in aliases],
                    launch_type=str(r["launch_type"]),
                    target=str(r["target"]),
                    is_pinned=bool(r["is_pinned"]),
                    launch_count=int(r["launch_count"] or 0),
                    last_used_at=r["last_used_at"],
                    updated_at=str(r["updated_at"]),
                )
                cache[rec.normalized_name] = rec
            self._cache = cache
            self._loaded = True
            return list(cache.values())

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load_cache()

    def is_stale(self, max_age_hours: float = 24.0) -> bool:
        """Return True when the table is empty or older than `max_age_hours`."""
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt, MAX(updated_at) AS latest FROM system_apps").fetchone()
            if not row or int(row["cnt"] or 0) == 0:
                return True
            latest = _parse_iso_dt(row["latest"])
            if latest is None:
                return True
            return (datetime.now(timezone.utc) - latest) > timedelta(hours=max_age_hours)

    def refresh_sync(
        self,
        *,
        start_apps: list[dict[str, str]] | None = None,
        start_menu_dirs: list[Path] | None = None,
        taskbar_pin_dir: Path | None = None,
    ) -> list[SystemAppRecord]:
        """Discover apps from Get-StartApps, Start Menu, and Taskbar pins and persist to SQLite."""
        discovered_start = start_apps if start_apps is not None else _run_get_start_apps()
        sm_dirs = start_menu_dirs if start_menu_dirs is not None else default_start_menu_dirs()
        discovered_shortcuts = _scan_shortcut_dirs(sm_dirs, recursive=True)
        pin_dir = taskbar_pin_dir if taskbar_pin_dir is not None else default_taskbar_pin_dir()
        discovered_pins = _scan_shortcut_dirs([pin_dir], recursive=False) if pin_dir is not None else []

        now_iso = _utc_now_iso()
        merged: dict[str, SystemAppRecord] = {}

        def _upsert_candidate(
            name: str,
            launch_type: str,
            target: str,
            *,
            is_pinned: bool = False,
            extra_aliases: list[str] | None = None,
        ) -> None:
            norm = normalize_app_name(name)
            if not norm or not target:
                return
            aliases = build_app_aliases(name, extra_aliases)
            existing = merged.get(norm)
            if existing is None:
                merged[norm] = SystemAppRecord(
                    name=name,
                    normalized_name=norm,
                    aliases=aliases,
                    launch_type=launch_type,
                    target=target,
                    is_pinned=is_pinned,
                    updated_at=now_iso,
                )
                return

            # Merge aliases and preserve pinned status
            merged_aliases = list(dict.fromkeys([*existing.aliases, *aliases]))
            existing.aliases = merged_aliases
            if is_pinned:
                existing.is_pinned = True

            # Prefer higher-priority launch_type (aumid > shortcut > exe)
            if _LAUNCH_TYPE_PRIORITY.get(launch_type, 0) > _LAUNCH_TYPE_PRIORITY.get(existing.launch_type, 0):
                existing.launch_type = launch_type
                existing.target = target
                existing.name = name

        # 1. Store / UWP / Edge & Chrome PWAs (AUMID)
        for item in discovered_start:
            _upsert_candidate(
                name=item["name"],
                launch_type="aumid",
                target=item["app_id"],
                is_pinned=False,
            )

        # 2. Start Menu .lnk shortcuts
        for item in discovered_shortcuts:
            _upsert_candidate(
                name=item["name"],
                launch_type="shortcut",
                target=item["target"],
                is_pinned=False,
            )

        # 3. Taskbar pinned .lnk apps
        for item in discovered_pins:
            _upsert_candidate(
                name=item["name"],
                launch_type="shortcut",
                target=item["target"],
                is_pinned=True,
            )

        with self._lock:
            with self._connect() as conn:
                existing_usage: dict[str, tuple[int, str | None]] = {}
                for row in conn.execute("SELECT normalized_name, launch_count, last_used_at FROM system_apps").fetchall():
                    existing_usage[str(row["normalized_name"])] = (
                        int(row["launch_count"] or 0),
                        row["last_used_at"],
                    )

                for norm, rec in merged.items():
                    prev_count, prev_used = existing_usage.get(norm, (0, None))
                    rec.launch_count = prev_count
                    rec.last_used_at = prev_used
                    conn.execute(
                        """
                        INSERT INTO system_apps (
                            name, normalized_name, aliases_json, launch_type, target,
                            is_pinned, launch_count, last_used_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(normalized_name) DO UPDATE SET
                            name = excluded.name,
                            aliases_json = excluded.aliases_json,
                            launch_type = excluded.launch_type,
                            target = excluded.target,
                            is_pinned = excluded.is_pinned,
                            updated_at = excluded.updated_at
                        """,
                        (
                            rec.name,
                            rec.normalized_name,
                            json.dumps(rec.aliases, ensure_ascii=False),
                            rec.launch_type,
                            rec.target,
                            1 if rec.is_pinned else 0,
                            rec.launch_count,
                            rec.last_used_at,
                            rec.updated_at,
                        ),
                    )
                conn.commit()

            records = self.load_cache()
            logger.info("SystemAppRegistry refreshed: %d native apps indexed (%s)", len(records), self._db_path)
            return records

    async def refresh_app_registry(
        self,
        *,
        start_apps: list[dict[str, str]] | None = None,
        start_menu_dirs: list[Path] | None = None,
        taskbar_pin_dir: Path | None = None,
    ) -> list[SystemAppRecord]:
        """Async non-blocking wrapper around `refresh_sync`."""
        return await asyncio.to_thread(
            self.refresh_sync,
            start_apps=start_apps,
            start_menu_dirs=start_menu_dirs,
            taskbar_pin_dir=taskbar_pin_dir,
        )

    async def ensure_fresh_on_startup(self, max_age_hours: float = 24.0) -> bool:
        """Load cache immediately; refresh asynchronously ONLY if empty or older than 24h."""
        await asyncio.to_thread(self.load_cache)
        if not self.is_stale(max_age_hours=max_age_hours):
            return False
        await self.refresh_app_registry()
        return True

    def find_app(self, query: str) -> SystemAppRecord | None:
        """Sub-millisecond fuzzy lookup: exact -> prefix -> token/alias match.

        Ranks native AUMID apps & pinned/frequently used apps first.
        """
        self._ensure_loaded()
        raw_q = (query or "").strip().lower()
        norm_q = normalize_app_name(raw_q)
        if not norm_q:
            return None

        with self._lock:
            records = list(self._cache.values())

        if not records:
            return None

        def _rank_key(rec: SystemAppRecord) -> tuple[int, int, int, int]:
            return (
                _LAUNCH_TYPE_PRIORITY.get(rec.launch_type, 0),
                1 if rec.is_pinned else 0,
                rec.launch_count,
                -abs(len(rec.normalized_name) - len(norm_q)),
            )

        # Tier 1: Exact normalized_name or exact alias match
        exact_hits: list[SystemAppRecord] = []
        for rec in records:
            if rec.normalized_name == norm_q:
                exact_hits.append(rec)
                continue
            if any(a == raw_q or normalize_app_name(a) == norm_q for a in rec.aliases):
                exact_hits.append(rec)
        if exact_hits:
            exact_hits.sort(key=_rank_key, reverse=True)
            return exact_hits[0]

        # Tier 2: Prefix match on normalized_name or alias
        prefix_hits: list[SystemAppRecord] = []
        for rec in records:
            if rec.normalized_name.startswith(norm_q) or norm_q.startswith(rec.normalized_name):
                prefix_hits.append(rec)
                continue
            for a in rec.aliases:
                na = normalize_app_name(a)
                if na and (na.startswith(norm_q) or norm_q.startswith(na)):
                    prefix_hits.append(rec)
                    break
        if prefix_hits:
            prefix_hits.sort(key=_rank_key, reverse=True)
            return prefix_hits[0]

        # Tier 3: Token / substring match
        q_tokens = [t for t in _NON_ALNUM_RE.split(raw_q) if t]
        token_hits: list[SystemAppRecord] = []
        for rec in records:
            haystack = f"{rec.name.lower()} {' '.join(rec.aliases)}"
            if norm_q in rec.normalized_name or raw_q in haystack:
                token_hits.append(rec)
                continue
            if q_tokens and all(tok in haystack for tok in q_tokens):
                token_hits.append(rec)
        if token_hits:
            token_hits.sort(key=_rank_key, reverse=True)
            return token_hits[0]

        return None

    def record_launch(self, normalized_name: str) -> SystemAppRecord | None:
        """Increment launch_count and update last_used_at in SQLite and in-memory cache."""
        now_iso = _utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE system_apps
                    SET launch_count = launch_count + 1,
                        last_used_at = ?
                    WHERE normalized_name = ?
                    """,
                    (now_iso, normalized_name),
                )
                conn.commit()
            rec = self._cache.get(normalized_name)
            if rec is not None:
                rec.launch_count += 1
                rec.last_used_at = now_iso
            return rec

    def list_ranked_apps(self, limit: int = 25) -> list[SystemAppRecord]:
        """Return apps ranked by (is_pinned DESC, launch_count DESC, last_used_at DESC)."""
        self._ensure_loaded()
        with self._lock:
            records = list(self._cache.values())
        records.sort(
            key=lambda r: (
                1 if r.is_pinned else 0,
                r.launch_count,
                r.last_used_at or "",
                _LAUNCH_TYPE_PRIORITY.get(r.launch_type, 0),
                r.name.lower(),
            ),
            reverse=True,
        )
        return records[: max(1, int(limit))]

    def get_top_apps_summary(self, limit: int = 25) -> str:
        """Return a compact 1-line summary of top pinned/used Windows apps for LLM context."""
        top = self.list_ranked_apps(limit=limit)
        if not top:
            return ""
        parts: list[str] = []
        for rec in top:
            tags: list[str] = []
            if rec.is_pinned:
                tags.append("pinned")
            if rec.launch_type == "aumid":
                tags.append("native")
            if rec.launch_count > 0:
                tags.append(f"used:{rec.launch_count}")
            suffix = f" ({','.join(tags)})" if tags else ""
            parts.append(f"{rec.name}{suffix}")
        return "Installed Windows apps (prefer native launch_app over browser URLs): " + ", ".join(parts)

    def launch_app(
        self,
        app_name: str,
        *,
        execution_registry: Any | None = None,
    ) -> dict[str, Any]:
        """Fast-path native app launch (< 200ms) through DesktopExecutionRegistry safety checks."""
        t0 = time.perf_counter()
        if session_manager.is_kill_switch_engaged:
            return {
                "success": False,
                "aborted_by_kill_switch": True,
                "error": "Aborted: Emergency kill-switch is engaged.",
            }

        query = (app_name or "").strip()
        if not query:
            return {"success": False, "error": "app_name must not be empty."}

        rec = self.find_app(query)
        if rec is None:
            return {
                "success": False,
                "app": query,
                "error": f"No installed app matching '{query}' was found in system_apps.",
            }

        from app.execution.contracts import ExecutionRequest, ExecutionStatus
        from app.execution.registry import desktop_executor

        registry = execution_registry or desktop_executor
        if rec.launch_type == "aumid":
            cmd_desc = f"explorer.exe shell:AppsFolder\\{rec.target}"
        else:
            cmd_desc = rec.target

        req = ExecutionRequest(
            capability="launch_app",
            command=cmd_desc,
            metadata={
                "app_name": rec.name,
                "launch_type": rec.launch_type,
                "target": rec.target,
                "fast_path_registry": True,
            },
        )
        res = registry.execute(req)
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        if res.status == ExecutionStatus.APPROVAL_REQUIRED:
            return {
                "success": False,
                "approval_required": True,
                "approval_token": res.approval_token,
                "approval_prompt": res.approval_prompt,
                "app": rec.name,
                "duration_ms": duration_ms,
                "error": res.stderr or "Approval required to launch application.",
            }
        if res.status == ExecutionStatus.DENIED:
            return {
                "success": False,
                "denied": True,
                "app": rec.name,
                "duration_ms": duration_ms,
                "error": res.stderr or "Application launch denied by policy.",
            }
        if not res.is_success:
            return {
                "success": False,
                "app": rec.name,
                "launch_type": rec.launch_type,
                "target": rec.target,
                "duration_ms": duration_ms,
                "error": res.stderr or f"Failed to launch {rec.name}.",
            }

        updated = self.record_launch(rec.normalized_name)
        return {
            "success": True,
            "app": rec.name,
            "normalized_name": rec.normalized_name,
            "launch_type": rec.launch_type,
            "target": rec.target,
            "is_pinned": rec.is_pinned,
            "launch_count": updated.launch_count if updated else rec.launch_count + 1,
            "duration_ms": duration_ms,
            "message": f"Launched {rec.name} ({rec.launch_type}) in {duration_ms}ms.",
        }


system_app_registry = SystemAppRegistry()


async def refresh_app_registry() -> list[SystemAppRecord]:
    """Refresh the global Windows native app registry asynchronously."""
    return await system_app_registry.refresh_app_registry()


def get_top_apps_summary(limit: int = 25) -> str:
    """Return a compact 1-line summary of top pinned & most-used Windows apps."""
    return system_app_registry.get_top_apps_summary(limit=limit)


def launch_app(app_name: str, *, execution_registry: Any | None = None) -> dict[str, Any]:
    """Fast-path launch of a native Windows app or PWA by fuzzy name."""
    return system_app_registry.launch_app(app_name, execution_registry=execution_registry)
