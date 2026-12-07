"""Unified KnowledgeOrganizer & Hybrid Graph+Vector+FTS5 Retrieval for IRIS Brain.

All inbound ingestion is 100% policy-free and lossless: raw text and structured
payloads are stored verbatim in local SQLite (`kb_episodes`, `kb_nodes`, `kb_edges`).
Outbound policy enforcement happens exclusively at egress in `policy.py`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Callable

import numpy as np
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5
from app.utils.datetime import utcnow

_PROJECT_SUFFIX_RE = re.compile(r"(?:\s+(?:app|project|repo|repository))+$", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}", re.IGNORECASE)


def _slugify(value: str) -> str:
    cleaned = _SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")
    return cleaned or "unnamed"


def normalize_canonical_key(node_type: str, raw: str) -> str:
    """Normalize entity names into stable canonical keys.

    Examples:
        ('project', 'IRIS') -> 'project:iris'
        ('project', 'iris') -> 'project:iris'
        ('project', 'IRIS App') -> 'project:iris'
        ('project', 'project:iris') -> 'project:iris'
    """
    nt = (node_type or "fact").strip().lower()
    text_val = (raw or "").strip()
    prefix = f"{nt}:"
    if text_val.lower().startswith(prefix):
        text_val = text_val[len(prefix):].strip()
    if nt == "project":
        stripped = _PROJECT_SUFFIX_RE.sub("", text_val).strip()
        if stripped:
            text_val = stripped
    return f"{nt}:{_slugify(text_val)}"


def _json_loads_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _build_embed_input(node_type: str, title: str, summary: str, aliases: list[str]) -> str:
    """Build embedding text without boilerplate type prefixes for bridge nodes."""
    nt = (node_type or "").strip().lower()
    if nt in ("tech", "concept"):
        # Strip generic "tech "/"concept " and boilerplate bridge summaries so distinct
        # technologies (e.g. React vs TypeScript) don't collide via shared prefixes.
        parts = [title or "", *(a for a in aliases if a and a.lower() != (title or "").lower())]
        return " ".join(p.strip() for p in parts if p and p.strip()).strip()
    return f"{nt} {title} {summary} {' '.join(aliases)}".strip()


def _to_naive_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class EmbeddingService:
    """Generates L2-normalized float32 embeddings for KBNode records.

    Uses ``gemini-embedding-001`` (768-d) when a live Gemini API key is configured
    and remote calls are enabled; otherwise falls back seamlessly to a deterministic
    zero-dependency local token + character-trigram hash vector so offline and
    test environments never break or consume API quota.
    """

    def __init__(
        self,
        model: str = "gemini-embedding-001",
        dim: int = 768,
        allow_remote: bool = True,
    ) -> None:
        self.model = model
        self.dim = dim
        self.allow_remote = allow_remote

    def embed_text(self, content: str) -> bytes:
        vec = np.asarray(self._embed_array(content), dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec = (vec / norm).astype(np.float32)
        return vec.tobytes()

    def _embed_array(self, content: str) -> np.ndarray:
        text_val = (content or "").strip()
        if not text_val:
            return np.zeros(self.dim, dtype=np.float32)

        api_key = (getattr(settings, "gemini_api_key", "") or "").strip()
        if self.allow_remote and api_key:
            try:
                from google import genai
                from google.genai import types

                client = genai.Client(api_key=api_key)
                resp = client.models.embed_content(
                    model=self.model,
                    contents=text_val,
                    config=types.EmbedContentConfig(output_dimensionality=self.dim),
                )
                embeddings = getattr(resp, "embeddings", None) or []
                if embeddings and getattr(embeddings[0], "values", None):
                    arr = np.asarray(embeddings[0].values, dtype=np.float32)
                    norm = float(np.linalg.norm(arr))
                    if norm > 0:
                        arr = arr / norm
                    return arr
            except Exception:
                pass

        return self._local_hash_embedding(text_val)

    def _local_hash_embedding(self, text_val: str) -> np.ndarray:
        """Deterministic L2-normalized float32 feature-hashing vector."""
        vec = np.zeros(self.dim, dtype=np.float32)
        lower = text_val.lower()
        tokens = _TOKEN_RE.findall(lower)
        for tok in tokens:
            h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "little")
            idx = h % self.dim
            sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
            vec[idx] += sign * 2.0
            # Character 3-grams for partial / morphological matching
            if len(tok) >= 4:
                for i in range(len(tok) - 2):
                    gram = tok[i : i + 3]
                    gh = int.from_bytes(
                        hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest(), "little"
                    )
                    vec[gh % self.dim] += (1.0 if ((gh >> 16) & 1) == 0 else -1.0) * 0.5

        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec /= norm
        return vec


def _sqlite_vec_available(db: Session) -> bool:
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return False
    try:
        row = db.execute(text("SELECT vec_version()")).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _sync_node_fts(db: Session, node: KBNode) -> None:
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return
    try:
        ensure_kb_fts5(db.connection())
        aliases = _json_loads_safe(node.aliases_json, [])
        attrs = _json_loads_safe(node.attributes_json, {})
        hist_terms = [
            f"{h.get('previous_title', '')} {h.get('previous_summary', '')}".strip()
            for h in (attrs.get("history") or [])
            if isinstance(h, dict)
        ]
        aliases_str = " ".join([*(str(a) for a in aliases if a), *hist_terms])
        db.execute(text("DELETE FROM kb_nodes_fts WHERE node_id = :nid"), {"nid": node.id})
        db.execute(
            text(
                "INSERT INTO kb_nodes_fts (node_id, node_type, canonical_key, title, summary, aliases) "
                "VALUES (:nid, :ntype, :ckey, :title, :summary, :aliases)"
            ),
            {
                "nid": node.id,
                "ntype": node.node_type,
                "ckey": node.canonical_key,
                "title": node.title,
                "summary": node.summary or "",
                "aliases": aliases_str,
            },
        )
    except Exception:
        pass


def _build_fts_query(raw_query: str) -> str:
    tokens = [t.strip('"') for t in _TOKEN_RE.findall(raw_query or "") if len(t) >= 2]
    if not tokens:
        return ""
    # Quote each token for FTS5 safety and OR them for high recall; BM25 ranks multi-term matches highest.
    escaped = []
    for tok in tokens[:12]:
        clean = tok.replace('"', "")
        if clean:
            escaped.append(f'"{clean}"')
    return " OR ".join(escaped)


class KnowledgeOrganizer:
    """Unified multi-stream organizer and hybrid graph+vector+FTS5 retriever."""

    def __init__(self, embedding_service: EmbeddingService | None = None) -> None:
        self.embeddings = embedding_service or EmbeddingService()

    # ------------------------------------------------------------------
    # Entity resolution & canonical graph primitives
    # ------------------------------------------------------------------

    def resolve_or_create_node(
        self,
        db: Session,
        node_type: str,
        title: str,
        *,
        canonical_key: str | None = None,
        summary: str = "",
        aliases: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
        ref_table: str | None = None,
        ref_id: str | None = None,
        sensitivity: str = "operational",
        importance: float = 0.5,
        status: str | None = None,
        source_client: str = "iris",
        embed: bool = True,
    ) -> KBNode:
        """Resolve an existing canonical node or create a new one without duplicates."""
        nt = (node_type or "fact").strip().lower()
        clean_title = (title or "").strip() or (canonical_key or nt)
        ckey = (
            normalize_canonical_key(nt, canonical_key)
            if canonical_key
            else normalize_canonical_key(nt, clean_title)
        )
        incoming_aliases = [a.strip() for a in (aliases or []) if a and a.strip()]
        if clean_title and clean_title not in incoming_aliases:
            incoming_aliases.append(clean_title)

        node: KBNode | None = None

        # 1. Match by (ref_table, ref_id) first so IRIS domain rows stay 1:1 with graph nodes
        if ref_table and ref_id is not None:
            node = (
                db.query(KBNode)
                .filter(KBNode.ref_table == ref_table, KBNode.ref_id == str(ref_id))
                .first()
            )

        # 2. Match by canonical_key
        if node is None:
            node = db.query(KBNode).filter(KBNode.canonical_key == ckey).first()

        # 3. Match by normalized alias or title within the same node_type
        # Skip global title-collision for project-scoped episodic items when an explicit unique
        # canonical_key was supplied (their dedup is strictly parent-scoped via reconciler.py).
        _scoped_item_types = {"decision", "fact", "knowledge", "preference", "checkpoint", "handoff", "blocker"}
        if node is None and not (canonical_key and nt in _scoped_item_types):
            candidate_keys = {normalize_canonical_key(nt, a) for a in incoming_aliases}
            candidate_keys.add(ckey)
            same_type = db.query(KBNode).filter(KBNode.node_type == nt).all()
            for existing in same_type:
                existing_keys = {existing.canonical_key, normalize_canonical_key(nt, existing.title)}
                for al in _json_loads_safe(existing.aliases_json, []):
                    existing_keys.add(normalize_canonical_key(nt, str(al)))
                if candidate_keys & existing_keys:
                    node = existing
                    break

        now = utcnow()
        if node is not None:
            existing_aliases = _json_loads_safe(node.aliases_json, [])
            merged_aliases = list(dict.fromkeys([*existing_aliases, *incoming_aliases]))
            node.aliases_json = json.dumps(merged_aliases)

            existing_attrs = _json_loads_safe(node.attributes_json, {})
            if attributes:
                existing_attrs.update(attributes)
                node.attributes_json = json.dumps(existing_attrs)

            text_changed = False
            if summary and summary != node.summary:
                node.summary = summary
                text_changed = True
            if ref_table and not node.ref_table:
                node.ref_table = ref_table
            if ref_id is not None and not node.ref_id:
                node.ref_id = str(ref_id)
            if sensitivity == "secret":
                node.sensitivity = "secret"
            if status and status != node.status:
                node.status = status
            if importance is not None:
                node.importance = max(0.0, min(1.0, float(importance)))
            node.updated_at = now
            node.last_accessed_at = now

            if embed and (text_changed or node.embedding_blob is None):
                embed_input = _build_embed_input(node.node_type, node.title, node.summary or "", merged_aliases)
                node.embedding_blob = self.embeddings.embed_text(embed_input)
                node.embedding_dim = self.embeddings.dim

            db.flush()
            _sync_node_fts(db, node)
            return node

        # Create brand-new node
        merged_aliases = list(dict.fromkeys(incoming_aliases))
        embed_blob = None
        embed_dim = None
        if embed:
            embed_input = _build_embed_input(nt, clean_title, summary or "", merged_aliases)
            embed_blob = self.embeddings.embed_text(embed_input)
            embed_dim = self.embeddings.dim

        node = KBNode(
            node_type=nt,
            canonical_key=ckey,
            title=clean_title,
            summary=summary or "",
            attributes_json=json.dumps(attributes or {}),
            aliases_json=json.dumps(merged_aliases),
            ref_table=ref_table,
            ref_id=str(ref_id) if ref_id is not None else None,
            sensitivity=sensitivity if sensitivity in ("operational", "secret") else "operational",
            importance=max(0.0, min(1.0, float(importance))),
            status=status or "active",
            embedding_blob=embed_blob,
            embedding_dim=embed_dim,
            source_client=source_client or "iris",
            created_at=now,
            updated_at=now,
            last_accessed_at=now,
        )
        db.add(node)
        db.flush()
        _sync_node_fts(db, node)
        return node

    def link_nodes(
        self,
        db: Session,
        source_id: str,
        target_id: str,
        relation_type: str,
        *,
        weight: float = 1.0,
        metadata: dict[str, Any] | None = None,
    ) -> KBEdge:
        """Idempotently create or strengthen a typed directed edge."""
        rel = (relation_type or "ASSOCIATED_WITH").strip().upper()
        existing = (
            db.query(KBEdge)
            .filter(
                KBEdge.source_node_id == source_id,
                KBEdge.target_node_id == target_id,
                KBEdge.relation_type == rel,
                KBEdge.valid_to.is_(None),
            )
            .first()
        )
        if existing is not None:
            existing.weight = max(float(existing.weight), float(weight))
            if metadata:
                cur = _json_loads_safe(existing.metadata_json, {})
                cur.update(metadata)
                existing.metadata_json = json.dumps(cur)
            db.flush()
            return existing

        edge = KBEdge(
            source_node_id=source_id,
            target_node_id=target_id,
            relation_type=rel,
            weight=float(weight),
            metadata_json=json.dumps(metadata or {}),
            valid_from=utcnow(),
            valid_to=None,
        )
        db.add(edge)
        db.flush()
        return edge

    def update_node_in_place_with_history(
        self,
        db: Session,
        existing_node: KBNode,
        new_title: str,
        new_summary: str,
        *,
        new_attributes: dict[str, Any] | None = None,
        source_client: str | None = None,
        timestamp: datetime | None = None,
        reason: str | None = None,
        new_status: str | None = None,
    ) -> KBNode:
        """Update a node in-place and append its prior snapshot into attributes_json.history."""
        now = timestamp or utcnow()
        clean_title = (new_title or existing_node.title).strip()
        clean_summary = (new_summary or "").strip()

        attrs = _json_loads_safe(existing_node.attributes_json, {})
        history = list(attrs.get("history") or [])

        title_changed = clean_title != (existing_node.title or "").strip()
        summary_changed = clean_summary != (existing_node.summary or "").strip()
        status_changed = bool(new_status and new_status != existing_node.status)

        if title_changed or summary_changed or status_changed:
            snap: dict[str, Any] = {
                "previous_title": existing_node.title,
                "previous_summary": existing_node.summary or "",
                "previous_status": existing_node.status,
                "replaced_at": now.isoformat(),
                "replaced_by_client": source_client or existing_node.source_client or "iris",
            }
            if reason:
                snap["reason"] = reason
            if not any(
                isinstance(h, dict)
                and h.get("previous_title") == snap["previous_title"]
                and h.get("previous_summary") == snap["previous_summary"]
                and h.get("previous_status", existing_node.status) == snap["previous_status"]
                and h.get("reason") == snap.get("reason")
                for h in history
            ):
                history.append(snap)

            existing_node.title = clean_title
            existing_node.summary = clean_summary

        if new_attributes:
            for k, v in new_attributes.items():
                if k == "history":
                    continue
                if k == "sources" and isinstance(v, list):
                    prev_sources = list(attrs.get("sources") or [])
                    attrs["sources"] = list(dict.fromkeys([*prev_sources, *v]))
                else:
                    attrs[k] = v
        attrs["history"] = history
        existing_node.attributes_json = json.dumps(attrs, default=str)
        if new_status:
            existing_node.status = new_status
        elif existing_node.status == "superseded":
            existing_node.status = "active"
        existing_node.updated_at = now
        existing_node.last_accessed_at = now
        if source_client:
            existing_node.source_client = source_client

        aliases = _json_loads_safe(existing_node.aliases_json, [])
        embed_input = f"{existing_node.node_type} {existing_node.title} {existing_node.summary} {' '.join(str(a) for a in aliases)}"
        existing_node.embedding_blob = self.embeddings.embed_text(embed_input)
        existing_node.embedding_dim = self.embeddings.dim

        db.flush()
        _sync_node_fts(db, existing_node)
        return existing_node

    def curate_node(
        self,
        db: Session,
        node_id_or_key: str,
        action: str,
        *,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        target_merge_id: str | None = None,
        reason: str | None = None,
        source_client: str = "iris_chat",
    ) -> dict[str, Any]:
        """Directly curate a knowledge node (update | set_status | merge) with full history provenance."""
        act = (action or "").strip().lower()
        if act not in ("update", "set_status", "merge"):
            raise ValueError(f"Unsupported curation action '{action}'. Must be update, set_status, or merge.")

        def _find_node(ref: str) -> KBNode | None:
            clean = (ref or "").strip()
            if not clean:
                return None
            found = db.query(KBNode).filter(or_(KBNode.id == clean, KBNode.canonical_key == clean)).first()
            if found is None:
                found = db.query(KBNode).filter(KBNode.canonical_key == clean.lower()).first()
            return found

        node = _find_node(node_id_or_key)
        if node is None:
            raise ValueError(f"Knowledge node '{node_id_or_key}' not found.")

        valid_statuses = ("active", "sleeping", "tentative", "archived")
        now = utcnow()

        if act == "update":
            if status is not None and status not in valid_statuses:
                raise ValueError(f"Invalid status '{status}'. Must be one of {valid_statuses}.")
            updated = self.update_node_in_place_with_history(
                db,
                node,
                title if title is not None else node.title,
                summary if summary is not None else node.summary,
                source_client=source_client,
                timestamp=now,
                reason=reason,
                new_status=status,
            )
            return {"ok": True, "action": "update", "node": self.serialize_node(updated)}

        if act == "set_status":
            if status not in valid_statuses:
                raise ValueError(f"Invalid status '{status}'. Must be one of {valid_statuses}.")
            prev_status = node.status
            attrs = _json_loads_safe(node.attributes_json, {})
            history = list(attrs.get("history") or [])
            if prev_status != status or reason:
                snap: dict[str, Any] = {
                    "previous_title": node.title,
                    "previous_summary": node.summary or "",
                    "previous_status": prev_status,
                    "replaced_at": now.isoformat(),
                    "replaced_by_client": source_client or "iris_chat",
                }
                if reason:
                    snap["reason"] = reason
                history.append(snap)
                attrs["history"] = history
                node.attributes_json = json.dumps(attrs, default=str)

            node.status = status
            node.updated_at = now
            node.last_accessed_at = now
            db.flush()
            _sync_node_fts(db, node)

            # When putting a project to sleep, pause its active Layer 2 execution noise while
            # keeping Layer 1 knowledge/tech/concept/decision/fact children searchable as reference.
            paused_execution = 0
            if node.node_type == "project" and status == "sleeping":
                exec_types = ("task", "priority", "goal", "handoff", "blocker")
                proj_edges = (
                    db.query(KBEdge)
                    .filter(
                        KBEdge.valid_to.is_(None),
                        or_(KBEdge.source_node_id == node.id, KBEdge.target_node_id == node.id),
                    )
                    .all()
                )
                nb_ids = {
                    e.target_node_id if e.source_node_id == node.id else e.source_node_id
                    for e in proj_edges
                }
                if nb_ids:
                    exec_nodes = (
                        db.query(KBNode)
                        .filter(
                            KBNode.id.in_(nb_ids),
                            KBNode.node_type.in_(exec_types),
                            KBNode.status.in_(("active", "pending", "in_progress")),
                        )
                        .all()
                    )
                    for en in exec_nodes:
                        en.status = "sleeping"
                        en.updated_at = now
                        _sync_node_fts(db, en)
                        paused_execution += 1
                    db.flush()

            return {
                "ok": True,
                "action": "set_status",
                "previous_status": prev_status,
                "paused_execution_count": paused_execution,
                "node": self.serialize_node(node),
            }

        # act == "merge"
        if not target_merge_id:
            raise ValueError("target_merge_id is required for action='merge'.")
        target = _find_node(target_merge_id)
        if target is None:
            raise ValueError(f"Target merge node '{target_merge_id}' not found.")
        if target.id == node.id:
            raise ValueError("Cannot merge a node into itself.")

        # 1. Combine unique summary sentences without duplication
        def _split_sentences(txt: str) -> list[str]:
            parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", (txt or "").strip()) if p.strip()]
            return parts

        t_sents = _split_sentences(target.summary or "")
        s_sents = _split_sentences(node.summary or "")
        seen_norm = {re.sub(r"\W+", " ", s.lower()).strip() for s in t_sents}
        merged_sents = list(t_sents)
        for s in s_sents:
            sn = re.sub(r"\W+", " ", s.lower()).strip()
            if sn and sn not in seen_norm:
                merged_sents.append(s)
                seen_norm.add(sn)
        combined_summary = " ".join(merged_sents).strip() or target.summary or node.summary or ""

        # 2. Deduplicate aliases & sources
        t_aliases = _json_loads_safe(target.aliases_json, [])
        s_aliases = _json_loads_safe(node.aliases_json, [])
        merged_aliases = list(dict.fromkeys([*t_aliases, node.title, *s_aliases]))
        target.aliases_json = json.dumps([a for a in merged_aliases if a])

        t_attrs = _json_loads_safe(target.attributes_json, {})
        s_attrs = _json_loads_safe(node.attributes_json, {})
        merged_sources = list(
            dict.fromkeys(
                [
                    *(t_attrs.get("sources") or []),
                    target.source_client,
                    *(s_attrs.get("sources") or []),
                    node.source_client,
                    source_client,
                ]
            )
        )
        t_attrs["sources"] = [src for src in merged_sources if src]
        t_history = list(t_attrs.get("history") or [])
        t_history.append(
            {
                "previous_title": target.title,
                "previous_summary": target.summary or "",
                "merged_from_id": node.id,
                "merged_from_key": node.canonical_key,
                "merged_from_title": node.title,
                "merged_from_summary": node.summary or "",
                "replaced_at": now.isoformat(),
                "replaced_by_client": source_client or "iris_chat",
                "reason": reason or f"Merged duplicate '{node.title}'",
            }
        )
        t_attrs["history"] = t_history
        target.attributes_json = json.dumps(t_attrs, default=str)
        target.summary = combined_summary
        target.updated_at = now
        target.last_accessed_at = now

        # 3. Re-point all edges from node -> target without self-loops or duplicates
        edges_repointed = 0
        incident = (
            db.query(KBEdge)
            .filter(or_(KBEdge.source_node_id == node.id, KBEdge.target_node_id == node.id))
            .all()
        )
        for edge in incident:
            new_src = target.id if edge.source_node_id == node.id else edge.source_node_id
            new_tgt = target.id if edge.target_node_id == node.id else edge.target_node_id
            if new_src == new_tgt:
                db.delete(edge)
                continue
            dup = (
                db.query(KBEdge)
                .filter(
                    KBEdge.id != edge.id,
                    KBEdge.source_node_id == new_src,
                    KBEdge.target_node_id == new_tgt,
                    KBEdge.relation_type == edge.relation_type,
                    KBEdge.valid_to.is_(None),
                )
                .first()
            )
            if dup is not None:
                dup.weight = max(float(dup.weight), float(edge.weight))
                db.delete(edge)
            else:
                edge.source_node_id = new_src
                edge.target_node_id = new_tgt
                edges_repointed += 1

        # 4. Re-point all episodes provenance links
        episodes_repointed = 0
        linked_eps = (
            db.query(KBEpisode)
            .filter(KBEpisode.linked_node_ids_json.contains(node.id))
            .all()
        )
        for ep in linked_eps:
            ids = _json_loads_safe(ep.linked_node_ids_json, [])
            if node.id in ids:
                new_ids = list(dict.fromkeys([target.id if nid == node.id else nid for nid in ids]))
                ep.linked_node_ids_json = json.dumps(new_ids)
                episodes_repointed += 1

        # 5. Archive merged source duplicate & re-index target
        node.status = "archived"
        node.updated_at = now

        embed_input = f"{target.node_type} {target.title} {target.summary} {' '.join(str(a) for a in merged_aliases if a)}"
        target.embedding_blob = self.embeddings.embed_text(embed_input)
        target.embedding_dim = self.embeddings.dim

        db.flush()
        _sync_node_fts(db, target)
        _sync_node_fts(db, node)

        return {
            "ok": True,
            "action": "merge",
            "merged_node_id": node.id,
            "edges_repointed": edges_repointed,
            "episodes_repointed": episodes_repointed,
            "target_node": self.serialize_node(target),
        }

    def supersede_node(
        self,
        db: Session,
        old_node_id: str,
        new_node_id: str,
    ) -> KBEdge | None:
        """Mark old_node superseded, close its active validity window, and link SUPERSEDES."""
        old_node = db.query(KBNode).filter(KBNode.id == old_node_id).first()
        new_node = db.query(KBNode).filter(KBNode.id == new_node_id).first()
        if old_node is None or new_node is None:
            return None

        now = utcnow()
        old_node.status = "superseded"
        old_node.importance = min(float(old_node.importance), 0.15)
        old_node.updated_at = now

        # Close active edges belonging to the superseded node (except SUPERSEDES edges)
        active_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                KBEdge.relation_type != "SUPERSEDES",
                or_(
                    KBEdge.source_node_id == old_node_id,
                    KBEdge.target_node_id == old_node_id,
                ),
            )
            .all()
        )
        for e in active_edges:
            e.valid_to = now

        edge = self.link_nodes(
            db,
            new_node_id,
            old_node_id,
            "SUPERSEDES",
            weight=1.0,
            metadata={"superseded_at": now.isoformat()},
        )
        db.flush()
        _sync_node_fts(db, old_node)
        return edge

    # ------------------------------------------------------------------
    # Multi-stream ingestion (100% policy-free & lossless)
    # ------------------------------------------------------------------

    def ingest_structured_event(
        self,
        db: Session,
        source_type: str,
        source_client: str,
        project_key: str | None,
        payload: dict[str, Any],
    ) -> tuple[KBEpisode, list[KBNode]]:
        """Deterministically log an episode and organize structured entities into the graph."""
        linked_nodes: list[KBNode] = []
        raw_project = project_key or payload.get("project")
        norm_project_key: str | None = None
        project_node: KBNode | None = None

        if raw_project:
            project_node = self.resolve_or_create_node(
                db,
                "project",
                str(raw_project),
                source_client=source_client,
                importance=0.85,
            )
            norm_project_key = project_node.canonical_key
            linked_nodes.append(project_node)

        raw_content = str(
            payload.get("raw_content")
            or payload.get("what_changed")
            or payload.get("summary")
            or payload.get("goal")
            or payload.get("title")
            or json.dumps(payload, default=str)
        )

        episode = KBEpisode(
            source_type=source_type,
            source_client=source_client or "iris",
            project_key=norm_project_key,
            raw_content=raw_content,
            structured_json=json.dumps(payload, default=str),
            linked_node_ids_json="[]",
            created_at=utcnow(),
        )
        db.add(episode)
        db.flush()

        # Organize based on source_type
        if source_type == "mcp_checkpoint":
            milestone = str(payload.get("milestone") or f"checkpoint-{episode.id}")
            ckey = f"checkpoint:{_slugify(milestone)}-{episode.id}"
            cp_node = self.resolve_or_create_node(
                db,
                "checkpoint",
                milestone,
                canonical_key=ckey,
                summary=str(payload.get("what_changed") or ""),
                attributes={
                    "episode_id": episode.id,
                    "files_changed": payload.get("files_changed", []),
                    "tests_status": payload.get("tests_status", "unknown"),
                    "blockers": payload.get("blockers", []),
                    "next_steps": payload.get("next_steps", []),
                },
                importance=0.75,
                status="completed",
                source_client=source_client,
            )
            linked_nodes.append(cp_node)
            if project_node is not None:
                self.link_nodes(db, cp_node.id, project_node.id, "HAS_CHECKPOINT", weight=1.0)

        elif source_type == "mcp_handoff":
            title = str(payload.get("title") or f"handoff-{episode.id}")
            ckey = f"handoff:{_slugify(title)}-{episode.id}"
            ho_node = self.resolve_or_create_node(
                db,
                "handoff",
                title,
                canonical_key=ckey,
                summary=str(payload.get("goal") or ""),
                attributes={
                    "episode_id": episode.id,
                    "goal": payload.get("goal", ""),
                    "decisions": payload.get("decisions", []),
                    "constraints": payload.get("constraints", []),
                    "rejected_ideas": payload.get("rejected_ideas", []),
                    "file_hints": payload.get("file_hints", []),
                    "raw_context": payload.get("raw_context"),
                    "target_client": payload.get("target_client", "antigravity"),
                },
                importance=0.85,
                status=str(payload.get("status") or "pending"),
                source_client=source_client,
            )
            linked_nodes.append(ho_node)
            if project_node is not None:
                self.link_nodes(db, ho_node.id, project_node.id, "HAS_HANDOFF", weight=1.0)

            for idx, dec in enumerate(payload.get("decisions") or []):
                dec_text = str(dec).strip()
                if not dec_text:
                    continue
                dec_node = self.resolve_or_create_node(
                    db,
                    "decision",
                    dec_text[:180],
                    canonical_key=f"decision:{_slugify(dec_text[:60])}-{episode.id}-{idx}",
                    summary=dec_text,
                    importance=0.8,
                    source_client=source_client,
                )
                linked_nodes.append(dec_node)
                self.link_nodes(db, dec_node.id, ho_node.id, "DERIVED_FROM", weight=1.0)
                if project_node is not None:
                    self.link_nodes(db, dec_node.id, project_node.id, "DECIDED_FOR", weight=1.0)

        elif source_type in ("task_event", "priority_event", "goal_event", "project_event"):
            event_type = str(payload.get("event_type") or source_type).lower()
            title = str(payload.get("title") or "Untitled")
            metadata = dict(payload.get("metadata") or {})
            ref_table = payload.get("ref_table") or metadata.get("ref_table")
            ref_id = payload.get("ref_id") or metadata.get("ref_id")

            goal_node: KBNode | None = None
            goal_name = payload.get("goal") or metadata.get("goal")
            if goal_name:
                goal_node = self.resolve_or_create_node(
                    db,
                    "goal",
                    str(goal_name),
                    ref_table="goals" if metadata.get("goal_id") else None,
                    ref_id=str(metadata["goal_id"]) if metadata.get("goal_id") else None,
                    importance=0.85,
                    source_client=source_client,
                )
                linked_nodes.append(goal_node)

            if "priority" in event_type or source_type == "priority_event":
                node_type = "priority"
                importance = 0.9
            elif "goal" in event_type or source_type == "goal_event":
                node_type = "goal"
                importance = 0.85
            elif "project" in event_type or source_type == "project_event":
                node_type = "project"
                importance = 0.85
            else:
                node_type = "task"
                prio = str(metadata.get("priority", "")).upper()
                importance = {"CRITICAL": 0.95, "HIGH": 0.8, "MEDIUM": 0.6, "LOW": 0.4}.get(
                    prio, 0.65
                )

            status = str(metadata.get("status") or ("completed" if "completed" in event_type else "active")).lower()
            if status in ("todo", "open"):
                status = "pending"
            elif status == "done":
                status = "completed"

            main_node = self.resolve_or_create_node(
                db,
                node_type,
                title,
                summary=str(metadata.get("description") or metadata.get("summary") or title),
                attributes=metadata,
                ref_table=ref_table,
                ref_id=str(ref_id) if ref_id is not None else None,
                importance=importance,
                status=status,
                source_client=source_client,
            )
            linked_nodes.append(main_node)

            if project_node is not None and main_node.id != project_node.id:
                rel = "PART_OF" if node_type == "task" else "BELONGS_TO"
                self.link_nodes(db, main_node.id, project_node.id, rel, weight=1.0)
            if goal_node is not None and main_node.id != goal_node.id:
                self.link_nodes(db, main_node.id, goal_node.id, "ADVANCES", weight=1.0)

            # Behavioral awareness: update HabitPattern on task completion
            if "completed" in event_type or (node_type == "task" and status == "completed"):
                now = utcnow()
                hour = now.hour
                window = (
                    "morning" if 5 <= hour < 12 else
                    "afternoon" if 12 <= hour < 17 else
                    "evening" if 17 <= hour < 22 else
                    "night"
                )
                habit_key = f"habit_pattern:task-completion-{_slugify(str(raw_project or 'general'))}"
                existing_habit = db.query(KBNode).filter(KBNode.canonical_key == habit_key).first()
                prev_attrs = _json_loads_safe(existing_habit.attributes_json, {}) if existing_habit else {}
                count = int(prev_attrs.get("completion_count", 0)) + 1
                windows = dict(prev_attrs.get("time_windows", {}))
                windows[window] = int(windows.get(window, 0)) + 1
                peak_window = max(windows.items(), key=lambda kv: kv[1])[0]
                habit_node = self.resolve_or_create_node(
                    db,
                    "habit_pattern",
                    f"Task completion pattern ({raw_project or 'general'})",
                    canonical_key=habit_key,
                    summary=(
                        f"Completed {count} task(s); most active completion window: {peak_window}."
                    ),
                    attributes={
                        "completion_count": count,
                        "time_windows": windows,
                        "peak_window": peak_window,
                        "last_completed_task": title,
                    },
                    importance=0.7,
                    source_client=source_client,
                )
                linked_nodes.append(habit_node)
                if project_node is not None:
                    self.link_nodes(db, habit_node.id, project_node.id, "OBSERVED_IN", weight=1.0)

        episode.linked_node_ids_json = json.dumps(list(dict.fromkeys(n.id for n in linked_nodes)))
        db.flush()
        return episode, linked_nodes

    def ingest_interaction_turn(
        self,
        db: Session,
        source_type: str,
        source_client: str,
        text_content: str,
        *,
        project_hint: str | None = None,
        llm_extractor: Callable[[str, str | None], list[dict[str, Any]]] | None = None,
    ) -> tuple[KBEpisode, list[KBNode]]:
        """Capture a chat/voice/browser turn verbatim and organize extracted knowledge nodes."""
        linked_nodes: list[KBNode] = []
        project_node: KBNode | None = None
        norm_project_key: str | None = None

        if project_hint:
            project_node = self.resolve_or_create_node(
                db,
                "project",
                project_hint,
                source_client=source_client,
                importance=0.85,
            )
            norm_project_key = project_node.canonical_key
            linked_nodes.append(project_node)

        episode = KBEpisode(
            source_type=source_type,
            source_client=source_client or "iris",
            project_key=norm_project_key,
            raw_content=text_content,
            structured_json=json.dumps({"project_hint": project_hint}),
            linked_node_ids_json="[]",
            created_at=utcnow(),
        )
        db.add(episode)
        db.flush()

        extracted: list[dict[str, Any]] = []
        if llm_extractor is not None:
            try:
                extracted = llm_extractor(text_content, project_hint) or []
            except Exception:
                extracted = []
        else:
            extracted = self._heuristic_extract(text_content)

        for idx, item in enumerate(extracted):
            nt = str(item.get("node_type") or "fact").lower()
            title = str(item.get("title") or text_content[:120]).strip()
            summary = str(item.get("summary") or text_content).strip()
            rel = str(item.get("relation_type") or ("DECIDED_FOR" if nt == "decision" else "BELONGS_TO"))
            node = self.resolve_or_create_node(
                db,
                nt,
                title,
                canonical_key=item.get("canonical_key") or f"{nt}:{_slugify(title[:60])}-{episode.id}-{idx}",
                summary=summary,
                attributes=item.get("attributes") or {"episode_id": episode.id},
                sensitivity=str(item.get("sensitivity") or "operational"),
                importance=float(item.get("importance", 0.75 if nt in ("decision", "priority") else 0.6)),
                source_client=source_client,
            )
            linked_nodes.append(node)
            if project_node is not None and node.id != project_node.id:
                self.link_nodes(db, node.id, project_node.id, rel, weight=1.0)

        episode.linked_node_ids_json = json.dumps(list(dict.fromkeys(n.id for n in linked_nodes)))
        db.flush()
        return episode, linked_nodes

    @staticmethod
    def _heuristic_extract(text_content: str) -> list[dict[str, Any]]:
        """Deterministic offline extractor for decisions, priorities, preferences, and facts."""
        cleaned = (text_content or "").strip()
        if not cleaned:
            return []
        lower = cleaned.lower()
        results: list[dict[str, Any]] = []
        if any(k in lower for k in ("decided", "decision", "let's use", "we will use", "switch to", "standardized on", "use gemini")):
            results.append({"node_type": "decision", "title": cleaned[:160], "summary": cleaned, "relation_type": "DECIDED_FOR", "importance": 0.8})
        elif any(k in lower for k in ("priority", "must ", "critical", "constraint", "deadline", "non-negotiable")):
            results.append({"node_type": "priority", "title": cleaned[:160], "summary": cleaned, "relation_type": "BELONGS_TO", "importance": 0.9})
        elif any(k in lower for k in ("prefer", "always ", "never ", "i like ")):
            results.append({"node_type": "preference", "title": cleaned[:160], "summary": cleaned, "relation_type": "ASSOCIATED_WITH", "importance": 0.7})
        elif any(k in lower for k in ("blocked by", "blocker")):
            results.append({"node_type": "fact", "title": cleaned[:160], "summary": cleaned, "relation_type": "BLOCKS", "importance": 0.85})
        return results

    # ------------------------------------------------------------------
    # Hybrid FTS5 + Vector Cosine + Graph Traversal Retrieval
    # ------------------------------------------------------------------

    def hybrid_graph_retrieve(
        self,
        db: Session,
        query: str,
        *,
        project_key: str | None = None,
        limit: int = 8,
        hops: int = 1,
        include_secrets: bool = False,
        include_archived: bool = False,
        include_sleeping: bool = True,
    ) -> dict[str, Any]:
        """Hybrid lexical (FTS5 BM25) + vector cosine + recency + importance + N-hop graph expansion."""
        norm_proj = normalize_canonical_key("project", project_key) if project_key else None
        q_blob = self.embeddings.embed_text(query or "")
        q_vec = np.frombuffer(q_blob, dtype=np.float32)

        # 1. Lexical FTS5 scores
        lex_scores: dict[str, float] = {}
        bind = db.get_bind()
        fts_query = _build_fts_query(query)
        if bind is not None and bind.dialect.name == "sqlite" and fts_query:
            try:
                ensure_kb_fts5(db.connection())
                rows = db.execute(
                    text(
                        "SELECT node_id, bm25(kb_nodes_fts) AS rank "
                        "FROM kb_nodes_fts WHERE kb_nodes_fts MATCH :q "
                        "ORDER BY rank LIMIT 50"
                    ),
                    {"q": fts_query},
                ).fetchall()
                for nid, rank in rows:
                    # FTS5 bm25() returns more negative values for better matches
                    score = 1.0 / (1.0 + max(0.0, float(rank) + 10.0) / 10.0) if rank is not None else 0.5
                    lex_scores[str(nid)] = max(0.0, min(1.0, score))
            except Exception:
                pass

        # 2. Vector cosine similarity (sqlite-vec when available, else NumPy float32 BLOB)
        vec_scores: dict[str, float] = {}
        vector_backend = "numpy-blob"
        if _sqlite_vec_available(db):
            try:
                rows = db.execute(
                    text(
                        "SELECT id, vec_distance_cosine(embedding_blob, :qvec) AS dist "
                        "FROM kb_nodes WHERE embedding_blob IS NOT NULL AND embedding_dim = :dim"
                    ),
                    {"qvec": q_blob, "dim": self.embeddings.dim},
                ).fetchall()
                vector_backend = "sqlite-vec"
                for nid, dist in rows:
                    if dist is not None:
                        sim = 1.0 - float(dist)
                        vec_scores[str(nid)] = max(0.0, min(1.0, (sim + 1.0) / 2.0))
            except Exception:
                vector_backend = "numpy-blob"

        all_nodes = db.query(KBNode).all()
        nodes_by_id = {n.id: n for n in all_nodes}

        # Identify sleeping projects and their directly attached reference children
        sleeping_project_ids = {
            n.id for n in all_nodes if n.node_type == "project" and n.status == "sleeping"
        }
        sleeping_child_ids: set[str] = set()
        if sleeping_project_ids:
            sleep_edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    or_(
                        KBEdge.source_node_id.in_(sleeping_project_ids),
                        KBEdge.target_node_id.in_(sleeping_project_ids),
                    ),
                )
                .all()
            )
            for se in sleep_edges:
                other_id = (
                    se.target_node_id
                    if se.source_node_id in sleeping_project_ids
                    else se.source_node_id
                )
                other_node = nodes_by_id.get(other_id)
                if other_node is not None and other_node.node_type not in ("self", "project"):
                    sleeping_child_ids.add(other_id)

        if vector_backend == "numpy-blob":
            q_norm = float(np.linalg.norm(q_vec))
            for n in all_nodes:
                if n.embedding_blob and n.embedding_dim == self.embeddings.dim and q_norm > 0:
                    n_vec = np.frombuffer(n.embedding_blob, dtype=np.float32)
                    n_norm = float(np.linalg.norm(n_vec))
                    if n_norm > 0:
                        sim = float(np.dot(q_vec, n_vec) / (q_norm * n_norm))
                        vec_scores[n.id] = max(0.0, min(1.0, (sim + 1.0) / 2.0))

        # Optional project subgraph membership for boosting
        project_neighbor_ids: set[str] = set()
        if norm_proj:
            proj_node = db.query(KBNode).filter(KBNode.canonical_key == norm_proj).first()
            if proj_node is not None:
                project_neighbor_ids.add(proj_node.id)
                proj_edges = (
                    db.query(KBEdge)
                    .filter(
                        or_(
                            KBEdge.source_node_id == proj_node.id,
                            KBEdge.target_node_id == proj_node.id,
                        )
                    )
                    .all()
                )
                for e in proj_edges:
                    project_neighbor_ids.add(e.source_node_id)
                    project_neighbor_ids.add(e.target_node_id)

        # 3. Combine scores (withholding secrets unless include_secrets=True)
        now = utcnow()
        withheld_secrets_count = 0
        scored: list[tuple[float, KBNode]] = []
        for n in all_nodes:
            if n.status == "archived" and not include_archived:
                continue
            if not include_sleeping and (n.status == "sleeping" or n.id in sleeping_child_ids):
                continue
            if n.sensitivity == "secret" and not include_secrets:
                # Only count withheld secrets if they have some relevance or match project
                if (
                    n.id in lex_scores
                    or vec_scores.get(n.id, 0.0) > 0.52
                    or (norm_proj and n.id in project_neighbor_ids)
                ):
                    withheld_secrets_count += 1
                continue

            s_lex = lex_scores.get(n.id, 0.0)
            s_vec = vec_scores.get(n.id, 0.0)
            age_days = max(0.0, (now - _to_naive_utc(n.updated_at)).total_seconds() / 86400.0)
            s_recency = math.exp(-age_days / 30.0)
            s_imp = max(0.0, min(1.0, float(n.importance)))

            combined = 0.45 * s_lex + 0.35 * s_vec + 0.10 * s_recency + 0.10 * s_imp
            if norm_proj and n.id in project_neighbor_ids:
                combined += 0.15
            if n.status == "superseded":
                combined *= 0.25
            elif n.status == "archived":
                combined *= 0.35

            scored.append((combined, n))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        seed_limit = max(1, min(limit, len(scored)))
        seeds = scored[:seed_limit]
        selected_scores: dict[str, float] = {n.id: sc for sc, n in seeds}

        # 4. N-hop graph expansion across kb_edges
        collected_edges: dict[str, KBEdge] = {}
        frontier = set(selected_scores.keys())
        for _ in range(max(0, hops)):
            if not frontier:
                break
            edges = (
                db.query(KBEdge)
                .filter(
                    or_(
                        KBEdge.source_node_id.in_(frontier),
                        KBEdge.target_node_id.in_(frontier),
                    )
                )
                .all()
            )
            next_frontier: set[str] = set()
            for e in edges:
                other_id = e.target_node_id if e.source_node_id in frontier else e.source_node_id
                other = nodes_by_id.get(other_id)
                if other is None:
                    continue
                if other.status == "archived" and not include_archived:
                    continue
                if not include_sleeping and (other.status == "sleeping" or other.id in sleeping_child_ids):
                    continue
                if other.sensitivity == "secret" and not include_secrets:
                    withheld_secrets_count += 1
                    continue
                collected_edges[e.id] = e
                if other_id not in selected_scores:
                    parent_id = e.source_node_id if other_id == e.target_node_id else e.target_node_id
                    hop_score = selected_scores.get(parent_id, 0.3) * 0.72 * (
                        0.25 if other.status == "superseded" else 1.0
                    )
                    selected_scores[other_id] = hop_score
                    next_frontier.add(other_id)
            frontier = next_frontier

        # Sort final nodes by score and cap to limit + expanded neighbors
        final_ids = sorted(selected_scores.keys(), key=lambda nid: selected_scores[nid], reverse=True)
        max_total = max(limit, limit + 4 if hops > 0 else limit)
        final_ids = final_ids[:max_total]
        final_id_set = set(final_ids)

        nodes_out = []
        for nid in final_ids:
            n = nodes_by_id[nid]
            n.last_accessed_at = now
            ser = self.serialize_node(n, score=round(selected_scores[nid], 4))
            flags: list[str] = []
            if n.status == "sleeping" or n.id in sleeping_child_ids:
                flags.append("[SLEEPING PROJECT — REFERENCE]")
                ser["is_sleeping_reference"] = True
            if n.status == "tentative":
                flags.append("[TENTATIVE]")
                ser["is_tentative"] = True
            if flags:
                ser["lifecycle_flag"] = " ".join(flags)
            nodes_out.append(ser)

        edges_out = [
            self.serialize_edge(e)
            for e in collected_edges.values()
            if e.source_node_id in final_id_set and e.target_node_id in final_id_set
        ]

        return {
            "nodes": nodes_out,
            "edges": edges_out,
            "withheld_secrets_count": withheld_secrets_count,
            "vector_backend": vector_backend,
        }

    @staticmethod
    def serialize_node(node: KBNode, *, score: float | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": node.id,
            "node_type": node.node_type,
            "canonical_key": node.canonical_key,
            "title": node.title,
            "summary": node.summary,
            "attributes": _json_loads_safe(node.attributes_json, {}),
            "aliases": _json_loads_safe(node.aliases_json, []),
            "ref_table": node.ref_table,
            "ref_id": node.ref_id,
            "sensitivity": node.sensitivity,
            "importance": float(node.importance),
            "status": node.status,
            "source_client": node.source_client,
            "created_at": node.created_at.isoformat() if node.created_at else None,
            "updated_at": node.updated_at.isoformat() if node.updated_at else None,
        }
        if score is not None:
            out["score"] = score
        return out

    @staticmethod
    def serialize_edge(edge: KBEdge) -> dict[str, Any]:
        return {
            "id": edge.id,
            "source_node_id": edge.source_node_id,
            "target_node_id": edge.target_node_id,
            "relation_type": edge.relation_type,
            "weight": float(edge.weight),
            "metadata": _json_loads_safe(edge.metadata_json, {}),
            "valid_from": edge.valid_from.isoformat() if edge.valid_from else None,
            "valid_to": edge.valid_to.isoformat() if edge.valid_to else None,
        }
