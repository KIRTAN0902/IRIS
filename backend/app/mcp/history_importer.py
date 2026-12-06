"""Historical Chat Importer for ChatGPT & Gemini Takeout into IRIS Brain.

Phase 4.1 Capabilities:
1. Multi-file ChatGPT export support: single `conversations.json`, split 2026 `.zip`
   archives (`conversations-000.json`, `conversations-001.json`, ...), or extracted
   directories with shard deduplication by conversation `id` (latest `update_time`).
2. Live Parent-Child Graph Skeleton Grounding (`load_graph_skeleton`): loads active
   `goal`, `project`, `priority`, `person`, and `task` hubs from `kb_nodes` and maps
   extracted child nodes directly onto existing canonical hubs via typed `kb_edges`.
3. Chronological Processing & Automatic `SUPERSEDES` Chaining: sorts all sessions
   oldest-to-newest and links newer decisions/facts/preferences on the same subject
   via `new_node -[SUPERSEDES]-> old_node`.
4. Lean Provenance Mode (`fingerprint_only=True`): stores full graph nodes/edges +
   SHA-256 `import_fingerprint` provenance with a compact `raw_content` stub instead
   of megabytes of raw old chat transcript.
5. Unrestricted Local Inbound + Scrubbed Cloud Distill: local SQLite writes are never
   blocked or redacted; opt-in `--distill` passes a transiently scrubbed prompt copy
   to `gemini-3.5-flash-lite` ONLY.
"""

from __future__ import annotations

import hashlib
import html
import inspect
import json
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import begin_immediate_write
from app.mcp.ontology import OntologyValidator, get_default_ontology
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, normalize_canonical_key
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode
from app.utils.datetime import utcnow

_ALLOWED_PARENT_TYPES = frozenset({"project", "goal", "priority", "person", "task"})
_ALLOWED_CHILD_TYPES = frozenset({"decision", "fact", "preference", "habit_pattern", "task", "person"})
_ALLOWED_RELATIONS = frozenset(
    {"DECIDED_FOR", "PART_OF", "ADVANCES", "BLOCKS", "OBSERVED_IN", "ASSOCIATED_WITH", "BELONGS_TO"}
)
_CHATGPT_SHARD_RE = re.compile(r"(?:^|/)conversations(?:-\d+)?\.json$", re.IGNORECASE)
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "using", "used",
        "use", "will", "should", "must", "decided", "decision", "prefer", "always",
        "our", "your", "have", "has", "are", "was", "were", "been", "being", "about",
        "model", "version", "new", "old", "now", "over", "under", "via",
    }
)


@dataclass
class ImportedSession:
    source: str  # "chatgpt" | "gemini"
    external_id: str
    title: str
    started_at: datetime
    messages: list[dict[str, str]] = field(default_factory=list)

    @property
    def raw_transcript(self) -> str:
        return "\n\n".join(
            f"[{m['role'].upper()}]\n{m['content']}" for m in self.messages if m.get("content")
        )

    @property
    def fingerprint(self) -> str:
        basis = f"{self.source}|{self.external_id}|{self.started_at.isoformat()}|{self.raw_transcript}"
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------
# HTML -> Markdown-ish plain text helper (preserves fenced code blocks)
# ------------------------------------------------------------------


class _CodePreservingHTMLStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "pre":
            self.parts.append("\n```\n")
        elif t in ("p", "div", "br", "li", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "pre":
            self.parts.append("\n```\n")
        elif t in ("p", "div", "li"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if data:
            self.parts.append(data)

    def get_text(self) -> str:
        joined = html.unescape("".join(self.parts))
        return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _strip_html_preserve_code(raw_html: str) -> str:
    if not raw_html:
        return ""
    stripper = _CodePreservingHTMLStripper()
    stripper.feed(raw_html)
    stripper.close()
    return stripper.get_text()


def _parse_iso_dt(raw: Any) -> datetime:
    if isinstance(raw, (int, float)) and raw > 0:
        return datetime.fromtimestamp(float(raw), tz=timezone.utc).replace(tzinfo=None)
    if isinstance(raw, str) and raw.strip():
        val = raw.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(val)
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            pass
        cleaned = re.sub(r"\s+[A-Z]{2,5}$", "", raw.strip())
        for fmt in ("%b %d, %Y, %I:%M:%S %p", "%B %d, %Y, %I:%M:%S %p", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(cleaned, fmt)
            except Exception:
                continue
    return utcnow()


# ------------------------------------------------------------------
# ChatGPT Export Parser (single JSON, split shards .zip, or directory)
# ------------------------------------------------------------------


def _extract_chatgpt_parts(content: dict[str, Any] | None) -> str:
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if isinstance(parts, list):
        chunks: list[str] = []
        for p in parts:
            if isinstance(p, str) and p.strip():
                chunks.append(p.strip())
            elif isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip():
                chunks.append(p["text"].strip())
        return "\n".join(chunks).strip()
    text_val = content.get("text")
    return text_val.strip() if isinstance(text_val, str) else ""


def _load_chatgpt_raw_conversations(path: Path) -> list[dict[str, Any]]:
    """Load and merge conversations from single JSON, split-shard .zip, or directory."""
    shards: list[list[dict[str, Any]]] = []

    if path.is_dir():
        files = sorted(
            f for f in path.rglob("*.json")
            if _CHATGPT_SHARD_RE.search(f.name)
        )
        if not files:
            raise ValueError(f"No conversations.json or conversations-*.json found in directory: {path}")
        for f in files:
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, list):
                shards.append(data)
    elif path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            members = sorted(
                n for n in zf.namelist()
                if _CHATGPT_SHARD_RE.search(n.replace("\\", "/"))
            )
            if not members:
                raise ValueError(f"No conversations.json or conversations-*.json found in zip: {path}")
            for member in members:
                data = json.loads(zf.read(member).decode("utf-8"))
                if isinstance(data, list):
                    shards.append(data)
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("Expected a JSON list of conversations in ChatGPT export.")
        shards.append(data)

    # Merge shards in sorted order, deduplicating by conversation id (keeping latest update_time)
    deduped: dict[str, tuple[float, dict[str, Any]]] = {}
    anonymous: list[dict[str, Any]] = []
    for shard in shards:
        for conv in shard:
            if not isinstance(conv, dict):
                continue
            cid = conv.get("id")
            if not cid:
                anonymous.append(conv)
                continue
            cid_str = str(cid)
            upd = float(conv.get("update_time") or conv.get("create_time") or 0.0)
            prev = deduped.get(cid_str)
            if prev is None or upd >= prev[0]:
                deduped[cid_str] = (upd, conv)

    return [pair[1] for pair in deduped.values()] + anonymous


def parse_chatgpt_export(path: str | Path) -> list[ImportedSession]:
    """Parse ChatGPT export (single JSON, split-shard .zip, or directory) recovering active branches."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"ChatGPT export not found: {p}")

    raw_conversations = _load_chatgpt_raw_conversations(p)
    sessions: list[ImportedSession] = []

    for idx, conv in enumerate(raw_conversations):
        mapping = conv.get("mapping") or {}
        current_id = conv.get("current_node")
        if not isinstance(mapping, dict) or not current_id or current_id not in mapping:
            continue

        # Walk backward from current_node -> parent to root (in-memory only; never stored as tree)
        chain: list[dict[str, Any]] = []
        visited: set[str] = set()
        cursor: str | None = str(current_id)
        while cursor and cursor in mapping and cursor not in visited:
            visited.add(cursor)
            node = mapping[cursor]
            if isinstance(node, dict):
                chain.append(node)
                parent = node.get("parent")
                cursor = str(parent) if parent else None
            else:
                break
        chain.reverse()

        messages: list[dict[str, str]] = []
        first_msg_ts: float | None = None
        for node in chain:
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            role = str((msg.get("author") or {}).get("role") or "").lower()
            if role not in ("user", "assistant"):
                continue
            text_val = _extract_chatgpt_parts(msg.get("content"))
            if not text_val:
                continue
            if first_msg_ts is None and msg.get("create_time"):
                try:
                    first_msg_ts = float(msg["create_time"])
                except Exception:
                    pass
            messages.append({"role": role, "content": text_val})

        if not messages:
            continue

        started_at = _parse_iso_dt(
            conv.get("create_time") or first_msg_ts or conv.get("update_time")
        )
        sessions.append(
            ImportedSession(
                source="chatgpt",
                external_id=str(conv.get("id") or f"chatgpt-{idx}"),
                title=str(conv.get("title") or messages[0]["content"][:80]).strip(),
                started_at=started_at,
                messages=messages,
            )
        )
    return sessions


# ------------------------------------------------------------------
# Gemini Takeout Parser (MyActivity.json, MyActivity.html, or .zip)
# ------------------------------------------------------------------


def _parse_gemini_json_entries(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        ts = _parse_iso_dt(item.get("time"))
        title = str(item.get("title") or "").strip()
        prompt = re.sub(r"^Prompted\s+", "", title, flags=re.IGNORECASE).strip()
        if not prompt and isinstance(item.get("prompt"), str):
            prompt = item["prompt"].strip()

        response_chunks: list[str] = []
        for html_item in item.get("safeHtmlItem") or []:
            if isinstance(html_item, dict) and html_item.get("html"):
                cleaned = _strip_html_preserve_code(str(html_item["html"]))
                if cleaned:
                    response_chunks.append(cleaned)
        if not response_chunks and isinstance(item.get("response"), str):
            response_chunks.append(item["response"].strip())

        response = "\n\n".join(response_chunks).strip()
        if not prompt and not response:
            continue
        entries.append({"time": ts, "prompt": prompt, "response": response})
    return entries


def _parse_gemini_html_entries(raw_html: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    cells = re.split(r'<div[^>]+class="[^"]*outer-cell[^"]*"[^>]*>', raw_html, flags=re.IGNORECASE)
    date_re = re.compile(
        r"([A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4},\s+\d{1,2}:\d{2}:\d{2}\s*[AP]M(?:\s+[A-Z]{2,5})?)"
    )
    for cell in cells[1:]:
        text = _strip_html_preserve_code(cell)
        if not text:
            continue
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        prompt = ""
        ts = utcnow()
        body_lines: list[str] = []
        for ln in lines:
            if not prompt and ln.lower().startswith("prompted "):
                prompt = ln[len("prompted ") :].strip()
                continue
            m = date_re.search(ln)
            if m:
                ts = _parse_iso_dt(m.group(1))
                continue
            if ln.lower() in ("gemini apps", "products:", "details:"):
                continue
            body_lines.append(ln)
        response = "\n".join(body_lines).strip()
        if prompt or response:
            entries.append({"time": ts, "prompt": prompt, "response": response})
    return entries


def parse_gemini_export(
    path: str | Path,
    *,
    session_gap_minutes: int = 30,
) -> list[ImportedSession]:
    """Parse Gemini Takeout (`MyActivity.json`, `MyActivity.html`, or `.zip`) and cluster by time gap."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Gemini export not found: {p}")

    entries: list[dict[str, Any]] = []
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p, "r") as zf:
            names = zf.namelist()
            json_member = next(
                (n for n in names if "gemini" in n.lower() and n.lower().endswith("myactivity.json")),
                None,
            ) or next((n for n in names if n.lower().endswith("myactivity.json")), None)
            html_member = next(
                (n for n in names if "gemini" in n.lower() and n.lower().endswith("myactivity.html")),
                None,
            ) or next((n for n in names if n.lower().endswith("myactivity.html")), None)
            if json_member:
                entries = _parse_gemini_json_entries(json.loads(zf.read(json_member).decode("utf-8")))
            elif html_member:
                entries = _parse_gemini_html_entries(zf.read(html_member).decode("utf-8", errors="replace"))
            else:
                raise ValueError(f"No Gemini MyActivity.json or MyActivity.html found in zip: {p}")
    elif p.suffix.lower() == ".html":
        entries = _parse_gemini_html_entries(p.read_text(encoding="utf-8", errors="replace"))
    else:
        entries = _parse_gemini_json_entries(json.loads(p.read_text(encoding="utf-8")))

    if not entries:
        return []

    entries.sort(key=lambda e: e["time"])
    gap = timedelta(minutes=max(1, int(session_gap_minutes)))

    clusters: list[list[dict[str, Any]]] = [[entries[0]]]
    for entry in entries[1:]:
        if entry["time"] - clusters[-1][-1]["time"] <= gap:
            clusters[-1].append(entry)
        else:
            clusters.append([entry])

    sessions: list[ImportedSession] = []
    for idx, cluster in enumerate(clusters):
        msgs: list[dict[str, str]] = []
        for item in cluster:
            if item["prompt"]:
                msgs.append({"role": "user", "content": item["prompt"]})
            if item["response"]:
                msgs.append({"role": "assistant", "content": item["response"]})
        if not msgs:
            continue
        first_ts = cluster[0]["time"]
        title = (cluster[0]["prompt"] or msgs[0]["content"])[:100].strip()
        sessions.append(
            ImportedSession(
                source="gemini",
                external_id=f"gemini-session-{first_ts.strftime('%Y%m%d%H%M%S')}-{idx}",
                title=title,
                started_at=first_ts,
                messages=msgs,
            )
        )
    return sessions


# ------------------------------------------------------------------
# Live Parent-Child Graph Skeleton & Temporal SUPERSEDES Helpers
# ------------------------------------------------------------------


def load_graph_skeleton(db: Session) -> list[dict[str, Any]]:
    """Query active parent hubs (`goal`, `project`, `priority`, `person`, `task`) from `kb_nodes`."""
    rows = (
        db.query(KBNode)
        .filter(
            KBNode.status != "superseded",
            KBNode.node_type.in_(tuple(_ALLOWED_PARENT_TYPES)),
        )
        .order_by(KBNode.updated_at.desc())
        .all()
    )
    skeleton: list[dict[str, Any]] = []
    for n in rows:
        try:
            aliases = json.loads(n.aliases_json or "[]")
        except Exception:
            aliases = []
        skeleton.append(
            {
                "id": n.id,
                "canonical_key": n.canonical_key,
                "node_type": n.node_type,
                "title": n.title,
                "aliases": [str(a) for a in aliases if a],
            }
        )
    return skeleton


def _register_in_skeleton(skeleton: list[dict[str, Any]], node: KBNode) -> None:
    if node.node_type not in _ALLOWED_PARENT_TYPES:
        return
    if any(item["canonical_key"] == node.canonical_key for item in skeleton):
        return
    try:
        aliases = json.loads(node.aliases_json or "[]")
    except Exception:
        aliases = []
    skeleton.append(
        {
            "id": node.id,
            "canonical_key": node.canonical_key,
            "node_type": node.node_type,
            "title": node.title,
            "aliases": [str(a) for a in aliases if a],
        }
    )


def _match_skeleton_hubs(
    session: ImportedSession,
    skeleton: list[dict[str, Any]],
    project_map: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    """Match a session against live skeleton hubs and optional project_map rules.

    Returns:
        (matched_existing_hubs, new_hub_specs[(node_type, canonical_key, title)])
    """
    haystack = f"{session.title}\n{session.raw_transcript[:3000]}".lower()
    matched_existing: list[dict[str, Any]] = []
    matched_keys: set[str] = set()

    # 1. Match against live skeleton (all parent types: project, goal, priority, person, task)
    for hub in skeleton:
        ckey = hub["canonical_key"]
        if ckey == "project:general":
            continue
        slug = ckey.split(":", 1)[-1]
        terms = list(dict.fromkeys([slug, hub["title"], *(hub.get("aliases") or [])]))
        for term in terms:
            t_low = str(term).strip().lower()
            if len(t_low) >= 3 and re.search(rf"\b{re.escape(t_low)}\b", haystack):
                if ckey not in matched_keys:
                    matched_keys.add(ckey)
                    matched_existing.append(hub)
                break

    # 2. Match against optional user-supplied project_map
    new_hub_specs: list[tuple[str, str, str]] = []
    if project_map:
        for proj_slug, keywords in project_map.items():
            kw_list = [keywords] if isinstance(keywords, str) else list(keywords or [])
            if any(kw and str(kw).lower() in haystack for kw in kw_list):
                ckey = normalize_canonical_key("project", proj_slug)
                if ckey not in matched_keys:
                    existing = next((h for h in skeleton if h["canonical_key"] == ckey), None)
                    if existing:
                        matched_keys.add(ckey)
                        matched_existing.append(existing)
                    else:
                        matched_keys.add(ckey)
                        new_hub_specs.append(("project", ckey, proj_slug))

    # 3. Fallback to project:general ONLY when zero hubs & zero project_map rules matched
    if not matched_existing and not new_hub_specs:
        existing_gen = next((h for h in skeleton if h["canonical_key"] == "project:general"), None)
        if existing_gen:
            matched_existing.append(existing_gen)
        else:
            new_hub_specs.append(("project", "project:general", "general"))

    return matched_existing, new_hub_specs


def _default_relation_for(child_type: str, parent_type: str) -> str:
    if parent_type == "goal":
        return "ADVANCES"
    if parent_type == "person":
        return "ASSOCIATED_WITH"
    if parent_type == "priority":
        return "ASSOCIATED_WITH"
    if child_type == "decision":
        return "DECIDED_FOR"
    if child_type == "task":
        return "PART_OF"
    if child_type == "habit_pattern":
        return "OBSERVED_IN"
    return "BELONGS_TO"


def _subject_tokens(text_val: str) -> set[str]:
    """Extract subject tokens ignoring pure version/numeric strings so model/version upgrades match."""
    # Strip model version patterns like '3.8', '4', 'v2', 'gemini-3.8-live' -> keep 'gemini', 'live', etc.
    cleaned = re.sub(r"\bv?\d+(?:\.\d+)*\b", " ", (text_val or "").lower())
    tokens = re.findall(r"[a-z]{3,}", cleaned)
    return {t for t in tokens if t not in _STOPWORDS}


def _derive_topic_key(title: str, summary: str) -> str:
    tokens = sorted(_subject_tokens(f"{title} {summary[:120]}"))
    return "-".join(tokens[:5]) if tokens else ""


def _find_supersedable_nodes(
    db: Session,
    *,
    parent_node_id: str,
    child_node: KBNode,
    topic_key: str,
    supersedes_topic_key: str | None = None,
) -> list[KBNode]:
    """Find active sibling child nodes of the same type under the same parent that should be superseded."""
    if child_node.node_type not in ("decision", "preference", "fact"):
        return []

    edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.valid_to.is_(None),
            or_(
                KBEdge.target_node_id == parent_node_id,
                KBEdge.source_node_id == parent_node_id,
            ),
        )
        .all()
    )
    sibling_ids = {
        (e.source_node_id if e.target_node_id == parent_node_id else e.target_node_id)
        for e in edges
    } - {child_node.id}
    if not sibling_ids:
        return []

    candidates = (
        db.query(KBNode)
        .filter(
            KBNode.id.in_(sibling_ids),
            KBNode.node_type == child_node.node_type,
            KBNode.status != "superseded",
        )
        .all()
    )

    new_tokens = _subject_tokens(f"{child_node.title} {child_node.summary}")
    new_sum_norm = (child_node.summary or "").strip().lower()
    matches: list[KBNode] = []

    for old in candidates:
        old_sum_norm = (old.summary or "").strip().lower()
        if old_sum_norm == new_sum_norm:
            continue
        try:
            old_attrs = json.loads(old.attributes_json or "{}")
        except Exception:
            old_attrs = {}
        old_topic = str(old_attrs.get("topic_key") or "").strip().lower()

        # 1. Explicit supersedes_topic_key or exact topic_key match
        if supersedes_topic_key and old_topic and supersedes_topic_key.strip().lower() == old_topic:
            matches.append(old)
            continue
        if topic_key and old_topic and topic_key.strip().lower() == old_topic:
            matches.append(old)
            continue

        # 2. High subject-token overlap on distinct summaries
        old_tokens = _subject_tokens(f"{old.title} {old.summary}")
        if new_tokens and old_tokens:
            overlap = len(new_tokens & old_tokens) / max(1, min(len(new_tokens), len(old_tokens)))
            if overlap >= 0.5 and len(new_tokens & old_tokens) >= 2:
                matches.append(old)

    return matches


def _default_cloud_distill(
    scrubbed_transcript: str,
    skeleton: list[dict[str, Any]],
) -> dict[str, Any]:
    """Opt-in ontology-first gemini-3.5-flash-lite distillation grounded in live graph skeleton."""
    api_key = (getattr(settings, "gemini_api_key", "") or "").strip()
    if not api_key:
        return {"parent_hubs": [], "nodes": [], "skip_trivial": False}
    try:
        from google import genai

        compact_skeleton = [
            {"canonical_key": h["canonical_key"], "node_type": h["node_type"], "title": h["title"]}
            for h in skeleton[:40]
        ]
        client = genai.Client(api_key=api_key)
        prompt = (
            "You are an ontology-first knowledge graph extractor for IRIS Brain.\n"
            "Map the conversation onto the EXISTING parent hubs whenever relevant instead of inventing duplicates.\n"
            f"EXISTING_GRAPH_SKELETON: {json.dumps(compact_skeleton)}\n\n"
            "Return ONLY strict JSON matching this exact schema:\n"
            '{"parent_hubs": [{"canonical_key": "...", "node_type": "project|goal|priority|person", "title": "..."}], '
            '"nodes": [{"node_type": "decision|fact|preference|habit_pattern|task|person", "topic_key": "...", '
            '"title": "...", "summary": "...", "parent_key": "...", '
            '"relation": "DECIDED_FOR|PART_OF|ADVANCES|BLOCKS|OBSERVED_IN|ASSOCIATED_WITH", '
            '"supersedes_topic_key": null}], "skip_trivial": false}\n\n'
            f"CONVERSATION:\n{scrubbed_transcript[:10000]}"
        )
        resp = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
        raw = (getattr(resp, "text", "") or "").strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
    except Exception:
        pass
    return {"parent_hubs": [], "nodes": [], "skip_trivial": False}


def _invoke_distill_fn(
    fn: Callable[..., Any],
    scrubbed_transcript: str,
    skeleton: list[dict[str, Any]],
) -> dict[str, Any]:
    """Support both 2-arg `(scrubbed_text, skeleton) -> dict` and legacy 1-arg `(scrubbed_text) -> list`."""
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        accepts_two = len(params) >= 2 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in params
        )
    except Exception:
        accepts_two = True

    res = fn(scrubbed_transcript, skeleton) if accepts_two else fn(scrubbed_transcript)
    if isinstance(res, dict):
        return {
            "parent_hubs": list(res.get("parent_hubs") or []),
            "nodes": list(res.get("nodes") or []),
            "skip_trivial": bool(res.get("skip_trivial", False)),
        }
    if isinstance(res, list):
        return {"parent_hubs": [], "nodes": res, "skip_trivial": False}
    return {"parent_hubs": [], "nodes": [], "skip_trivial": False}


# ------------------------------------------------------------------
# Main Import Pipeline
# ------------------------------------------------------------------


def import_sessions(
    db: Session,
    sessions: list[ImportedSession],
    *,
    min_chars: int = 120,
    include_short: bool = False,
    since: str | None = None,
    limit: int | None = None,
    project_map: dict[str, Any] | None = None,
    dry_run: bool = False,
    distill: bool = False,
    distill_fn: Callable[..., Any] | None = None,
    distill_delay_seconds: float = 0.0,
    fingerprint_only: bool = False,
) -> dict[str, Any]:
    """Import parsed chat sessions chronologically into IRIS Brain with skeleton grounding & SUPERSEDES."""
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    validator = OntologyValidator(get_default_ontology())

    # Step 1: Strict chronological sort (oldest -> newest) BEFORE processing
    ordered_sessions = sorted(sessions, key=lambda s: s.started_at)

    since_dt: datetime | None = None
    if since:
        since_dt = datetime.strptime(since.strip(), "%Y-%m-%d")

    # Load existing SHA-256 import fingerprints for O(1) deduplication
    existing_fps: set[str] = set()
    for (s_json,) in (
        db.query(KBEpisode.structured_json)
        .filter(KBEpisode.source_type == "history_import")
        .all()
    ):
        try:
            meta = json.loads(s_json or "{}")
            if meta.get("import_fingerprint"):
                existing_fps.add(str(meta["import_fingerprint"]))
        except Exception:
            continue

    # Load live parent-child graph skeleton from kb_nodes
    skeleton = load_graph_skeleton(db)
    initial_skeleton_keys = {h["canonical_key"] for h in skeleton}

    stats: dict[str, Any] = {
        "total_parsed": len(ordered_sessions),
        "filtered_since": 0,
        "filtered_short": 0,
        "skipped_duplicates": 0,
        "skipped_trivial": 0,
        "imported": 0,
        "nodes_created": 0,
        "supersedes_count": 0,
        "dry_run": dry_run,
        "fingerprint_only": fingerprint_only,
        "matched_projects": {},
        "matched_existing_hubs": {},
        "new_hubs_to_create": [],
        "estimated_supersedes": 0,
        "sample_titles": [],
    }

    candidates: list[tuple[ImportedSession, str]] = []
    seen_in_batch: set[str] = set()

    for sess in ordered_sessions:
        if since_dt and sess.started_at < since_dt:
            stats["filtered_since"] += 1
            continue
        transcript = sess.raw_transcript
        if not include_short and len(transcript) < min_chars:
            stats["filtered_short"] += 1
            continue
        fp = sess.fingerprint
        if fp in existing_fps or fp in seen_in_batch:
            stats["skipped_duplicates"] += 1
            continue
        seen_in_batch.add(fp)
        candidates.append((sess, fp))
        if limit is not None and len(candidates) >= limit:
            break

    # Dry-run preview (writes 0 rows to SQLite)
    if dry_run:
        seen_topics: dict[tuple[str, str], str] = {}
        new_hub_set: set[str] = set()
        for sess, _fp in candidates:
            matched_existing, new_specs = _match_skeleton_hubs(sess, skeleton, project_map)
            for h in matched_existing:
                ck = h["canonical_key"]
                stats["matched_existing_hubs"][ck] = stats["matched_existing_hubs"].get(ck, 0) + 1
                if h["node_type"] == "project":
                    slug = ck.split(":", 1)[-1]
                    stats["matched_projects"][slug] = stats["matched_projects"].get(slug, 0) + 1
            for ntype, ck, _title in new_specs:
                new_hub_set.add(ck)
                if ntype == "project":
                    slug = ck.split(":", 1)[-1]
                    stats["matched_projects"][slug] = stats["matched_projects"].get(slug, 0) + 1

            # Estimate potential SUPERSEDES collisions within batch
            primary_key = (
                matched_existing[0]["canonical_key"]
                if matched_existing
                else (new_specs[0][1] if new_specs else "project:general")
            )
            extracted = organizer._heuristic_extract(f"{sess.title}\n{sess.raw_transcript[:1500]}")
            for item in extracted:
                tkey = _derive_topic_key(str(item.get("title") or sess.title), str(item.get("summary") or ""))
                if tkey:
                    pair = (primary_key, tkey)
                    if pair in seen_topics and seen_topics[pair] != str(item.get("summary") or ""):
                        stats["estimated_supersedes"] += 1
                    seen_topics[pair] = str(item.get("summary") or "")

            if len(stats["sample_titles"]) < 10:
                stats["sample_titles"].append(sess.title)

        stats["new_hubs_to_create"] = sorted(new_hub_set - initial_skeleton_keys)
        stats["would_import"] = len(candidates)
        return stats

    active_distill_fn = distill_fn if distill_fn is not None else (_default_cloud_distill if distill else None)

    for idx, (sess, fp) in enumerate(candidates):
        raw_transcript = sess.raw_transcript
        source_client = f"import_{sess.source}"

        matched_existing, new_specs = _match_skeleton_hubs(sess, skeleton, project_map)

        distill_result: dict[str, Any] | None = None
        if active_distill_fn is not None:
            # Scrub transient secrets ONLY on the temporary copy passed to the LLM
            scrubbed_copy, _ = policy.scrub_outbound_payload(raw_transcript)
            distill_result = _invoke_distill_fn(active_distill_fn, scrubbed_copy, skeleton)
            if distill_delay_seconds > 0 and idx + 1 < len(candidates):
                time.sleep(distill_delay_seconds)
            if distill_result.get("skip_trivial"):
                stats["skipped_trivial"] += 1
                continue

        with begin_immediate_write(db):
            # 1. Resolve/create matched parent hubs (and any distill-nominated parent hubs)
            parent_nodes_by_key: dict[str, KBNode] = {}

            for hub in matched_existing:
                node = db.query(KBNode).filter(KBNode.id == hub["id"]).first()
                if node is not None:
                    parent_nodes_by_key[node.canonical_key] = node
                    stats["matched_existing_hubs"][node.canonical_key] = (
                        stats["matched_existing_hubs"].get(node.canonical_key, 0) + 1
                    )

            for ntype, ckey, title in new_specs:
                node = organizer.resolve_or_create_node(
                    db,
                    ntype,
                    title,
                    canonical_key=ckey,
                    source_client=source_client,
                    importance=0.8 if ckey != "project:general" else 0.5,
                )
                parent_nodes_by_key[node.canonical_key] = node
                _register_in_skeleton(skeleton, node)

            if distill_result:
                for ph in distill_result.get("parent_hubs") or []:
                    if not isinstance(ph, dict):
                        continue
                    pt = str(ph.get("node_type") or "project").lower()
                    if pt not in _ALLOWED_PARENT_TYPES:
                        continue
                    ptitle = str(ph.get("title") or ph.get("canonical_key") or "").strip()
                    if not ptitle:
                        continue
                    pckey = normalize_canonical_key(pt, str(ph.get("canonical_key") or ptitle))
                    if pckey in parent_nodes_by_key:
                        continue
                    pnode = organizer.resolve_or_create_node(
                        db,
                        pt,
                        ptitle,
                        canonical_key=pckey,
                        source_client=source_client,
                        importance=0.8 if pckey != "project:general" else 0.5,
                    )
                    parent_nodes_by_key[pnode.canonical_key] = pnode
                    _register_in_skeleton(skeleton, pnode)

            # Determine episode project_key (prefer matched project hub, else primary parent key)
            project_hubs = [n for n in parent_nodes_by_key.values() if n.node_type == "project"]
            primary_hub = project_hubs[0] if project_hubs else next(iter(parent_nodes_by_key.values()))
            episode_project_key = primary_hub.canonical_key
            if primary_hub.node_type == "project":
                slug = primary_hub.canonical_key.split(":", 1)[-1]
                stats["matched_projects"][slug] = stats["matched_projects"].get(slug, 0) + 1

            # 2. Write provenance episode (verbatim by default, compact stub when fingerprint_only=True)
            stored_raw = (
                f"[fingerprint-only import: {sess.title} ({len(sess.messages)} turns)]"
                if fingerprint_only
                else raw_transcript
            )
            episode = KBEpisode(
                source_type="history_import",
                source_client=source_client,
                project_key=episode_project_key,
                raw_content=stored_raw,
                structured_json=json.dumps(
                    {
                        "import_fingerprint": fp,
                        "fingerprint_only": fingerprint_only,
                        "source": sess.source,
                        "external_id": sess.external_id,
                        "title": sess.title,
                        "message_count": len(sess.messages),
                        "started_at": sess.started_at.isoformat(),
                    }
                ),
                linked_node_ids_json="[]",
                created_at=sess.started_at,
            )
            db.add(episode)
            db.flush()

            # 3. Organize extracted child nodes & link to parent hubs + chronological SUPERSEDES
            if distill_result is not None:
                raw_items = list(distill_result.get("nodes") or [])
            else:
                raw_items = organizer._heuristic_extract(f"{sess.title}\n{raw_transcript[:1500]}")

            linked_ids = [n.id for n in parent_nodes_by_key.values()]
            for item_idx, item in enumerate(raw_items[:6]):
                if not isinstance(item, dict):
                    continue
                nt = str(item.get("node_type") or "fact").lower()
                if nt not in _ALLOWED_CHILD_TYPES:
                    nt = "fact"
                title = str(item.get("title") or sess.title)[:180].strip()
                summary = str(item.get("summary") or title).strip()
                topic_key = str(item.get("topic_key") or "").strip().lower() or _derive_topic_key(title, summary)
                supersedes_topic_key = item.get("supersedes_topic_key")
                ckey = f"{nt}:{normalize_canonical_key(nt, title[:50]).split(':', 1)[-1]}-{episode.id}-{item_idx}"

                # Determine target parent hub(s) first so functional nodes can update in-place
                requested_parent_key = str(item.get("parent_key") or "").strip().lower()
                target_parents: list[KBNode] = []
                if requested_parent_key and requested_parent_key in parent_nodes_by_key:
                    target_parents = [parent_nodes_by_key[requested_parent_key]]
                elif requested_parent_key:
                    found_p = db.query(KBNode).filter(KBNode.canonical_key == requested_parent_key).first()
                    if found_p is not None:
                        target_parents = [found_p]
                        parent_nodes_by_key[found_p.canonical_key] = found_p
                if not target_parents:
                    target_parents = list(parent_nodes_by_key.values())

                # Phase 7.1: Check for existing active functional sibling -> update in-place with history
                reused_sibling: KBNode | None = None
                if get_default_ontology().is_functional_by_parent_topic(nt):
                    probe = KBNode(id="", node_type=nt, title=title, summary=summary)
                    for pnode in target_parents:
                        old_matches = _find_supersedable_nodes(
                            db,
                            parent_node_id=pnode.id,
                            child_node=probe,
                            topic_key=topic_key,
                            supersedes_topic_key=str(supersedes_topic_key) if supersedes_topic_key else None,
                        )
                        if old_matches:
                            reused_sibling = old_matches[0]
                            break

                if reused_sibling is not None:
                    child_node = organizer.update_node_in_place_with_history(
                        db,
                        reused_sibling,
                        title,
                        summary,
                        new_attributes={
                            "episode_id": episode.id,
                            "import_source": sess.source,
                            "topic_key": topic_key,
                            "started_at": sess.started_at.isoformat(),
                        },
                        source_client=source_client,
                        timestamp=sess.started_at,
                    )
                    stats["supersedes_count"] += 1
                    linked_ids.append(child_node.id)
                else:
                    child_node = organizer.resolve_or_create_node(
                        db,
                        nt,
                        title,
                        canonical_key=ckey,
                        summary=summary,
                        attributes={
                            "episode_id": episode.id,
                            "import_source": sess.source,
                            "topic_key": topic_key,
                            "started_at": sess.started_at.isoformat(),
                        },
                        importance=0.75 if nt == "decision" else 0.6,
                        source_client=source_client,
                    )
                    stats["nodes_created"] += 1
                    linked_ids.append(child_node.id)

                explicit_rel = str(item.get("relation") or "").strip().upper()
                for pnode in target_parents:
                    if pnode.id == child_node.id:
                        continue
                    rel = (
                        explicit_rel
                        if explicit_rel in _ALLOWED_RELATIONS
                        else _default_relation_for(nt, pnode.node_type)
                    )
                    is_valid, _reason = validator.validate_edge(child_node.node_type, rel, pnode.node_type)
                    if not is_valid:
                        continue
                    organizer.link_nodes(db, child_node.id, pnode.id, rel, weight=1.0)

            episode.linked_node_ids_json = json.dumps(list(dict.fromkeys(linked_ids)))
            db.flush()
            stats["imported"] += 1
            if len(stats["sample_titles"]) < 10:
                stats["sample_titles"].append(sess.title)

    return stats
