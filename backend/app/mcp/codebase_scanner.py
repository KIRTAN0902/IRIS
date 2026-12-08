"""Deterministic Full-Codebase Structural Scanner for IRIS Brain (`CodebaseScanner`).

Extracts a complete, high-density structural blueprint of any local repository in
< 2 seconds with zero LLM calls, respecting `.gitignore` + default excludes and
strictly omitting `.env` secret values (extracting env variable names ONLY).
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, normalize_canonical_key
from app.models.knowledge_brain import KBEpisode, KBNode
from app.utils.datetime import utcnow

# ---------------------------------------------------------------------------
# Default Ignores & File Classification
# ---------------------------------------------------------------------------

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".eggs",
    "coverage",
    "htmlcov",
    ".turbo",
    ".cache",
    "out",
    "target",
    ".idea",
    ".vscode",
    "site-packages",
    ".parcel-cache",
    ".svelte-kit",
    "backups",
    "data",
    ".gemini",
    ".agents",
    ".iris",
    ".iris_worktrees",
    ".playwright-mcp",
    "downloads",
    ".forge",
    "__snapshots__",
})

DEFAULT_IGNORE_FILES: frozenset[str] = frozenset({
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "uv.lock",
    "pipfile.lock",
    "cargo.lock",
    "composer.lock",
    "gemfile.lock",
    ".ds_store",
    "thumbs.db",
})

DEFAULT_IGNORE_GLOBS: tuple[str, ...] = (
    "*.min.js",
    "*.min.css",
    "*.bundle.js",
    "*.chunk.js",
    "*.map",
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.egg-info",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
)

BINARY_OR_MEDIA_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".svg",
    ".mp3", ".mp4", ".wav", ".ogg", ".webm", ".avi", ".mov", ".flac",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".whl",
    ".so", ".dll", ".exe", ".dylib", ".lib", ".a", ".o", ".obj",
    ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".onnx", ".bin", ".pt", ".pth", ".safetensors", ".gguf", ".parquet",
})

ENV_KEY_ONLY_FILES_RE = re.compile(r"^\.env(?:\..+)?$", re.I)
ENV_EXAMPLE_FILES_RE = re.compile(r"^\.env\.(?:example|sample|template|dist)$", re.I)
ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,64})\s*=")

LANG_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".sql": "sql",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".toml": "toml",
    ".md": "markdown",
    ".sh": "shell",
    ".ps1": "powershell",
    ".bat": "batch",
    ".cmd": "batch",
    ".css": "css",
    ".html": "html",
}

MAX_TEXT_FILE_BYTES = 512 * 1024  # 512 KB cap per source file
MAX_BLUEPRINT_CHARS = 12_000  # Strict <= 12k char (~3k token) cap on returned blueprint

# In-process file parse cache keyed by (abs_path, mtime_ns, size) for millisecond repeat scans
_FILE_PARSE_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}

# ---------------------------------------------------------------------------
# Regex Extractors for JS/TS, SQL, Env Keys & Stack Detection
# ---------------------------------------------------------------------------

_TS_EXPORT_FUNC_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.M,
)
_TS_EXPORT_CONST_RE = re.compile(
    r"^\s*export\s+(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=",
    re.M,
)
_TS_EXPORT_CLASS_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.M,
)
_TS_INTERFACE_TYPE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.M,
)
_TS_ROUTE_TAG_RE = re.compile(r'<Route\s+[^>]*path=["\']([^"\']+)["\']', re.I)
_TS_API_CALL_RE = re.compile(
    r'(?:fetch|axios\.(?:get|post|put|patch|delete)|(?:app|router)\.(?:get|post|put|patch|delete))\(\s*[`"\']((?:/api|/ws|/)[^`"\'\s]{1,120})[`"\']',
    re.I,
)
_TS_IMPORT_RE = re.compile(r'^\s*import\s+.*?from\s+["\']([^"\']+)["\']', re.M)
_TS_ENV_RE = re.compile(r"(?:process\.env|import\.meta\.env)\.([A-Z][A-Z0-9_]{1,64})\b")

_PY_ENV_RE = re.compile(
    r'(?:os\.getenv|os\.environ\.get)\(\s*["\']([A-Z][A-Z0-9_]{1,64})["\']|'
    r'os\.environ\[\s*["\']([A-Z][A-Z0-9_]{1,64})["\']\s*\]'
)

_SQL_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?\s*\((.*?)\);",
    re.I | re.S,
)
_SQL_VIRTUAL_TABLE_RE = re.compile(
    r"CREATE\s+VIRTUAL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?\s+USING\s+([A-Za-z0-9_]+)",
    re.I,
)
_SQL_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?\s+ON\s+[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?",
    re.I,
)

_STACK_SIGNATURES: dict[str, tuple[str, str]] = {
    "fastapi": ("frameworks", "FastAPI"),
    "flask": ("frameworks", "Flask"),
    "django": ("frameworks", "Django"),
    "starlette": ("frameworks", "Starlette"),
    "react": ("frameworks", "React"),
    "next": ("frameworks", "Next.js"),
    "vue": ("frameworks", "Vue"),
    "svelte": ("frameworks", "Svelte"),
    "express": ("frameworks", "Express"),
    "electron": ("frameworks", "Electron"),
    "three": ("frameworks", "Three.js"),
    "mcp": ("frameworks", "MCP"),
    "pydantic": ("frameworks", "Pydantic"),
    "tailwindcss": ("frameworks", "Tailwind CSS"),
    "sqlalchemy": ("databases", "SQLAlchemy"),
    "sqlite-vec": ("databases", "sqlite-vec"),
    "sqlite_vec": ("databases", "sqlite-vec"),
    "psycopg": ("databases", "PostgreSQL"),
    "psycopg2": ("databases", "PostgreSQL"),
    "asyncpg": ("databases", "PostgreSQL"),
    "prisma": ("databases", "Prisma"),
    "redis": ("databases", "Redis"),
    "pymongo": ("databases", "MongoDB"),
    "google-genai": ("ai_models", "Google GenAI (Gemini)"),
    "openai": ("ai_models", "OpenAI SDK"),
    "anthropic": ("ai_models", "Anthropic SDK"),
    "torch": ("ai_models", "PyTorch"),
    "transformers": ("ai_models", "HuggingFace Transformers"),
    "kokoro": ("ai_models", "Kokoro TTS"),
    "vite": ("build_tools", "Vite"),
    "pytest": ("build_tools", "pytest"),
    "vitest": ("build_tools", "Vitest"),
    "playwright": ("build_tools", "Playwright"),
    "typescript": ("build_tools", "TypeScript"),
    "uvicorn": ("build_tools", "Uvicorn"),
    "docker": ("build_tools", "Docker"),
    "sqlite3": ("databases", "SQLite"),
    "google": ("ai_models", "Google GenAI"),
}

_FEATURE_SHELF_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Desktop / UI", ("brain-ui/", "frontend/", "desktop/", "extension/", "components/", "pages/", ".tsx", ".jsx")),
    ("Brain & Memory", ("/mcp/", "brain", "memory", "librarian", "ontology", "consolidat", "organizer", "gateway", "reconcil")),
    ("Voice Pipeline", ("voice", "audio", "tts", "stt", "kokoro", "whisper", "worklet", "live_session")),
    ("Agent & Tools", ("agent", "tool", "skill", "planner", "orchestrat", "autonomy", "daemon", "workflow")),
    ("Core API", ("/api/", "/routes/", "router", "endpoint", "server", "main.py")),
    ("Data & Models", ("/models/", "/schemas/", "database", "migration", "backup", ".sql")),
)


def _infer_feature_shelf(rel_posix: str) -> str | None:
    """Map a repository source path to a coherent feature shelf name (skipping test files)."""
    low = f"/{rel_posix.lower()}"
    if "/tests/" in low or "/test_" in low or ".test." in low or ".spec." in low:
        return None
    for shelf_name, markers in _FEATURE_SHELF_RULES:
        if any(m in low for m in markers):
            return shelf_name
    if low.endswith((".py", ".ts", ".js")):
        return "Core Services"
    return None


# ---------------------------------------------------------------------------
# .gitignore Matcher
# ---------------------------------------------------------------------------

def _load_gitignore_patterns(repo_root: Path) -> list[str]:
    patterns: list[str] = []
    gi = repo_root / ".gitignore"
    if not gi.is_file():
        return patterns
    try:
        for raw in gi.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            patterns.append(line)
    except Exception:
        pass
    return patterns


def _is_gitignored(rel_posix: str, is_dir: bool, patterns: list[str]) -> bool:
    name = rel_posix.rsplit("/", 1)[-1]
    for pat in patterns:
        clean = pat.lstrip("/")
        dir_only = clean.endswith("/")
        if dir_only:
            clean = clean.rstrip("/")
            if not is_dir and not rel_posix.startswith(clean + "/") and f"/{clean}/" not in f"/{rel_posix}":
                continue
        if "/" in clean:
            if fnmatch.fnmatch(rel_posix, clean) or fnmatch.fnmatch(rel_posix, clean + "/*"):
                return True
        else:
            if fnmatch.fnmatch(name, clean) or fnmatch.fnmatch(rel_posix, clean):
                return True
            if is_dir and name == clean:
                return True
    return False


def _extract_env_keys_only(file_path: Path) -> list[str]:
    """Read ONLY environment variable names from a .env* file; NEVER read or store secret values."""
    keys: list[str] = []
    try:
        with file_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                m = ENV_LINE_RE.match(line)
                if m:
                    keys.append(m.group(1))
    except Exception:
        pass
    return sorted(set(keys))


def _first_line(text_val: str | None, max_len: int = 130) -> str:
    if not text_val:
        return ""
    for line in text_val.splitlines():
        s = line.strip()
        if s:
            return s[:max_len]
    return ""


# ---------------------------------------------------------------------------
# Language-Specific Static Extractors
# ---------------------------------------------------------------------------

def _extract_python_file(rel_posix: str, content: str) -> dict[str, Any]:
    """Deep stdlib `ast` extraction for Python files."""
    out: dict[str, Any] = {
        "file": rel_posix,
        "docstring": "",
        "classes": [],
        "functions": [],
        "routes": [],
        "models": [],
        "imports": [],
        "env_keys": sorted({g for m in _PY_ENV_RE.finditer(content) for g in m.groups() if g}),
    }
    try:
        tree = ast.parse(content, filename=rel_posix)
    except SyntaxError:
        return out

    out["docstring"] = _first_line(ast.get_docstring(tree))
    top_level_nodes = set(tree.body)

    def _decorator_route_info(dec: ast.expr) -> tuple[str, str, str] | None:
        call = dec if isinstance(dec, ast.Call) else None
        func = call.func if call else dec
        if isinstance(func, ast.Attribute):
            attr = func.attr.lower()
            owner = ""
            if isinstance(func.value, ast.Name):
                owner = func.value.id.lower()
            elif isinstance(func.value, ast.Attribute):
                owner = func.value.attr.lower()
            if attr in ("get", "post", "put", "patch", "delete", "websocket", "api_route", "route"):
                path_arg = ""
                if call and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                    path_arg = call.args[0].value
                return ("http_route", attr.upper(), path_arg)
            if owner == "mcp" and attr in ("tool", "resource", "prompt"):
                arg_val = ""
                if call and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                    arg_val = call.args[0].value
                return (f"mcp_{attr}", attr.upper(), arg_val)
        return None

    def _format_sig(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        args = [a.arg for a in fn.args.args if a.arg not in ("self", "cls")]
        kwonly = [a.arg for a in fn.args.kwonlyargs]
        all_a = [*args, *kwonly]
        if len(all_a) > 6:
            return ", ".join(all_a[:6]) + ", ..."
        return ", ".join(all_a)

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = []
            for b in node.bases:
                if isinstance(b, ast.Name):
                    bases.append(b.id)
                elif isinstance(b, ast.Attribute):
                    bases.append(b.attr)
            methods = [
                n.name
                for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (not n.name.startswith("_") or n.name == "__init__")
            ][:15]
            out["classes"].append({
                "name": node.name,
                "bases": bases,
                "methods": methods,
                "doc": _first_line(ast.get_docstring(node), 100),
            })

            # Detect SQLAlchemy / Pydantic / dataclass models
            base_set = set(bases)
            is_dataclass = any(
                (isinstance(d, ast.Name) and d.id == "dataclass")
                or (isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == "dataclass")
                for d in node.decorator_list
            )
            tablename = None
            fields: list[str] = []
            for item in node.body:
                if isinstance(item, ast.Assign):
                    for tgt in item.targets:
                        if isinstance(tgt, ast.Name):
                            if tgt.id == "__tablename__" and isinstance(item.value, ast.Constant):
                                tablename = str(item.value.value)
                            elif not tgt.id.startswith("_"):
                                fields.append(tgt.id)
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    if not item.target.id.startswith("_"):
                        fields.append(item.target.id)

            if tablename or (base_set & {"Base", "BaseModel", "SQLModel"}) or is_dataclass:
                kind = "sqlalchemy_table" if tablename else ("pydantic_model" if "BaseModel" in base_set else "dataclass")
                out["models"].append({
                    "file": rel_posix,
                    "name": tablename or node.name,
                    "class_name": node.name,
                    "kind": kind,
                    "fields": fields[:20],
                })

        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                rinfo = _decorator_route_info(dec)
                if rinfo:
                    kind, method_or_type, path_or_name = rinfo
                    out["routes"].append({
                        "file": rel_posix,
                        "kind": kind,
                        "method_or_type": method_or_type,
                        "path_or_name": path_or_name or node.name,
                        "handler": node.name,
                    })
            if not node.name.startswith("_"):
                out["functions"].append({
                    "name": node.name,
                    "sig": _format_sig(node),
                    "doc": _first_line(ast.get_docstring(node), 100),
                })

    # Single AST walk for imports + nested @mcp.tool() / @router.* functions
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            out["imports"].append(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out["imports"].append(alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node not in top_level_nodes:
            for dec in node.decorator_list:
                rinfo = _decorator_route_info(dec)
                if rinfo:
                    kind, method_or_type, path_or_name = rinfo
                    out["routes"].append({
                        "file": rel_posix,
                        "kind": kind,
                        "method_or_type": method_or_type,
                        "path_or_name": path_or_name or node.name,
                        "handler": node.name,
                    })
    out["imports"] = list(dict.fromkeys(out["imports"]))[:25]

    return out


def _extract_ts_js_file(rel_posix: str, content: str) -> dict[str, Any]:
    """Regex/structural extractor for TypeScript & JavaScript files."""
    exports = list(dict.fromkeys([
        *_TS_EXPORT_FUNC_RE.findall(content),
        *_TS_EXPORT_CLASS_RE.findall(content),
        *_TS_EXPORT_CONST_RE.findall(content),
    ]))[:20]
    interfaces = list(dict.fromkeys(_TS_INTERFACE_TYPE_RE.findall(content)))[:20]
    routes = list(dict.fromkeys(_TS_ROUTE_TAG_RE.findall(content)))[:15]
    api_calls = list(dict.fromkeys(_TS_API_CALL_RE.findall(content)))[:15]
    imports = list(dict.fromkeys(_TS_IMPORT_RE.findall(content)))[:20]
    env_keys = sorted(set(_TS_ENV_RE.findall(content)))
    return {
        "file": rel_posix,
        "exports": exports,
        "interfaces": interfaces,
        "routes": routes,
        "api_calls": api_calls,
        "imports": imports,
        "env_keys": env_keys,
    }


def _extract_sql_file(rel_posix: str, content: str) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    for m in _SQL_CREATE_TABLE_RE.finditer(content):
        tname = m.group(1)
        body = m.group(2)
        cols: list[str] = []
        for line in body.splitlines():
            s = line.strip().rstrip(",")
            if not s or s.startswith("--"):
                continue
            upper = s.upper()
            if upper.startswith(("PRIMARY ", "FOREIGN ", "UNIQUE ", "CHECK ", "CONSTRAINT ")):
                continue
            col_tok = re.match(r"^[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?", s)
            if col_tok:
                cols.append(col_tok.group(1))
        models.append({"file": rel_posix, "name": tname, "kind": "sql_table", "fields": cols[:20]})

    for m in _SQL_VIRTUAL_TABLE_RE.finditer(content):
        models.append({"file": rel_posix, "name": m.group(1), "kind": f"virtual_table:{m.group(2)}", "fields": []})

    for m in _SQL_INDEX_RE.finditer(content):
        models.append({"file": rel_posix, "name": m.group(1), "kind": f"sql_index:{m.group(2)}", "fields": []})
    return models


def _extract_yaml_schema_file(rel_posix: str, content: str) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    try:
        import yaml

        parsed = yaml.safe_load(content)
        if isinstance(parsed, dict):
            for section in ("classes", "entities", "tables", "relations", "models"):
                sec_val = parsed.get(section)
                if isinstance(sec_val, dict) and sec_val:
                    models.append({
                        "file": rel_posix,
                        "name": f"{Path(rel_posix).name}:{section}",
                        "kind": "yaml_schema",
                        "fields": list(sec_val.keys())[:25],
                    })
    except Exception:
        pass
    return models


def _extract_markdown_doc(rel_posix: str, content: str) -> dict[str, Any]:
    headings: list[str] = []
    summary_lines: list[str] = []
    for line in content.splitlines():
        s = line.strip()
        if s.startswith("#"):
            headings.append(s.lstrip("#").strip()[:90])
        elif s and not s.startswith(("```", "---", "|", "![", "[![")) and len(summary_lines) < 3:
            summary_lines.append(s)
    return {
        "file": rel_posix,
        "headings": headings[:12],
        "summary": " ".join(summary_lines)[:260],
    }


def _detect_stack_from_packages(pkg_names: set[str], raw_signals: set[str]) -> dict[str, list[str]]:
    stack: dict[str, set[str]] = {
        "frameworks": set(),
        "databases": set(),
        "ai_models": set(),
        "build_tools": set(),
    }
    all_tokens = {p.lower().strip() for p in (pkg_names | raw_signals) if p}
    for tok in all_tokens:
        for sig, (bucket, label) in _STACK_SIGNATURES.items():
            if tok == sig or tok.startswith(sig + "-") or tok.startswith(sig + "_"):
                stack[bucket].add(label)
    return {
        "frameworks": sorted(stack["frameworks"]),
        "databases": sorted(stack["databases"]),
        "ai_models": sorted(stack["ai_models"]),
        "build_tools": sorted(stack["build_tools"]),
        "packages": sorted(pkg_names)[:40],
    }


# ---------------------------------------------------------------------------
# CodebaseScanner
# ---------------------------------------------------------------------------

class CodebaseScanner:
    """Deterministic full-codebase scanner producing a compact structural blueprint + searchable manifest."""

    def __init__(self, organizer: KnowledgeOrganizer | None = None) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )

    def scan(
        self,
        repo_path: str | Path,
        *,
        project: str | None = None,
        db: Session | None = None,
        store_manifest: bool = True,
        preserve_status: bool = True,
        source_client: str = "mcp",
    ) -> dict[str, Any]:
        """Walk and statically analyze an entire local repository with zero LLM calls."""
        t0 = time.perf_counter()
        root = Path(repo_path).resolve()
        if not root.exists() or not root.is_dir():
            raise ValueError(f"Repository path does not exist or is not a directory: {repo_path}")

        proj_name = (project or root.name).strip() or root.name
        canonical_proj_key = normalize_canonical_key("project", proj_name)
        gitignore_patterns = _load_gitignore_patterns(root)

        file_hashes: dict[str, str] = {}
        lang_counts: Counter[str] = Counter()
        dir_files: dict[str, list[str]] = defaultdict(list)

        data_models: list[dict[str, Any]] = []
        api_routes: list[dict[str, Any]] = []
        core_modules: list[dict[str, Any]] = []
        frontend_components: list[dict[str, Any]] = []
        docs_excerpts: list[dict[str, Any]] = []
        entrypoints: list[dict[str, str]] = []
        scripts: dict[str, str] = {}
        env_keys: set[str] = set()
        packages: set[str] = set()
        raw_stack_signals: set[str] = set()

        # Centrality tracking for recommended_deep_read_files
        centrality_scores: dict[str, tuple[float, list[str]]] = {}
        import_fan_in: Counter[str] = Counter()
        manifest_entries: list[dict[str, Any]] = []
        feature_files_map: dict[str, list[str]] = defaultdict(list)
        feature_tech_map: dict[str, set[str]] = defaultdict(set)

        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir_path = Path(dirpath).relative_to(root)
            rel_dir_posix = "" if str(rel_dir_path) == "." else rel_dir_path.as_posix()

            # Prune ignored directories in-place
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in DEFAULT_IGNORE_DIRS or d.endswith(".egg-info"):
                    continue
                d_rel = f"{rel_dir_posix}/{d}" if rel_dir_posix else d
                if _is_gitignored(d_rel, True, gitignore_patterns):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                low_name = fname.lower()
                if low_name in DEFAULT_IGNORE_FILES:
                    continue
                if any(fnmatch.fnmatch(low_name, pat) for pat in DEFAULT_IGNORE_GLOBS):
                    continue

                full_path = Path(dirpath) / fname
                rel_posix = f"{rel_dir_posix}/{fname}" if rel_dir_posix else fname
                if _is_gitignored(rel_posix, False, gitignore_patterns):
                    continue

                ext = full_path.suffix.lower()
                if ext in BINARY_OR_MEDIA_EXTS:
                    continue

                # Strict Secret Safety: for .env* files, extract ONLY env var key names, never values!
                if ENV_KEY_ONLY_FILES_RE.match(fname):
                    keys = _extract_env_keys_only(full_path)
                    env_keys.update(keys)
                    # Hash only key names so secret values are never stored or leaked
                    key_hash = hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()
                    file_hashes[rel_posix] = key_hash
                    lang_counts["env"] += 1
                    dir_files[rel_dir_posix or "."].append(fname)
                    manifest_entries.append({
                        "file": rel_posix,
                        "lang": "env",
                        "symbols": keys[:25],
                    })
                    continue

                try:
                    st = full_path.stat()
                    cache_key = (str(full_path), st.st_mtime_ns, st.st_size)
                except Exception:
                    continue

                cached_entry = _FILE_PARSE_CACHE.get(cache_key)
                if cached_entry is not None:
                    if cached_entry.get("binary"):
                        continue
                    file_hash = cached_entry["hash"]
                    file_hashes[rel_posix] = file_hash
                    dir_files[rel_dir_posix or "."].append(fname)
                    lang = cached_entry["lang"]
                    lang_counts[lang] += 1
                    content = cached_entry.get("content", "")
                else:
                    try:
                        with full_path.open("rb") as fh:
                            raw_bytes = fh.read(MAX_TEXT_FILE_BYTES + 1)
                    except Exception:
                        continue
                    if b"\x00" in raw_bytes[:1024]:
                        _FILE_PARSE_CACHE[cache_key] = {"binary": True}
                        continue  # binary file

                    file_hash = hashlib.sha256(raw_bytes[:MAX_TEXT_FILE_BYTES]).hexdigest()
                    file_hashes[rel_posix] = file_hash
                    dir_files[rel_dir_posix or "."].append(fname)

                    content = raw_bytes[:MAX_TEXT_FILE_BYTES].decode("utf-8", errors="ignore")
                    lang = LANG_BY_EXT.get(ext, "dockerfile" if low_name.startswith("dockerfile") else "other")
                    lang_counts[lang] += 1
                    _FILE_PARSE_CACHE[cache_key] = {
                        "binary": False,
                        "hash": file_hash,
                        "lang": lang,
                        "content": "" if ext in (".py", ".ts", ".tsx", ".js", ".jsx") else content,
                        "parsed": None,
                    }
                    cached_entry = _FILE_PARSE_CACHE[cache_key]

                # --- Python ---
                if ext == ".py":
                    info = cached_entry.get("parsed")
                    if info is None:
                        info = _extract_python_file(rel_posix, content)
                        cached_entry["parsed"] = info
                    env_keys.update(info["env_keys"])
                    data_models.extend(info["models"])
                    api_routes.extend(info["routes"])
                    shelf_name = _infer_feature_shelf(rel_posix)
                    if shelf_name:
                        feature_files_map[shelf_name].append(rel_posix)
                    for imp in info["imports"]:
                        top = imp.split(".")[0]
                        raw_stack_signals.add(top)
                        import_fan_in[imp.replace(".", "/")] += 1
                        if shelf_name and top.lower() in _STACK_SIGNATURES:
                            feature_tech_map[shelf_name].add(_STACK_SIGNATURES[top.lower()][1])
                    symbols = [
                        *(c["name"] for c in info["classes"]),
                        *(f["name"] for f in info["functions"]),
                        *(r["path_or_name"] for r in info["routes"]),
                    ]
                    if info["classes"] or info["functions"] or info["docstring"]:
                        core_modules.append({
                            "file": rel_posix,
                            "docstring": info["docstring"],
                            "classes": [
                                f"{c['name']}({','.join(c['bases'])})" if c["bases"] else c["name"]
                                for c in info["classes"][:8]
                            ],
                            "functions": [
                                f"{f['name']}({f['sig']})" for f in info["functions"][:10]
                            ],
                        })
                    manifest_entries.append({
                        "file": rel_posix,
                        "lang": "python",
                        "symbols": list(dict.fromkeys(symbols))[:30],
                    })
                    # Centrality score
                    c_score = (
                        len(info["classes"]) * 2.5
                        + len(info["functions"]) * 1.0
                        + len(info["routes"]) * 3.0
                        + len(info["models"]) * 2.5
                    )
                    if "/tests/" in f"/{rel_posix}" or fname.startswith("test_"):
                        c_score *= 0.15
                    if c_score > 0:
                        reasons = []
                        if info["routes"]:
                            reasons.append(f"{len(info['routes'])} routes/tools")
                        if info["classes"]:
                            reasons.append(f"{len(info['classes'])} classes")
                        if info["models"]:
                            reasons.append(f"{len(info['models'])} models")
                        if info["functions"]:
                            reasons.append(f"{len(info['functions'])} functions")
                        centrality_scores[rel_posix] = (c_score, reasons)

                # --- TypeScript / JavaScript ---
                elif ext in (".ts", ".tsx", ".js", ".jsx"):
                    info = cached_entry.get("parsed")
                    if info is None:
                        info = _extract_ts_js_file(rel_posix, content)
                        cached_entry["parsed"] = info
                    env_keys.update(info["env_keys"])
                    shelf_name = _infer_feature_shelf(rel_posix)
                    if shelf_name:
                        feature_files_map[shelf_name].append(rel_posix)
                    for imp in info["imports"]:
                        if not imp.startswith("."):
                            pkg_top = imp.split("/")[0].lstrip("@")
                            raw_stack_signals.add(pkg_top)
                            if shelf_name and pkg_top.lower() in _STACK_SIGNATURES:
                                feature_tech_map[shelf_name].add(_STACK_SIGNATURES[pkg_top.lower()][1])
                    for call_path in info["api_calls"]:
                        api_routes.append({
                            "file": rel_posix,
                            "kind": "frontend_api_call",
                            "method_or_type": "HTTP",
                            "path_or_name": call_path,
                            "handler": info["exports"][0] if info["exports"] else Path(rel_posix).stem,
                        })
                    if info["exports"] or info["interfaces"] or info["routes"]:
                        frontend_components.append({
                            "file": rel_posix,
                            "exports": info["exports"][:10],
                            "interfaces": info["interfaces"][:10],
                            "routes": info["routes"][:8],
                        })
                    symbols = [*info["exports"], *info["interfaces"], *info["routes"]]
                    manifest_entries.append({
                        "file": rel_posix,
                        "lang": lang,
                        "symbols": list(dict.fromkeys(symbols))[:30],
                    })
                    c_score = len(info["exports"]) * 1.5 + len(info["interfaces"]) * 1.2 + len(info["routes"]) * 3.0
                    if ".test." in low_name or ".spec." in low_name:
                        c_score *= 0.15
                    if c_score > 0:
                        centrality_scores[rel_posix] = (
                            c_score,
                            [f"{len(info['exports'])} exports", f"{len(info['interfaces'])} types"],
                        )

                # --- SQL ---
                elif ext == ".sql":
                    sql_models = _extract_sql_file(rel_posix, content)
                    data_models.extend(sql_models)
                    manifest_entries.append({
                        "file": rel_posix,
                        "lang": "sql",
                        "symbols": [m["name"] for m in sql_models][:30],
                    })

                # --- YAML Schemas ---
                elif ext in (".yaml", ".yml") and (
                    "ontology" in low_name or "schema" in low_name or "policy" in low_name
                ):
                    ymodels = _extract_yaml_schema_file(rel_posix, content)
                    data_models.extend(ymodels)
                    manifest_entries.append({
                        "file": rel_posix,
                        "lang": "yaml",
                        "symbols": [f for m in ymodels for f in m.get("fields", [])][:25],
                    })

                # --- Manifests & Dependencies ---
                elif low_name == "package.json":
                    try:
                        pkg = json.loads(content)
                        for dep_sec in ("dependencies", "devDependencies"):
                            if isinstance(pkg.get(dep_sec), dict):
                                packages.update(pkg[dep_sec].keys())
                        if isinstance(pkg.get("scripts"), dict):
                            for sk, sv in pkg["scripts"].items():
                                scripts[f"{rel_posix}:{sk}"] = str(sv)[:120]
                    except Exception:
                        pass

                elif low_name == "requirements.txt":
                    for line in content.splitlines():
                        s = line.strip()
                        if not s or s.startswith(("#", "-")):
                            continue
                        pkg_tok = re.split(r"[=<>!~\[\s;]", s, maxsplit=1)[0].strip()
                        if pkg_tok:
                            packages.add(pkg_tok)

                elif low_name == "pyproject.toml":
                    for m in re.finditer(r'"([A-Za-z0-9_.-]+)(?:[=<>!~\[\s][^"]*)?"', content):
                        tok = m.group(1)
                        if len(tok) >= 2 and not tok.startswith("."):
                            packages.add(tok)

                elif low_name.startswith("dockerfile"):
                    raw_stack_signals.add("docker")
                    entrypoints.append({"file": rel_posix, "kind": "docker", "summary": _first_line(content, 100)})

                # --- Shell / Batch / PowerShell Entrypoints ---
                elif ext in (".bat", ".ps1", ".sh", ".cmd"):
                    entrypoints.append({
                        "file": rel_posix,
                        "kind": lang,
                        "summary": _first_line(content, 100),
                    })

                # --- Docs ---
                elif ext == ".md" and (
                    low_name in ("readme.md", "research.md", "project.md", "architecture.md")
                    or rel_dir_posix in ("", "docs")
                ):
                    docs_excerpts.append(_extract_markdown_doc(rel_posix, content))

        # Aggregate deterministic repo_fingerprint
        fp_lines = [f"{p}:{h}" for p, h in sorted(file_hashes.items())]
        repo_fingerprint = hashlib.sha256("\n".join(fp_lines).encode("utf-8")).hexdigest()[:32]

        # Compute incremental delta against previous scan stored in kb_episodes (if db provided)
        delta_since_last_scan = self._compute_delta(db, canonical_proj_key, file_hashes)

        # Build compact directory_map
        directory_map: list[dict[str, Any]] = []
        for d_key in sorted(dir_files.keys())[:40]:
            flist = dir_files[d_key]
            directory_map.append({
                "dir": d_key,
                "file_count": len(flist),
                "files": flist[:15],
                "role": self._infer_dir_role(d_key, flist),
            })

        # Boost centrality with internal import fan-in and pick top 5 recommended_deep_read_files
        ranked_deep: list[tuple[float, str, list[str]]] = []
        for fpath, (score, reasons) in centrality_scores.items():
            stem_no_ext = fpath.rsplit(".", 1)[0]
            fan = sum(cnt for imp_path, cnt in import_fan_in.items() if stem_no_ext.endswith(imp_path))
            final_score = score + fan * 1.5
            rlist = list(reasons)
            if fan > 0:
                rlist.append(f"imported {fan}x")
            ranked_deep.append((final_score, fpath, rlist))
        ranked_deep.sort(key=lambda t: t[0], reverse=True)
        recommended_deep_read_files = [
            {"file": fpath, "score": round(sc, 1), "reason": ", ".join(rlist[:3])}
            for sc, fpath, rlist in ranked_deep[:5]
        ]

        # Sort core_modules by centrality so huge repos keep the most important modules within cap
        core_modules.sort(
            key=lambda m: centrality_scores.get(m["file"], (0.0, []))[0],
            reverse=True,
        )

        scan_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        blueprint: dict[str, Any] = {
            "project_meta": {
                "name": proj_name,
                "canonical_key": canonical_proj_key,
                "root": str(root),
                "repo_fingerprint": repo_fingerprint,
                "total_files_scanned": len(file_hashes),
                "file_counts_by_lang": dict(sorted(lang_counts.items())),
                "scan_duration_ms": scan_duration_ms,
                "delta_since_last_scan": delta_since_last_scan,
            },
            "directory_map": directory_map,
            "dependencies_and_stack": _detect_stack_from_packages(packages, raw_stack_signals),
            "data_models_and_tables": data_models[:40],
            "api_routes_and_tools": api_routes[:50],
            "core_modules_and_symbols": core_modules[:45],
            "frontend_pages_and_components": frontend_components[:40],
            "entrypoints_and_env_keys": {
                "entrypoints": entrypoints[:20],
                "scripts": dict(list(scripts.items())[:25]),
                "env_keys": sorted(env_keys),
            },
            "docs_excerpts": docs_excerpts[:10],
            "recommended_deep_read_files": recommended_deep_read_files,
        }

        # Persist complete searchable file-to-symbol manifest as a single kb_episodes provenance record
        if db is not None and store_manifest:
            ep_id, proj_status = self._store_manifest_episode(
                db,
                proj_name=proj_name,
                canonical_proj_key=canonical_proj_key,
                repo_fingerprint=repo_fingerprint,
                file_hashes=file_hashes,
                manifest_entries=manifest_entries,
                preserve_status=preserve_status,
                source_client=source_client,
                feature_files_map=dict(feature_files_map),
                feature_tech_map={k: sorted(v) for k, v in feature_tech_map.items()},
            )
            blueprint["project_meta"]["manifest_episode_id"] = ep_id
            blueprint["project_meta"]["project_status"] = proj_status

        return self._cap_blueprint_chars(blueprint, max_chars=MAX_BLUEPRINT_CHARS)

    @staticmethod
    def _cap_blueprint_chars(blueprint: dict[str, Any], *, max_chars: int = MAX_BLUEPRINT_CHARS) -> dict[str, Any]:
        """Enforce strict <= max_chars (~3k tokens) cap on serialized blueprint JSON."""
        if len(json.dumps(blueprint, default=str)) <= max_chars:
            return blueprint

        # Stage 1: trim lower-priority verbose sections while keeping architecture & centrality
        blueprint["docs_excerpts"] = blueprint.get("docs_excerpts", [])[:3]
        blueprint["frontend_pages_and_components"] = blueprint.get("frontend_pages_and_components", [])[:8]
        blueprint["directory_map"] = [
            {"dir": d["dir"], "file_count": d["file_count"], "role": d["role"], "files": d.get("files", [])[:4]}
            for d in blueprint.get("directory_map", [])[:15]
        ]
        blueprint["data_models_and_tables"] = [
            {"file": m.get("file"), "name": m.get("name"), "kind": m.get("kind"), "fields": (m.get("fields") or [])[:6]}
            for m in blueprint.get("data_models_and_tables", [])[:12]
        ]
        blueprint["api_routes_and_tools"] = blueprint.get("api_routes_and_tools", [])[:15]
        blueprint["core_modules_and_symbols"] = [
            {
                "file": m["file"],
                "classes": (m.get("classes") or [])[:4],
                "functions": (m.get("functions") or [])[:4],
            }
            for m in blueprint.get("core_modules_and_symbols", [])[:12]
        ]
        delta = blueprint.get("project_meta", {}).get("delta_since_last_scan")
        if isinstance(delta, dict):
            for k in ("added_files", "changed_files", "deleted_files"):
                if isinstance(delta.get(k), list):
                    delta[k] = delta[k][:8]
        ep_env = blueprint.get("entrypoints_and_env_keys")
        if isinstance(ep_env, dict):
            ep_env["entrypoints"] = (ep_env.get("entrypoints") or [])[:10]
            ep_env["scripts"] = dict(list((ep_env.get("scripts") or {}).items())[:10])
            ep_env["env_keys"] = (ep_env.get("env_keys") or [])[:40]
        deps = blueprint.get("dependencies_and_stack")
        if isinstance(deps, dict) and isinstance(deps.get("packages"), list):
            deps["packages"] = deps["packages"][:20]

        # Stage 2: iterative shrink if still over budget
        shrink_keys = (
            "frontend_pages_and_components",
            "docs_excerpts",
            "core_modules_and_symbols",
            "api_routes_and_tools",
            "data_models_and_tables",
            "directory_map",
        )
        while len(json.dumps(blueprint, default=str)) > max_chars:
            shrunk = False
            for key in shrink_keys:
                val = blueprint.get(key)
                if isinstance(val, list) and len(val) > 2:
                    blueprint[key] = val[: max(2, len(val) // 2)]
                    shrunk = True
                    if len(json.dumps(blueprint, default=str)) <= max_chars:
                        break
            if not shrunk:
                for key in shrink_keys:
                    if isinstance(blueprint.get(key), list) and blueprint[key]:
                        blueprint[key] = blueprint[key][:1]
                break

        return blueprint

    @staticmethod
    def _infer_dir_role(dir_key: str, files: list[str]) -> str:
        low = dir_key.lower()
        if dir_key == ".":
            return "Repository root manifests & entrypoints"
        if "test" in low:
            return "Automated test suite"
        if "route" in low or "api" in low:
            return "API routes & HTTP contracts"
        if "model" in low or "schema" in low:
            return "Data models & schemas"
        if "mcp" in low:
            return "MCP server, knowledge graph & tools"
        if "component" in low or "ui" in low or "page" in low:
            return "Frontend UI pages & components"
        if "service" in low or "engine" in low or "core" in low:
            return "Core services & domain logic"
        if "doc" in low:
            return "Documentation"
        if any(f.endswith((".tsx", ".jsx")) for f in files):
            return "Frontend UI modules"
        if any(f.endswith(".py") for f in files):
            return "Python backend modules"
        return "Project modules"

    @staticmethod
    def _compute_delta(
        db: Session | None,
        canonical_proj_key: str,
        current_hashes: dict[str, str],
    ) -> dict[str, Any]:
        if db is None:
            return {
                "is_first_scan": True,
                "previous_fingerprint": None,
                "added_files": sorted(current_hashes.keys())[:30],
                "changed_files": [],
                "deleted_files": [],
                "added_count": len(current_hashes),
                "changed_count": 0,
                "deleted_count": 0,
                "unchanged_count": 0,
            }

        prev_ep = (
            db.query(KBEpisode)
            .filter(
                KBEpisode.source_type == "codebase_scan",
                KBEpisode.project_key == canonical_proj_key,
            )
            .order_by(KBEpisode.id.desc())
            .first()
        )
        if prev_ep is None:
            return {
                "is_first_scan": True,
                "previous_fingerprint": None,
                "added_files": sorted(current_hashes.keys())[:30],
                "changed_files": [],
                "deleted_files": [],
                "added_count": len(current_hashes),
                "changed_count": 0,
                "deleted_count": 0,
                "unchanged_count": 0,
            }

        try:
            prev_meta = json.loads(prev_ep.structured_json or "{}")
        except Exception:
            prev_meta = {}
        prev_hashes: dict[str, str] = dict(prev_meta.get("file_hashes") or {})
        prev_fp = prev_meta.get("repo_fingerprint")

        added = sorted(p for p in current_hashes if p not in prev_hashes)
        deleted = sorted(p for p in prev_hashes if p not in current_hashes)
        changed = sorted(p for p in current_hashes if p in prev_hashes and current_hashes[p] != prev_hashes[p])
        unchanged = sum(1 for p in current_hashes if p in prev_hashes and current_hashes[p] == prev_hashes[p])

        return {
            "is_first_scan": False,
            "previous_fingerprint": prev_fp,
            "added_files": added[:30],
            "changed_files": changed[:30],
            "deleted_files": deleted[:30],
            "added_count": len(added),
            "changed_count": len(changed),
            "deleted_count": len(deleted),
            "unchanged_count": unchanged,
        }

    def _store_manifest_episode(
        self,
        db: Session,
        *,
        proj_name: str,
        canonical_proj_key: str,
        repo_fingerprint: str,
        file_hashes: dict[str, str],
        manifest_entries: list[dict[str, Any]],
        preserve_status: bool,
        source_client: str,
        feature_files_map: dict[str, list[str]] | None = None,
        feature_tech_map: dict[str, list[str]] | None = None,
    ) -> tuple[int, str]:
        """Persist searchable file-to-symbol manifest in kb_episodes and emit feature -> tech shelves."""
        from app.mcp.librarian import LibrarianOrchestrator

        with begin_immediate_write(db):
            existing = db.query(KBNode).filter(KBNode.canonical_key == canonical_proj_key).first()
            target_status = (
                existing.status
                if (existing is not None and preserve_status)
                else "active"
            )
            proj_node = self.organizer.resolve_or_create_node(
                db,
                "project",
                existing.title if existing is not None else proj_name,
                canonical_key=canonical_proj_key,
                summary=existing.summary if (existing is not None and existing.summary) else f"Repository codebase: {proj_name}",
                importance=existing.importance if existing is not None else 0.85,
                status=target_status,
                source_client=source_client,
            )
            # Anchor newly created project hubs (or link if self:kirtan already exists)
            from app.mcp.ingestion import ensure_self_anchor

            if existing is None:
                self_node = ensure_self_anchor(db, self.organizer)
                self.organizer.link_nodes(db, self_node.id, proj_node.id, "WORKS_ON", weight=1.0)
            else:
                self_node = db.query(KBNode).filter(KBNode.canonical_key == "self:kirtan").first()
                if self_node is not None:
                    self.organizer.link_nodes(db, self_node.id, proj_node.id, "WORKS_ON", weight=1.0)

            # Feature-First Librarian Emission: project -> feature shelves -> USES_TECH satellites
            # Strictly skip mutating graph structure for sleeping/archived hubs when preserve_status=True
            if feature_files_map and not (
                existing is not None and preserve_status and existing.status in ("sleeping", "archived")
            ):
                librarian = LibrarianOrchestrator(organizer=self.organizer)
                tech_map = feature_tech_map or {}
                for shelf_name, flist in sorted(feature_files_map.items()):
                    if not flist:
                        continue
                    sample_files = ", ".join(flist[:5])
                    shelf_summary = f"{shelf_name} modules ({len(flist)} files): {sample_files}"
                    shelf_node = librarian.create_shelf(
                        db,
                        proj_node,
                        shelf_name,
                        shelf_type="feature",
                        summary=shelf_summary,
                        source_client=source_client or "codebase_scanner",
                    )
                    for tech_name in tech_map.get(shelf_name, [])[:8]:
                        librarian.cross_link(
                            db,
                            tech_name,
                            shelf_node,
                            relation_type="USES_TECH",
                            satellite_type="tech",
                            source_client=source_client or "codebase_scanner",
                        )
                # Ensure parent project status is strictly preserved (never wake sleeping projects)
                proj_node.status = target_status

            # Build compact searchable plain-text manifest (file path -> symbols)
            manifest_lines = [
                f"{e['file']}: {', '.join(e['symbols'])}" if e.get("symbols") else e["file"]
                for e in manifest_entries
            ]
            ep = KBEpisode(
                source_type="codebase_scan",
                source_client=source_client or "mcp",
                project_key=proj_node.canonical_key,
                raw_content="\n".join(manifest_lines),
                structured_json=json.dumps(
                    {
                        "repo_fingerprint": repo_fingerprint,
                        "total_files": len(file_hashes),
                        "file_hashes": file_hashes,
                        "manifest_entries": manifest_entries,
                    },
                    default=str,
                ),
                linked_node_ids_json=json.dumps([proj_node.id]),
                created_at=utcnow(),
            )
            db.add(ep)
            db.flush()
            return ep.id, proj_node.status
