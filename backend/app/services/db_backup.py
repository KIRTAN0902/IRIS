"""Automated Versioned Online SQLite Backup & Verified Restore for IRIS.

Uses SQLite's native Online Backup API (``sqlite3.Connection.backup``) so backups
and restores remain 100% WAL-safe while live chat, voice, and MCP servers run.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = _BACKEND_DIR / "iris.db"
DEFAULT_BACKUP_DIR = _BACKEND_DIR / "backups"
_BACKUP_NAME_RE = re.compile(r"^iris_(?P<tag>[a-z0-9_-]+)_(?P<ts>\d{8}_\d{6}(?:_\d+)?)\.db$", re.I)
_PROTECTED_TAGS: frozenset[str] = frozenset({"manual", "pre_wave1", "pre_restore"})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_sqlite_file(path: Path) -> tuple[bool, int, str]:
    """Run PRAGMA quick_check and verify kb_nodes readability."""
    if not path.is_file():
        return False, 0, "file_not_found"
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or str(qc[0]).lower() != "ok":
            return False, 0, f"quick_check_failed:{qc}"
        has_kb = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kb_nodes'"
        ).fetchone()
        kb_count = int(conn.execute("SELECT COUNT(*) FROM kb_nodes").fetchone()[0]) if has_kb else 0
        return True, kb_count, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, 0, f"verify_error:{type(exc).__name__}"
    finally:
        conn.close()


class DatabaseBackupService:
    """WAL-safe online SQLite backup, retention pruning, and verified restore."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        backup_dir: str | Path | None = None,
        *,
        max_auto_backups: int = 14,
    ) -> None:
        self.db_path = Path(db_path).resolve() if db_path else DEFAULT_DB_PATH.resolve()
        self.backup_dir = Path(backup_dir).resolve() if backup_dir else DEFAULT_BACKUP_DIR.resolve()
        self.max_auto_backups = max(1, int(max_auto_backups))

    def create_backup(self, *, tag: str = "auto") -> dict[str, Any]:
        """Create a WAL-safe online backup, verify integrity, and prune old auto backups."""
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Source database not found: {self.db_path}")

        safe_tag = re.sub(r"[^a-z0-9_-]+", "_", (tag or "auto").strip().lower()).strip("_") or "auto"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        dst = self.backup_dir / f"iris_{safe_tag}_{ts}.db"
        counter = 1
        while dst.exists():
            dst = self.backup_dir / f"iris_{safe_tag}_{ts}_{counter}.db"
            counter += 1

        src_conn = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        verified, kb_nodes_count, detail = _verify_sqlite_file(dst)
        if not verified:
            try:
                dst.unlink(missing_ok=True)
            except Exception:
                pass
            raise RuntimeError(f"Backup verification failed: {detail}")

        checksum = _sha256_file(dst)
        size_bytes = dst.stat().st_size
        pruned = self._prune_auto_backups() if safe_tag == "auto" else 0

        return {
            "ok": True,
            "filename": dst.name,
            "path": str(dst),
            "tag": safe_tag,
            "size_bytes": size_bytes,
            "sha256": checksum,
            "kb_nodes_count": kb_nodes_count,
            "verified": True,
            "pruned_auto_backups": pruned,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

    def _prune_auto_backups(self) -> int:
        """Keep at most ``max_auto_backups`` newest ``auto`` backups; never prune protected tags."""
        if not self.backup_dir.is_dir():
            return 0
        auto_files: list[Path] = []
        for p in self.backup_dir.glob("iris_*.db"):
            m = _BACKUP_NAME_RE.match(p.name)
            if not m:
                continue
            tag = m.group("tag").lower()
            if tag == "auto" and tag not in _PROTECTED_TAGS:
                auto_files.append(p)
        auto_files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        to_delete = auto_files[self.max_auto_backups :]
        deleted = 0
        for p in to_delete:
            try:
                p.unlink(missing_ok=True)
                deleted += 1
            except Exception:
                continue
        return deleted

    def list_backups(self, *, verify: bool = False) -> list[dict[str, Any]]:
        """List all backups newest-first."""
        if not self.backup_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        files = sorted(
            self.backup_dir.glob("iris_*.db"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for p in files:
            m = _BACKUP_NAME_RE.match(p.name)
            tag = m.group("tag").lower() if m else "unknown"
            st = p.stat()
            verified = True
            kb_count = None
            if verify:
                verified, kb_count, _ = _verify_sqlite_file(p)
            entries.append(
                {
                    "filename": p.name,
                    "path": str(p),
                    "tag": tag,
                    "size_bytes": st.st_size,
                    "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    "verified": verified,
                    **({"kb_nodes_count": kb_count} if kb_count is not None else {}),
                }
            )
        return entries

    def restore_backup(self, backup_path: str | Path, *, confirm: bool = False) -> dict[str, Any]:
        """Validate backup integrity, snapshot current DB as pre_restore, and restore via SQLite backup API."""
        if not confirm:
            raise ValueError("Restore requires confirm=True.")
        src = Path(backup_path).resolve()
        verified, kb_count, detail = _verify_sqlite_file(src)
        if not verified:
            raise ValueError(f"Backup '{src.name}' failed integrity verification: {detail}")

        safety_backup = None
        if self.db_path.is_file():
            safety_backup = self.create_backup(tag="pre_restore")

        src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(self.db_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        post_ok, post_kb, post_detail = _verify_sqlite_file(self.db_path)
        if not post_ok:
            raise RuntimeError(f"Post-restore verification failed: {post_detail}")

        return {
            "ok": True,
            "restored_from": str(src),
            "target_db": str(self.db_path),
            "pre_restore_backup": safety_backup["path"] if safety_backup else None,
            "kb_nodes_count": post_kb,
            "verified": True,
        }
