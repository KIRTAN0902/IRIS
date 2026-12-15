"""Authoritative BrainGateway — Strict Ingress Noise Gate, Dedup Guard & 3-Stage Intent-Routed Retrieval.

Every read and write surface (MCP tools, IRIS chat/voice tools, `/memory` commands,
and browser capture) routes through ``BrainGateway`` so noise filtering, semantic
deduplication, lifecycle boundaries, and intent-based query routing are enforced
consistently in one place.
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.utils.datetime import utcnow
from app.mcp.bridges import _CONCEPT_PATTERNS, _TECH_PATTERNS
from app.mcp.ingestion import IngestEnvelope, IngestResult, OntologyIngestionPipeline
from app.mcp.ontology import IrisOntology, get_default_ontology
from app.mcp.organizer import (
    EmbeddingService,
    KnowledgeOrganizer,
    _build_fts_query,
    _json_loads_safe,
    _sqlite_vec_available,
    _sync_node_fts,
    _to_naive_utc,
    normalize_canonical_key,
)
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, MCPSyncCursor, ensure_kb_fts5

# ---------------------------------------------------------------------------
# Public Intent Constants
# ---------------------------------------------------------------------------

INTENT_PROJECT_BRIEF = "project_brief"
INTENT_EXACT_IDENTIFIER = "exact_identifier"
INTENT_TEMPORAL_HISTORY = "temporal_history"
INTENT_RELATIONAL_BRIDGE = "relational_bridge"
INTENT_EXECUTION_STATUS = "execution_status"
INTENT_SEMANTIC_RECALL = "semantic_recall"

ALL_INTENTS: tuple[str, ...] = (
    INTENT_PROJECT_BRIEF,
    INTENT_EXACT_IDENTIFIER,
    INTENT_TEMPORAL_HISTORY,
    INTENT_RELATIONAL_BRIDGE,
    INTENT_EXECUTION_STATUS,
    INTENT_SEMANTIC_RECALL,
)

BRIDGE_TYPES: frozenset[str] = frozenset({"tech", "concept"})
NOISE_GATED_LAYER1_TYPES: frozenset[str] = frozenset({"fact", "knowledge", "preference", "habit_pattern", "decision"})

# ---------------------------------------------------------------------------
# Stage 1 Intent Classification Patterns (Fast & Deterministic)
# ---------------------------------------------------------------------------

_TEMPORAL_HISTORY_RE = re.compile(
    r"\b(?:"
    r"what\s+did\s+we\s+use\s+before|"
    r"used\s+before|"
    r"before\s+switching|"
    r"before\s+migrating|"
    r"prior\s+to|"
    r"previously|"
    r"used\s+to\s+use|"
    r"history\s+of|"
    r"evolution\s+of|"
    r"why\s+did\s+we\s+(?:drop|switch|move|replace|stop|archive|sleep|abandon)|"
    r"when\s+did\s+we\s+(?:switch|drop|change|migrate|replace)|"
    r"changed\s+from|"
    r"replaced\s+by|"
    r"superseded|"
    r"previous\s+(?:model|version|stack|architecture|decision|engine)|"
    r"old\s+(?:model|version|stack|decision)|"
    r"past\s+state|"
    r"what\s+changed"
    r")\b",
    re.I,
)

_RELATIONAL_BRIDGE_RE = re.compile(
    r"\b(?:"
    r"share|shared|sharing|"
    r"in\s+common|"
    r"common\s+(?:tech|stack|concepts?|patterns?|tools?)|"
    r"both\s+use|"
    r"which\s+projects?\s+(?:use|apply|depend\s+on|share)|"
    r"what\s+projects?\s+(?:use|apply|depend\s+on|share)|"
    r"across\s+projects|"
    r"connected\s+to|"
    r"bridge\s+between|"
    r"overlap\s+between|"
    r"relationship\s+between|"
    r"what\s+(?:tech|technologies|concepts?|tools?|stack)\s+do\s+.+?\s+and\s+.+?\s+share"
    r")\b",
    re.I,
)

_EXECUTION_STATUS_RE = re.compile(
    r"\b(?:"
    r"handoffs?|"
    r"open\s+tasks?|"
    r"pending\s+(?:tasks?|handoffs?|items?|work)|"
    r"my\s+tasks?|"
    r"todos?|"
    r"checkpoints?|"
    r"progress\s+delta|"
    r"latest\s+progress|"
    r"sync\s+cursors?|"
    r"(?:active|open|current)\s+(?:goals?|priorities|blockers?)|"
    r"blockers?|"
    r"what(?:'s|\s+is|\s+are)\s+(?:open|pending|blocked)|"
    r"next\s+actions?|"
    r"what\s+should\s+i\s+work\s+on"
    r")\b",
    re.I,
)

_PROJECT_BRIEF_RE = re.compile(
    r"\b(?:"
    r"brief\s+me|"
    r"briefing|"
    r"provide\s+(?:the\s+)?.*?\bcontext\b|"
    r"give\s+me\s+(?:the\s+)?.*?\bcontext\b|"
    r"(?:project|workspace)\s+context|"
    r"context\s+(?:pack|for|on|of)\b|"
    r"overview|"
    r"summary\s+of|"
    r"summarize|"
    r"tell\s+me\s+about|"
    r"what\s+do\s+you\s+know\s+about|"
    r"status\s+of|"
    r"active\s+workspace|"
    r"active\s+projects"
    r")\b",
    re.I,
)

_CONCEPTUAL_HOWTO_RE = re.compile(
    r"\b(?:how\s+did|how\s+do|how\s+does|how\s+to|explain\s+how|why\s+does|pattern\s+for|strategy\s+for)\b",
    re.I,
)

# Exact identifier extractors
_LEGAL_SECTION_RE = re.compile(
    r"\b(?:BSA|IPC|CrPC|CPC|BNS|BNSS|IT\s*Act|Section|Sec\.|Article|Art\.|ISO|RFC|CVE)\s*[-]?\s*\d+(?:\([0-9a-zA-Z]+\))*[a-zA-Z]?\b",
    re.I,
)
_MODEL_OR_VERSION_RE = re.compile(
    r"\b(?:[a-zA-Z]{2,}(?:[-_][a-zA-Z0-9.]+)*[-_]\d+(?:\.\d+)*(?:[-_][a-zA-Z0-9]+)*|v\d+\.\d+(?:\.\d+)*)\b"
)
_FILE_PATH_RE = re.compile(
    r"(?:[a-zA-Z0-9_.-]+/[a-zA-Z0-9_./-]+|[a-zA-Z0-9_-]+\.(?:py|ts|tsx|js|jsx|yaml|yml|json|md|sql|db))\b"
)
_SNAKE_OR_HYPHEN_SYMBOL_RE = re.compile(
    r"\b(?:[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[a-z][a-z0-9]*-(?:vec|wal|tts|fts5|live|api|cli|db|mcp))\b",
    re.I,
)
_CAMEL_SYMBOL_RE = re.compile(r"\b[A-Z][a-z]+(?:[A-Z][a-z0-9]+)+\b")
_QUOTED_EXACT_RE = re.compile(r'"([^"]{2,80})"')

# ---------------------------------------------------------------------------
# Pre-Dedup Layer 1 Noise Gate Patterns
# ---------------------------------------------------------------------------

_FILLER_UNIT = (
    r"(?:hi|hello|hey|yo|ok|okay|k|kk|sure|thanks|thank\s+you|thx|got\s+it|sounds\s+good|"
    r"alright|all\s+right|cool|nice|great|awesome|yep|yeah|yes|no|nope|hmm+|uh+|um+|"
    r"lol|haha|bye|goodbye|good\s+morning|good\s+afternoon|good\s+evening|good\s+night|"
    r"please|noted|understood|roger|copy\s+that)"
)
_PURE_FILLER_RE = re.compile(
    rf"^\s*{_FILLER_UNIT}(?:[,\s]+{_FILLER_UNIT}){{0,2}}[.!?\s]*$",
    re.I,
)

_INTERROGATIVE_LEAD_RE = re.compile(
    r"^\s*(?:(?:yeah|hey|ok|okay|so|well|then|and|um|uh|wait|iris)[,\s]+)*"
    r"(?:what|why|how|when|where|who|which|can\s+you|could\s+you|would\s+you|will\s+you|"
    r"do\s+you|did\s+we|did\s+i|does|is\s+there|are\s+there|have\s+we|have\s+i|"
    r"tell\s+me|show\s+me|give\s+me|remind\s+me)\b",
    re.I,
)

_INTERROGATIVE_BODY_RE = re.compile(
    r"\b(?:what\s+do\s+you\s+have\s+regarding|do\s+you\s+have\s+anything|what\s+do\s+you\s+know\s+about|"
    r"can\s+you\s+tell\s+me|do\s+you\s+remember)\b",
    re.I,
)

_INTERROGATIVE_LEAD_NO_QMARK_RE = re.compile(
    r"^\s*(?:(?:yeah|hey|ok|okay|so|well|then|and|um|uh|wait|iris)[,\s]+)*"
    r"(?:"
    r"(?:what|why|how|when|where|who|which)\s+(?:do|does|did|is|are|was|were|can|could|would|will|should|have|has|had|'s|'re)\b|"
    r"(?:can|could|would|will|do|does|did|have|has)\s+(?:you|we|i|it|they|iris)\b|"
    r"(?:is|are)\s+there\b|"
    r"(?:tell|show|give|remind)\s+me\b"
    r")",
    re.I,
)

_META_COMMAND_RE = re.compile(
    r"(?:"
    r"\b(?:alright|all\s+right|okay|ok)\s+then\b.*?\b(?:you\s+can\s+|please\s+)?(?:remove|delete|drop|forget|stop|put|archive|wipe|purge|update|clear)\b|"
    r"\byou\s+can\s+(?:only\s+|just\s+|now\s+)?(?:remove|delete|forget|stop|archive|wipe|purge|update|clear)\b|"
    r"\b(?:remove|delete|forget|wipe|purge|archive)\s+(?:all\s+|the\s+|that\s+)?(?:data|info|information|outreach|memory|memories|records?|nodes?|entries|everything)\b|"
    r"\b(?:stop\s+tracking|put\s+\S+(?:\s+\S+)?\s+on\s+sleep|forget\s+about|wipe\s+all|purge\s+all|archive\s+all)\b|"
    r"\b(?:can|could|would)\s+you\s+(?:please\s+)?(?:update|edit|modify|clean|clear|remove|delete)\s+(?:your\s+)?(?:database|db|memory|brain|graph)\b"
    r")",
    re.I,
)

_VOICE_TRANSCRIPT_TAG_RE = re.compile(r"\[(?:USER|ASSISTANT|SYSTEM)\]", re.I)

_EPHEMERAL_CHATTER_RE = re.compile(
    r"(?:"
    r"\b(?:grabbing|getting|going\s+(?:for|to))\s+(?:a\s+)?(?:coffee|lunch|dinner|breakfast|snack|tea|break|walk)\b|"
    r"\b(?:be\s+right\s+back|brb|stepping\s+away|back\s+in\s+\d+)\b|"
    r"\b(?:deep\s+work|focus)\s+(?:block|session)\b.*?\b(?:until|till|at|from)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b"
    r")",
    re.I,
)

_EPHEMERAL_SCHEDULE_RE = re.compile(
    r"(?:"
    r"\b(?:has|have|in|doing|scheduled|blocked|booked)\s+(?:a\s+)?(?:deep\s+work|focus|study|coding|work|meeting|call|lunch|break)\s+(?:block|session)?\s*(?:until|till|at|from)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b|"
    r"\b(?:deep\s+work|focus\s+block|busy|free|working|meeting|blocked|unavailable)\s+(?:until|till)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|"
    r"\b(?:today|tonight|this\s+morning|this\s+afternoon|this\s+evening)\s+(?:at|until|till|from)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|"
    r"\bfor\s+the\s+next\s+\d+\s+(?:mins?|minutes?|hrs?|hours?)\b"
    r")",
    re.I,
)


def filter_layer1_noise(
    node_type: str,
    title: str,
    summary: str,
    *,
    source_type: str = "",
) -> tuple[bool, str | None]:
    """Pre-dedup Layer 1 noise gate.

    Blocks non-durable conversational noise (raw user questions, greetings/filler,
    meta-commands, raw voice transcript tags, and ephemeral single-day schedule/chatter)
    from creating Layer 1 ``fact`` / ``knowledge`` / ``preference`` / ``habit_pattern`` /
    ``decision`` nodes while allowing raw provenance to remain intact in ``kb_episodes``.
    """
    nt = (node_type or "").strip().lower()
    if nt not in NOISE_GATED_LAYER1_TYPES:
        return False, None

    combined = f"{(title or '').strip()} {(summary or '').strip()}".strip()
    primary = (summary or title or "").strip()
    if len(primary) < 4:
        return True, "too_short"

    # 1. Raw voice/chat transcript turn tags (e.g. "[USER] ... [ASSISTANT] ...")
    if _VOICE_TRANSCRIPT_TAG_RE.search(combined):
        return True, "raw_voice_transcript"

    # 2. Pure conversational filler / greetings / acknowledgments
    if _PURE_FILLER_RE.match(primary) or (title and _PURE_FILLER_RE.match(title.strip()) and primary == title.strip()):
        return True, "conversational_filler"

    # 3. Conversational meta-commands aimed at IRIS (remove/delete/stop/sleep/update DB)
    if _META_COMMAND_RE.search(combined):
        return True, "meta_command"

    # 4. Ephemeral single-day schedule blocks & transient daily chatter
    if _EPHEMERAL_SCHEDULE_RE.search(combined) or _EPHEMERAL_CHATTER_RE.search(combined):
        return True, "ephemeral_schedule_block"

    # 5. Raw user questions / interrogative chat turns (with or without trailing '?')
    if primary.endswith("?") or (title or "").strip().endswith("?"):
        if _INTERROGATIVE_LEAD_RE.search(primary) or _INTERROGATIVE_BODY_RE.search(combined):
            return True, "interrogative_question"
        # Short direct question with no declarative assertion
        if len(primary.split()) <= 16:
            return True, "interrogative_question"
    elif (
        _INTERROGATIVE_BODY_RE.search(combined)
        or _INTERROGATIVE_LEAD_NO_QMARK_RE.search(primary)
    ) and len(primary.split()) <= 20:
        return True, "interrogative_question"

    # 6. Scraped browser/chat UI chrome & ephemeral voice session confirmations
    low_combined = combined.lower()
    if re.search(
        r"\b(?:hands[- ]?free mode (?:is )?(?:activated|enabled|on|off)|"
        r"voice mode (?:is )?(?:enabled|activated|on|off)|"
        r"microphone (?:is )?(?:muted|unmuted|on|off)|"
        r"ready to help|how can i help you today)\b",
        low_combined,
    ):
        return True, "ui_chrome_noise"
    if re.match(r"^(?:you|gemini|chatgpt|claude)\s+said\b[:\s]*$", primary, re.IGNORECASE):
        return True, "ui_chrome_noise"

    return False, None


# ---------------------------------------------------------------------------
# Result Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class IntentClassification:
    intent: str
    resolved_hubs: list[dict[str, Any]] = field(default_factory=list)
    extracted_identifiers: list[str] = field(default_factory=list)
    cues: list[str] = field(default_factory=list)


@dataclass
class GatewayQueryResult:
    intent: str
    resolved_hubs: list[dict[str, Any]] = field(default_factory=list)
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    history_entries: list[dict[str, Any]] = field(default_factory=list)
    withheld_secrets_count: int = 0
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "resolved_hubs": self.resolved_hubs,
            "nodes": self.nodes,
            "edges": self.edges,
            "history_entries": self.history_entries,
            "withheld_secrets_count": self.withheld_secrets_count,
            "vector_backend": self.diagnostics.get("vector_backend", "none"),
            "diagnostics": self.diagnostics,
        }


# ---------------------------------------------------------------------------
# Stage 1 — Fast Deterministic Intent & Entity Classifier
# ---------------------------------------------------------------------------

def _hub_matches_text(node: KBNode, haystack_lower: str) -> bool:
    slug = (node.canonical_key or "").split(":", 1)[-1].lower()
    aliases = _json_loads_safe(node.aliases_json, [])
    title_low = (node.title or "").lower()
    terms = [slug, title_low, *(str(a).lower() for a in aliases if a)]
    if "&" in title_low:
        terms.append(re.sub(r"\s*&\s*", " and ", title_low))
    if "-" in slug:
        terms.append(slug.replace("-", " "))
        terms.append(slug.replace("-", ""))
        terms.append(slug.replace("-", " and "))
    norm_haystack = re.sub(r"\s*&\s*", " and ", haystack_lower)
    for term in dict.fromkeys(t.strip() for t in terms if t and len(t.strip()) >= 2):
        # Avoid matching generic stopwords like "general"
        if term in ("general", "global", "default", "misc", "all"):
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack_lower) or re.search(
            rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", norm_haystack
        ):
            return True
    return False


def _extract_identifiers(query: str) -> list[str]:
    q = (query or "").strip()
    if not q:
        return []
    found: list[str] = []
    for pat in (
        _QUOTED_EXACT_RE,
        _LEGAL_SECTION_RE,
        _FILE_PATH_RE,
        _MODEL_OR_VERSION_RE,
        _SNAKE_OR_HYPHEN_SYMBOL_RE,
        _CAMEL_SYMBOL_RE,
    ):
        for m in pat.finditer(q):
            val = (m.group(1) if m.lastindex else m.group(0)).strip()
            if val and val not in found:
                found.append(val)
    return found


def classify_query_intent(
    db: Session,
    query: str,
    *,
    project_key: str | None = None,
    explicit_intent: str | None = None,
) -> IntentClassification:
    """Stage 1: Fast deterministic intent + entity hub classifier (6 strict intents)."""
    q = (query or "").strip()
    q_low = q.lower()

    # Resolve mentioned project / domain / tech / concept hubs from live non-archived graph
    hub_nodes = (
        db.query(KBNode)
        .filter(
            KBNode.node_type.in_(("project", "domain", "tech", "concept")),
            KBNode.status.notin_(("archived", "superseded")),
        )
        .all()
    )
    resolved_map: dict[str, dict[str, Any]] = {}

    if project_key and project_key.strip() and project_key.strip().lower() not in ("global", "general", "*"):
        norm_p = normalize_canonical_key("project", project_key)
        norm_d = normalize_canonical_key("domain", project_key)
        for h in hub_nodes:
            if h.canonical_key in (norm_p, norm_d, project_key.strip().lower()):
                resolved_map[h.id] = {
                    "id": h.id,
                    "canonical_key": h.canonical_key,
                    "node_type": h.node_type,
                    "title": h.title,
                    "status": h.status,
                    "explicit": True,
                }
                break

    if q_low:
        for h in hub_nodes:
            if h.id in resolved_map:
                continue
            if _hub_matches_text(h, q_low):
                resolved_map[h.id] = {
                    "id": h.id,
                    "canonical_key": h.canonical_key,
                    "node_type": h.node_type,
                    "title": h.title,
                    "status": h.status,
                    "explicit": False,
                }

    resolved_hubs = list(resolved_map.values())
    project_hubs = [h for h in resolved_hubs if h["node_type"] in ("project", "domain")]
    bridge_hubs = [h for h in resolved_hubs if h["node_type"] in BRIDGE_TYPES]
    identifiers = _extract_identifiers(q)
    cues: list[str] = []

    if explicit_intent and explicit_intent in ALL_INTENTS:
        return IntentClassification(
            intent=explicit_intent,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=[f"explicit:{explicit_intent}"],
        )

    # 1. temporal_history (checked before exact_identifier so "before gemini-4" routes here)
    m_temp = _TEMPORAL_HISTORY_RE.search(q)
    if m_temp:
        cues.append(f"temporal:{m_temp.group(0).lower()}")
        return IntentClassification(
            intent=INTENT_TEMPORAL_HISTORY,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=cues,
        )

    # 2. relational_bridge (cross-project shared tech/concepts or "which projects use X")
    m_rel = _RELATIONAL_BRIDGE_RE.search(q)
    if m_rel:
        cues.append(f"relational:{m_rel.group(0).lower()}")
        return IntentClassification(
            intent=INTENT_RELATIONAL_BRIDGE,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=cues,
        )

    # 3. execution_status (Layer 2 tasks, goals, checkpoints, handoffs, blockers, cursors)
    m_exec = _EXECUTION_STATUS_RE.search(q)
    if m_exec:
        cues.append(f"execution:{m_exec.group(0).lower()}")
        return IntentClassification(
            intent=INTENT_EXECUTION_STATUS,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=cues,
        )

    # 4. exact_identifier (version strings, model IDs, legal sections, file paths, exact symbols)
    if identifiers and not _CONCEPTUAL_HOWTO_RE.search(q):
        cues.append(f"identifier:{identifiers[0]}")
        return IntentClassification(
            intent=INTENT_EXACT_IDENTIFIER,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=cues,
        )

    # 5. project_brief (explicit brief/context request or bare project hub query)
    m_brief = _PROJECT_BRIEF_RE.search(q)
    if m_brief:
        cues.append(f"brief:{m_brief.group(0).lower()}")
        return IntentClassification(
            intent=INTENT_PROJECT_BRIEF,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=cues,
        )

    if project_hubs and not _CONCEPTUAL_HOWTO_RE.search(q):
        # Empty query with project_key, or short direct project lookup (<= 4 words)
        words = re.findall(r"[a-zA-Z0-9_]+", q)
        if not words or (len(words) <= 4 and not bridge_hubs):
            cues.append("brief:project_hub_direct")
            return IntentClassification(
                intent=INTENT_PROJECT_BRIEF,
                resolved_hubs=resolved_hubs,
                extracted_identifiers=identifiers,
                cues=cues,
            )

    if not q and not project_hubs:
        cues.append("brief:empty_global")
        return IntentClassification(
            intent=INTENT_PROJECT_BRIEF,
            resolved_hubs=resolved_hubs,
            extracted_identifiers=identifiers,
            cues=cues,
        )

    # 6. semantic_recall (open-ended conceptual / how-to recall)
    cues.append("semantic:default")
    return IntentClassification(
        intent=INTENT_SEMANTIC_RECALL,
        resolved_hubs=resolved_hubs,
        extracted_identifiers=identifiers,
        cues=cues,
    )


# ---------------------------------------------------------------------------
# Authoritative BrainGateway
# ---------------------------------------------------------------------------

class BrainGateway:
    """Single authoritative read/write gateway for IRIS Brain."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        policy: ContextPolicyEngine | None = None,
        pipeline: OntologyIngestionPipeline | None = None,
        ontology: IrisOntology | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )
        self.policy = policy or ContextPolicyEngine()
        self.ontology = ontology or get_default_ontology()
        self.pipeline = pipeline or OntologyIngestionPipeline(
            organizer=self.organizer,
            ontology=self.ontology,
            policy=self.policy,
        )

    # ------------------------------------------------------------------
    # WRITE SIDE — Strict Noise Gate, Bridge Dedup Guard & Curation
    # ------------------------------------------------------------------

    def find_global_bridge_match(
        self,
        db: Session,
        node_type: str,
        title: str,
        summary: str = "",
        *,
        similarity_threshold: float = 0.92,
    ) -> KBNode | None:
        """Enforce global canonical + semantic dedup for shared ``tech`` and ``concept`` bridges."""
        nt = (node_type or "").strip().lower()
        if nt not in BRIDGE_TYPES:
            return None

        text_probe = f"{title} {summary}".strip()
        patterns = _TECH_PATTERNS if nt == "tech" else _CONCEPT_PATTERNS

        # 1. Canonical bridge registry match (e.g. "sqlite vec" -> "tech:sqlite-vec", "FastAPI" -> "tech:fastapi")
        for ckey, _disp, pat in patterns:
            if pat.search(title or "") or pat.search(text_probe):
                existing = (
                    db.query(KBNode)
                    .filter(
                        KBNode.canonical_key == ckey,
                        KBNode.status.notin_(("archived", "superseded")),
                    )
                    .first()
                )
                if existing is not None:
                    return existing

        # 2. Direct normalized canonical_key / alias match globally across active bridge nodes
        norm_key = normalize_canonical_key(nt, title)
        active_bridges = (
            db.query(KBNode)
            .filter(
                KBNode.node_type == nt,
                KBNode.status.notin_(("archived", "superseded")),
            )
            .all()
        )
        for node in active_bridges:
            if node.canonical_key == norm_key or normalize_canonical_key(nt, node.title) == norm_key:
                return node
            aliases = _json_loads_safe(node.aliases_json, [])
            if any(normalize_canonical_key(nt, str(a)) == norm_key for a in aliases if a):
                return node

        # 3. Global semantic cosine dedup across active bridge nodes of the same type.
        # Strip generic "tech "/"concept " prefixes and require >= 0.92 cosine + token overlap
        # so distinct technologies (e.g. React vs TypeScript) never falsely collide.
        if not active_bridges:
            return None

        cand_tokens = {t for t in re.findall(r"[a-z0-9]{2,}", (title or "").lower())}
        cand_blob = self.organizer.embeddings.embed_text((title or "").strip())
        q_vec = np.frombuffer(cand_blob, dtype=np.float32)
        q_norm = float(np.linalg.norm(q_vec))
        if q_norm <= 0:
            return None

        best_node: KBNode | None = None
        best_sim = 0.0
        for node in active_bridges:
            node_aliases = _json_loads_safe(node.aliases_json, [])
            node_tokens = {
                t
                for t in re.findall(
                    r"[a-z0-9]{2,}",
                    f"{node.title or ''} {' '.join(str(a) for a in node_aliases)}".lower(),
                )
            }
            if cand_tokens and node_tokens and not (cand_tokens & node_tokens):
                continue
            if node.embedding_blob and node.embedding_dim == self.organizer.embeddings.dim:
                n_vec = np.frombuffer(node.embedding_blob, dtype=np.float32)
                n_norm = float(np.linalg.norm(n_vec))
                if n_norm > 0:
                    sim = float(np.dot(q_vec, n_vec) / (q_norm * n_norm))
                    if sim > best_sim:
                        best_sim = sim
                        best_node = node
        if best_node is not None and best_sim >= similarity_threshold:
            return best_node
        return None

    def ingest(self, db: Session, envelope: IngestEnvelope) -> IngestResult:
        """Route ingestion through pre-dedup noise gate, bridge dedup guard, and OntologyIngestionPipeline."""
        return self.pipeline.ingest(db, envelope)

    def curate(
        self,
        db: Session,
        *,
        node_id_or_key: str,
        action: str,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        target_merge_id: str | None = None,
        reason: str | None = None,
        source_client: str = "iris_chat",
    ) -> dict[str, Any]:
        """Authoritative curation entrypoint with atomic embedding + FTS5 updates."""
        return self.organizer.curate_node(
            db,
            node_id_or_key=node_id_or_key,
            action=action,
            title=title,
            summary=summary,
            status=status,
            target_merge_id=target_merge_id,
            reason=reason,
            source_client=source_client,
        )

    def resolve_target(
        self,
        db: Session,
        ref: str,
        *,
        include_archived: bool = False,
        include_sleeping: bool = True,
    ) -> tuple[KBNode | None, list[dict[str, Any]]]:
        """Resolve a node by UUID, canonical_key, project alias, exact title, or gateway query."""
        clean = (ref or "").strip()
        if not clean:
            return None, []

        # 1. Exact ID or canonical_key
        exact = db.query(KBNode).filter(or_(KBNode.id == clean, KBNode.canonical_key == clean)).first()
        if exact is None:
            exact = db.query(KBNode).filter(KBNode.canonical_key == clean.lower()).first()
        if exact is not None:
            return exact, []

        # 2. Normalized project canonical key (e.g., "NEXUS" -> "project:nexus")
        proj_key = normalize_canonical_key("project", clean)
        q_proj = db.query(KBNode).filter(KBNode.canonical_key == proj_key)
        if not include_archived:
            q_proj = q_proj.filter(KBNode.status != "archived")
        proj_exact = q_proj.first()
        if proj_exact is not None:
            return proj_exact, []

        # 3. Exact case-insensitive title match among non-archived nodes
        low = clean.lower()
        q_active = db.query(KBNode).filter(KBNode.status != "superseded")
        if not include_archived:
            q_active = q_active.filter(KBNode.status != "archived")
        active_nodes = q_active.all()
        title_exact = [n for n in active_nodes if (n.title or "").strip().lower() == low]
        if len(title_exact) == 1:
            return title_exact[0], []

        # 4. Substring title match (prefer project hubs if uniquely matched)
        sub_matches = [
            n
            for n in active_nodes
            if low in (n.title or "").lower() or low in (n.canonical_key or "").lower()
        ]
        if len(sub_matches) == 1:
            return sub_matches[0], []
        if len(sub_matches) > 1:
            proj_subs = [n for n in sub_matches if n.node_type == "project"]
            if len(proj_subs) == 1:
                return proj_subs[0], []

        # 5. Gateway semantic_recall fallback (across all layers)
        res = self.query(
            db,
            clean,
            limit=5,
            hops=0,
            include_secrets=False,
            include_archived=include_archived,
            include_sleeping=include_sleeping,
            layer_scope="all",
            explicit_intent=INTENT_SEMANTIC_RECALL,
        )
        hits = [n for n in res.nodes if n.get("node_type") != "self"]
        if not hits:
            return None, []
        if len(hits) == 1 or (
            len(hits) >= 2 and float(hits[0].get("score", 0)) - float(hits[1].get("score", 0)) >= 0.004
        ):
            resolved = db.query(KBNode).filter(KBNode.id == hits[0]["id"]).first()
            if resolved is not None:
                return resolved, []

        ambiguous = [
            {
                "id": h["id"],
                "canonical_key": h["canonical_key"],
                "node_type": h["node_type"],
                "title": h["title"],
                "status": h["status"],
            }
            for h in hits[:5]
        ]
        return None, ambiguous

    # ------------------------------------------------------------------
    # READ SIDE — 3-Stage Intent-Based Query Pipeline
    # ------------------------------------------------------------------

    def query(
        self,
        db: Session,
        query: str,
        *,
        project_key: str | None = None,
        limit: int = 8,
        hops: int = 1,
        include_secrets: bool = False,
        include_archived: bool = False,
        include_sleeping: bool | None = None,
        layer_scope: str | None = None,
        explicit_intent: str | None = None,
        screen_safe: bool = True,
    ) -> GatewayQueryResult:
        """Execute the 3-stage intent-routed knowledge query pipeline."""
        t0 = time.perf_counter()

        # ---- Stage 1: Deterministic Intent & Entity Hub Classification ----
        cls = classify_query_intent(
            db,
            query,
            project_key=project_key,
            explicit_intent=explicit_intent,
        )
        intent = cls.intent
        resolved_hubs = cls.resolved_hubs
        targeted_project_ids = {h["id"] for h in resolved_hubs if h["node_type"] in ("project", "domain")}
        targeted_sleeping_ids = {
            h["id"] for h in resolved_hubs if h["node_type"] in ("project", "domain") and h["status"] == "sleeping"
        }

        # ---- Stage 2: Pre-Rank Lifecycle & Layer Scope Filter (SQL-first) ----
        layer1_types = self.ontology.get_classes_by_layer("knowledge")
        layer2_types = self.ontology.get_classes_by_layer("execution")

        if layer_scope == "all":
            allowed_types = layer1_types | layer2_types
            effective_layer_scope = "all"
        elif layer_scope == "layer2" or (layer_scope is None and intent == INTENT_EXECUTION_STATUS):
            allowed_types = layer2_types
            effective_layer_scope = "layer2"
        else:
            allowed_types = layer1_types
            effective_layer_scope = "layer1"

        # Smart sleeping inclusion policy
        if include_sleeping is not None:
            allow_sleeping_global = include_sleeping
        elif intent == INTENT_PROJECT_BRIEF:
            # Global active briefings omit sleeping projects; targeted sleeping brief auto-includes them
            allow_sleeping_global = bool(targeted_sleeping_ids)
        elif intent == INTENT_EXECUTION_STATUS:
            allow_sleeping_global = bool(targeted_sleeping_ids)
        else:
            # semantic_recall, temporal_history, exact_identifier, relational_bridge auto-include with tags
            allow_sleeping_global = True

        # Pre-compute sleeping projects/domains and their recursive containment descendants
        sleeping_projects = (
            db.query(KBNode)
            .filter(KBNode.node_type.in_(("project", "domain")), KBNode.status == "sleeping")
            .all()
        )
        sleeping_project_ids = {p.id for p in sleeping_projects}
        sleeping_child_ids: set[str] = set()
        if sleeping_project_ids:
            from app.mcp.librarian import LibrarianOrchestrator

            _lib_sleep = LibrarianOrchestrator(organizer=self.organizer)
            for sp_id in sleeping_project_ids:
                sub = _lib_sleep.collect_recursive_subtree(
                    db,
                    sp_id,
                    max_depth=5,
                    allow_sleeping=True,
                    include_secrets=True,
                )
                for sn, _d in sub["nodes"]:
                    if sn.id not in sleeping_project_ids and sn.node_type not in ("self", "project", "domain"):
                        sleeping_child_ids.add(sn.id)

        sleeping_omitted: list[str] = []
        if not allow_sleeping_global:
            sleeping_omitted = sorted(p.canonical_key for p in sleeping_projects)

        # Build SQL-filtered candidate pool BEFORE any scoring
        base_q = db.query(KBNode).filter(KBNode.node_type.in_(allowed_types))
        if not include_archived:
            base_q = base_q.filter(KBNode.status != "archived")
        raw_candidates = base_q.all()

        # Filter out sleeping (when disallowed) and secrets (when disallowed)
        withheld_secrets = 0
        candidates: list[KBNode] = []
        secret_candidates: list[KBNode] = []

        for n in raw_candidates:
            is_sleeping_node = n.status == "sleeping" or (
                n.id in sleeping_child_ids and n.node_type not in ("self", "project")
            )
            if is_sleeping_node and not allow_sleeping_global:
                continue
            if n.sensitivity == "secret" and not include_secrets:
                secret_candidates.append(n)
                continue
            candidates.append(n)

        candidates_by_id = {n.id: n for n in candidates}

        # Check withheld secrets relevance cleanly
        if secret_candidates:
            q_terms = {t.lower() for t in re.findall(r"[a-z0-9]{3,}", query or "")}
            for sn in secret_candidates:
                hay = f"{sn.title} {sn.summary or ''} {sn.canonical_key}".lower()
                if (q_terms and any(t in hay for t in q_terms)) or (
                    targeted_project_ids and self._is_connected_to_any(db, sn.id, targeted_project_ids)
                ):
                    withheld_secrets += 1

        # ---- Stage 3: Intent-Specific Execution Strategy ----
        history_entries: list[dict[str, Any]] = []
        edges_out: list[dict[str, Any]] = []
        selected_pairs: list[tuple[KBNode, float]] = []
        strategy_used = ""
        vector_backend = "none"
        extra_diag: dict[str, Any] = {}

        if intent == INTENT_PROJECT_BRIEF:
            strategy_used = "project_brief_hub_lookup"
            selected_pairs, edges_out, shelf_groups, hierarchy_brief = self._exec_project_brief(
                db,
                candidates_by_id=candidates_by_id,
                targeted_project_ids=targeted_project_ids,
                allow_sleeping=allow_sleeping_global,
                include_secrets=include_secrets,
                limit=limit,
            )
            if shelf_groups:
                extra_diag["shelf_groups"] = shelf_groups
            if hierarchy_brief:
                safe_brief, _ = self.policy.scrub_outbound_payload(hierarchy_brief) if (screen_safe and not include_secrets) else (hierarchy_brief, 0)
                extra_diag["hierarchy_brief"] = str(safe_brief)

        elif intent == INTENT_EXACT_IDENTIFIER:
            strategy_used = "fts5_exact_identifier"
            selected_pairs, edges_out, manifest_matches = self._exec_exact_identifier(
                db,
                query=query,
                identifiers=cls.extracted_identifiers,
                candidates_by_id=candidates_by_id,
                targeted_hub_ids={h["id"] for h in resolved_hubs},
                limit=limit,
            )
            if manifest_matches:
                extra_diag["manifest_matches"] = manifest_matches
            if not selected_pairs:
                strategy_used = "fts5_exact_identifier_fallback_rrf"
                selected_pairs, edges_out, vector_backend = self._exec_semantic_recall_rrf(
                    db,
                    query=query,
                    candidates=candidates,
                    candidates_by_id=candidates_by_id,
                    targeted_hub_ids={h["id"] for h in resolved_hubs},
                    limit=limit,
                    hops=hops,
                )

        elif intent == INTENT_TEMPORAL_HISTORY:
            strategy_used = "temporal_history_projection"
            selected_pairs, edges_out, history_entries, vector_backend = self._exec_temporal_history(
                db,
                query=query,
                candidates=candidates,
                candidates_by_id=candidates_by_id,
                targeted_hub_ids={h["id"] for h in resolved_hubs},
                limit=limit,
            )

        elif intent == INTENT_RELATIONAL_BRIDGE:
            strategy_used = "relational_bridge_traversal"
            selected_pairs, edges_out = self._exec_relational_bridge(
                db,
                candidates_by_id=candidates_by_id,
                resolved_hubs=resolved_hubs,
                limit=limit,
            )

        elif intent == INTENT_EXECUTION_STATUS:
            strategy_used = "execution_layer2_status"
            selected_pairs, edges_out, cursors = self._exec_execution_status(
                db,
                candidates=candidates,
                candidates_by_id=candidates_by_id,
                targeted_project_ids=targeted_project_ids,
                limit=limit,
            )
            extra_diag["sync_cursors"] = cursors

        else:
            strategy_used = "rrf_hybrid_semantic_recall"
            selected_pairs, edges_out, vector_backend = self._exec_semantic_recall_rrf(
                db,
                query=query,
                candidates=candidates,
                candidates_by_id=candidates_by_id,
                targeted_hub_ids={h["id"] for h in resolved_hubs},
                limit=limit,
                hops=hops,
            )

        # Project compact, screen-safe serialized nodes with lifecycle flags
        now = utcnow()
        nodes_out: list[dict[str, Any]] = []
        for node, score in selected_pairs:
            node.last_accessed_at = now
            ser = self.organizer.serialize_node(node, score=round(float(score), 4))
            flags: list[str] = []
            if node.status == "sleeping" or (
                node.id in sleeping_child_ids and node.node_type not in ("self", "project")
            ):
                flags.append("[SLEEPING PROJECT — REFERENCE]")
                ser["is_sleeping_reference"] = True
            if node.status == "tentative":
                flags.append("[TENTATIVE]")
                ser["is_tentative"] = True
            if flags:
                ser["lifecycle_flag"] = " ".join(flags)

            if screen_safe and not include_secrets:
                scrubbed_summary, _ = self.policy.scrub_outbound_payload(ser.get("summary") or "")
                ser["summary"] = str(scrubbed_summary)
            nodes_out.append(ser)

        # Record usage salience touches safely (fails silently on read-only DBs)
        if selected_pairs:
            from app.mcp.salience import record_recalls

            record_recalls(db, [node.id for node, _ in selected_pairs], now=now)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        try:
            from app.services.telemetry import default_telemetry_service

            default_telemetry_service.record_event(
                db,
                event_type="gateway_query",
                name=intent,
                latency_ms=latency_ms,
                success=True,
                meta={
                    "intent": intent,
                    "nodes_returned": len(nodes_out),
                    "withheld_secrets": withheld_secrets,
                    "vector_backend": vector_backend,
                },
            )
        except Exception:
            pass
        diagnostics: dict[str, Any] = {
            "strategy_used": strategy_used,
            "latency_ms": latency_ms,
            "sleeping_omitted": sleeping_omitted,
            "vector_backend": vector_backend,
            "layer_scope": effective_layer_scope,
            "cues": cls.cues,
            **extra_diag,
        }

        return GatewayQueryResult(
            intent=intent,
            resolved_hubs=resolved_hubs,
            nodes=nodes_out,
            edges=edges_out,
            history_entries=history_entries,
            withheld_secrets_count=withheld_secrets,
            diagnostics=diagnostics,
        )

    # ------------------------------------------------------------------
    # Stage 3 Strategy Implementations
    # ------------------------------------------------------------------

    @staticmethod
    def _is_connected_to_any(db: Session, node_id: str, hub_ids: set[str]) -> bool:
        if not hub_ids:
            return False
        return (
            db.query(KBEdge.id)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(
                    (KBEdge.source_node_id == node_id) & KBEdge.target_node_id.in_(hub_ids),
                    (KBEdge.target_node_id == node_id) & KBEdge.source_node_id.in_(hub_ids),
                ),
            )
            .first()
            is not None
        )

    def _exec_project_brief(
        self,
        db: Session,
        *,
        candidates_by_id: dict[str, KBNode],
        targeted_project_ids: set[str],
        allow_sleeping: bool = False,
        include_secrets: bool = False,
        limit: int = 8,
    ) -> tuple[list[tuple[KBNode, float]], list[dict[str, Any]], list[dict[str, Any]], str]:
        """Multi-hop recursive containment traversal (up to depth 5) for project & domain hubs."""
        from app.mcp.librarian import LibrarianOrchestrator

        selected: dict[str, float] = {}
        edges_collected: list[KBEdge] = []
        all_shelf_groups: list[dict[str, Any]] = []
        brief_lines: list[str] = []

        if targeted_project_ids:
            librarian = LibrarianOrchestrator(organizer=self.organizer)
            type_weight = {
                "project": 1.00,
                "domain": 1.00,
                "feature": 0.94,
                "pillar": 0.94,
                "topic": 0.91,
                "decision": 0.90,
                "knowledge": 0.86,
                "fact": 0.82,
                "tech": 0.78,
                "concept": 0.76,
                "preference": 0.72,
                "person": 0.68,
            }
            for pid in targeted_project_ids:
                if pid not in candidates_by_id:
                    continue
                selected[pid] = 1.0
                sub = librarian.collect_recursive_subtree(
                    db,
                    pid,
                    max_depth=5,
                    allow_sleeping=allow_sleeping,
                    include_secrets=include_secrets,
                )
                for node, rel_depth in sub["nodes"]:
                    if node.id not in candidates_by_id or node.node_type == "self" or node.status == "superseded":
                        continue
                    base = type_weight.get(node.node_type, 0.70)
                    # Slight gentle decay with depth so top shelves & direct specs rank cleanly
                    score = max(0.35, base - 0.02 * rel_depth) + 0.04 * float(node.importance)
                    if node.id not in selected or score > selected[node.id]:
                        selected[node.id] = score
                edges_collected.extend(sub["edges"])
                for grp in sub["shelf_groups"]:
                    all_shelf_groups.append(grp)
                    parts: list[str] = []
                    if grp.get("tech"):
                        parts.append("tech: " + ", ".join(t["title"] for t in grp["tech"][:6]))
                    if grp.get("concepts"):
                        parts.append("concepts: " + ", ".join(c["title"] for c in grp["concepts"][:4]))
                    if grp.get("items"):
                        parts.append("; ".join(it["title"] for it in grp["items"][:5]))
                    if parts:
                        brief_lines.append(f"{grp['path_label']}: [{' | '.join(parts)}]")
        else:
            # Global active briefing: active projects/domains + active Layer 1 decisions/facts
            for n in candidates_by_id.values():
                if n.status == "superseded" or n.node_type == "self":
                    continue
                if n.node_type in ("project", "domain"):
                    selected[n.id] = 0.95 + 0.04 * float(n.importance)
                elif n.node_type in ("feature", "pillar"):
                    selected[n.id] = 0.88 + 0.03 * float(n.importance)
                elif n.node_type == "decision":
                    selected[n.id] = 0.85 + 0.04 * float(n.importance)
                elif n.node_type in ("knowledge", "fact", "tech", "concept", "topic"):
                    selected[n.id] = 0.70 + 0.05 * float(n.importance)

        ranked_ids = sorted(selected.keys(), key=lambda nid: selected[nid], reverse=True)[: max(1, limit)]
        ranked_set = set(ranked_ids)
        pairs = [(candidates_by_id[nid], selected[nid]) for nid in ranked_ids]
        seen_eids: set[str] = set()
        edges_out: list[dict[str, Any]] = []
        for e in edges_collected:
            if e.id not in seen_eids and e.source_node_id in ranked_set and e.target_node_id in ranked_set:
                seen_eids.add(e.id)
                edges_out.append(self.organizer.serialize_edge(e))
        return pairs, edges_out, all_shelf_groups[:20], "\n".join(brief_lines[:20])

    def _exec_exact_identifier(
        self,
        db: Session,
        *,
        query: str,
        identifiers: list[str],
        candidates_by_id: dict[str, KBNode],
        targeted_hub_ids: set[str],
        limit: int,
    ) -> tuple[list[tuple[KBNode, float]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Sanitized FTS5 BM25 exact/prefix match + codebase_scan manifest lookup boosted by hub match."""
        scores: dict[str, float] = {}
        manifest_matches: list[dict[str, Any]] = []
        bind = db.get_bind()

        # Build sanitized FTS5 query with exact quoted tokens + prefix matching
        raw_tokens = re.findall(r"[a-zA-Z0-9_]+", query or "")
        fts_parts: list[str] = []
        for ident in identifiers[:6]:
            clean_ident = ident.replace('"', "").strip()
            if clean_ident:
                fts_parts.append(f'"{clean_ident}"')
        for tok in raw_tokens[:10]:
            if len(tok) >= 2:
                clean_tok = tok.replace('"', "")
                fts_parts.append(f'"{clean_tok}"*')
        fts_q = " OR ".join(dict.fromkeys(fts_parts))

        if bind is not None and bind.dialect.name == "sqlite" and fts_q:
            try:
                ensure_kb_fts5(db.connection())
                rows = db.execute(
                    text(
                        "SELECT node_id, bm25(kb_nodes_fts) AS rank "
                        "FROM kb_nodes_fts WHERE kb_nodes_fts MATCH :q "
                        "ORDER BY rank LIMIT 50"
                    ),
                    {"q": fts_q},
                ).fetchall()
                for idx, (nid, _rank) in enumerate(rows):
                    nid_str = str(nid)
                    if nid_str not in candidates_by_id:
                        continue
                    scores[nid_str] = max(scores.get(nid_str, 0.0), 1.0 / (1.0 + idx * 0.15))
            except Exception:
                pass

        # Exact case-insensitive substring check for extracted identifiers (catches punctuation like BSA 63(4)(c))
        ident_lows = [i.lower() for i in identifiers if i]
        q_low = (query or "").strip().lower()
        for nid, node in candidates_by_id.items():
            aliases = _json_loads_safe(node.aliases_json, [])
            hay = f"{node.canonical_key} {node.title} {node.summary or ''} {' '.join(str(a) for a in aliases)}".lower()
            exact_hits = sum(1 for il in ident_lows if il in hay)
            if exact_hits > 0:
                scores[nid] = scores.get(nid, 0.0) + 0.65 * exact_hits
            elif q_low and len(q_low) >= 3 and q_low in hay:
                scores[nid] = scores.get(nid, 0.0) + 0.65

        # Also resolve exact file paths & symbols against latest codebase_scan manifest per project
        proj_by_key = {
            n.canonical_key: n
            for n in candidates_by_id.values()
            if n.node_type == "project"
        }
        if proj_by_key and (ident_lows or len(q_low) >= 3):
            scan_eps = (
                db.query(KBEpisode)
                .filter(
                    KBEpisode.source_type == "codebase_scan",
                    KBEpisode.project_key.in_(list(proj_by_key.keys())),
                )
                .order_by(KBEpisode.id.desc())
                .all()
            )
            seen_projects: set[str] = set()
            probes = ident_lows or [q_low]
            for ep in scan_eps:
                pkey = ep.project_key or ""
                if not pkey or pkey in seen_projects:
                    continue
                seen_projects.add(pkey)
                meta = _json_loads_safe(ep.structured_json, {})
                entries = meta.get("manifest_entries") or []
                for entry in entries:
                    fpath = str(entry.get("file") or "")
                    syms = [str(s) for s in (entry.get("symbols") or [])]
                    hay = f"{fpath} {' '.join(syms)}".lower()
                    if any(p in hay for p in probes):
                        manifest_matches.append({
                            "project_key": pkey,
                            "file": fpath,
                            "symbols": syms[:10],
                        })
                        pnode = proj_by_key[pkey]
                        scores[pnode.id] = max(scores.get(pnode.id, 0.0), 0.85)
                        if len(manifest_matches) >= 10:
                            break

        if not scores:
            return [], [], []

        # Boost by hub match & penalize superseded
        hub_neighbors = self._collect_hub_neighbor_ids(db, targeted_hub_ids)
        for nid in list(scores.keys()):
            node = candidates_by_id[nid]
            if nid in targeted_hub_ids or nid in hub_neighbors:
                scores[nid] += 0.20
            if node.status == "superseded":
                scores[nid] *= 0.35

        ranked_ids = sorted(scores.keys(), key=lambda nid: scores[nid], reverse=True)[: max(1, limit)]
        return [(candidates_by_id[nid], scores[nid]) for nid in ranked_ids], [], manifest_matches

    def _exec_temporal_history(
        self,
        db: Session,
        *,
        query: str,
        candidates: list[KBNode],
        candidates_by_id: dict[str, KBNode],
        targeted_hub_ids: set[str],
        limit: int,
    ) -> tuple[list[tuple[KBNode, float]], list[dict[str, Any]], list[dict[str, Any]], str]:
        """Resolve matching nodes and explicitly project attributes_json.history chronologically."""
        # Start with RRF semantic + lexical recall (including history terms indexed in FTS5 aliases)
        base_pairs, edges_out, vector_backend = self._exec_semantic_recall_rrf(
            db,
            query=query,
            candidates=candidates,
            candidates_by_id=candidates_by_id,
            targeted_hub_ids=targeted_hub_ids,
            limit=max(limit, 8),
            hops=1,
        )

        # Also boost any candidate whose attributes_json.history explicitly matches query tokens
        q_tokens = {
            t.lower()
            for t in re.findall(r"[a-z0-9._-]{3,}", query or "")
            if t.lower() not in {"what", "did", "use", "before", "why", "drop", "switch", "from", "the", "was", "were", "history"}
        }
        score_map: dict[str, float] = {n.id: sc for n, sc in base_pairs}

        for n in candidates:
            attrs = _json_loads_safe(n.attributes_json, {})
            hist = attrs.get("history") or []
            if not isinstance(hist, list) or not hist:
                continue
            hist_blob = " ".join(
                f"{h.get('previous_title', '')} {h.get('previous_summary', '')} {h.get('reason', '')}"
                for h in hist
                if isinstance(h, dict)
            ).lower()
            full_blob = f"{n.title} {n.summary or ''} {n.canonical_key} {hist_blob}".lower()
            if q_tokens and any(tok in full_blob for tok in q_tokens):
                # Strongly prioritize nodes that actually carry temporal history matching the query
                score_map[n.id] = max(score_map.get(n.id, 0.0), 0.03) + 0.05

        ranked_ids = sorted(score_map.keys(), key=lambda nid: score_map[nid], reverse=True)[: max(1, limit)]
        final_pairs = [(candidates_by_id[nid], score_map[nid]) for nid in ranked_ids if nid in candidates_by_id]

        # Project attributes_json.history chronologically alongside current truth
        history_entries: list[dict[str, Any]] = []
        for node, _sc in final_pairs:
            attrs = _json_loads_safe(node.attributes_json, {})
            hist = attrs.get("history") or []
            if isinstance(hist, list):
                for h in hist:
                    if not isinstance(h, dict):
                        continue
                    history_entries.append(
                        {
                            "node_id": node.id,
                            "canonical_key": node.canonical_key,
                            "current_title": node.title,
                            "current_summary": node.summary or "",
                            "current_status": node.status,
                            "previous_title": h.get("previous_title", ""),
                            "previous_summary": h.get("previous_summary", ""),
                            "previous_status": h.get("previous_status"),
                            "replaced_at": h.get("replaced_at") or "",
                            "replaced_by_client": h.get("replaced_by_client"),
                            "reason": h.get("reason"),
                        }
                    )

        # Sort history entries chronologically (oldest -> newest)
        history_entries.sort(key=lambda item: str(item.get("replaced_at") or ""))
        return final_pairs, edges_out, history_entries, vector_backend

    def _exec_relational_bridge(
        self,
        db: Session,
        *,
        candidates_by_id: dict[str, KBNode],
        resolved_hubs: list[dict[str, Any]],
        limit: int,
    ) -> tuple[list[tuple[KBNode, float]], list[dict[str, Any]]]:
        """Traverse shared Tier 2 bridge nodes (USES_TECH, APPLIES_CONCEPT, etc.) across Tier 1 hubs."""
        proj_hub_ids = [h["id"] for h in resolved_hubs if h["node_type"] == "project"]
        bridge_hub_ids = [h["id"] for h in resolved_hubs if h["node_type"] in BRIDGE_TYPES]

        all_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                KBEdge.relation_type.in_(("USES_TECH", "APPLIES_CONCEPT")),
            )
            .all()
        )
        # Map bridge_id -> set of connected project_ids and edges
        bridge_to_projects: dict[str, set[str]] = {}
        bridge_edges: dict[str, list[KBEdge]] = {}

        for e in all_edges:
            src = candidates_by_id.get(e.source_node_id)
            tgt = candidates_by_id.get(e.target_node_id)
            if src is None or tgt is None:
                continue
            if src.node_type == "project" and tgt.node_type in BRIDGE_TYPES:
                bridge_to_projects.setdefault(tgt.id, set()).add(src.id)
                bridge_edges.setdefault(tgt.id, []).append(e)
            elif tgt.node_type == "project" and src.node_type in BRIDGE_TYPES:
                bridge_to_projects.setdefault(src.id, set()).add(tgt.id)
                bridge_edges.setdefault(src.id, []).append(e)

        scores: dict[str, float] = {}
        collected_edges: list[KBEdge] = []

        if len(proj_hub_ids) >= 2:
            target_set = set(proj_hub_ids)
            for bid, connected_pids in bridge_to_projects.items():
                overlap = connected_pids & target_set
                if len(overlap) >= 2:
                    scores[bid] = 1.0 + 0.1 * len(overlap)
                    collected_edges.extend(
                        e for e in bridge_edges.get(bid, [])
                        if e.source_node_id in target_set or e.target_node_id in target_set
                    )
            for pid in proj_hub_ids:
                if pid in candidates_by_id:
                    scores.setdefault(pid, 0.55)

        elif bridge_hub_ids:
            for bid in bridge_hub_ids:
                if bid in candidates_by_id:
                    scores[bid] = 1.0
                for pid in bridge_to_projects.get(bid, set()):
                    if pid in candidates_by_id:
                        scores[pid] = max(scores.get(pid, 0.0), 0.90)
                collected_edges.extend(bridge_edges.get(bid, []))

        elif len(proj_hub_ids) == 1:
            pid = proj_hub_ids[0]
            if pid in candidates_by_id:
                scores[pid] = 0.70
            for bid, connected_pids in bridge_to_projects.items():
                if pid in connected_pids:
                    shared_count = len(connected_pids)
                    scores[bid] = 0.90 + (0.10 if shared_count >= 2 else 0.0)
                    collected_edges.extend(bridge_edges.get(bid, []))
                    for other_pid in connected_pids:
                        if other_pid != pid and other_pid in candidates_by_id:
                            scores[other_pid] = max(scores.get(other_pid, 0.0), 0.75)
        else:
            # Global cross-project bridges (connected to >= 2 projects)
            for bid, connected_pids in bridge_to_projects.items():
                if len(connected_pids) >= 2:
                    scores[bid] = 0.85 + 0.05 * len(connected_pids)
                    collected_edges.extend(bridge_edges.get(bid, []))

        ranked_ids = sorted(scores.keys(), key=lambda nid: scores[nid], reverse=True)[: max(1, limit)]
        ranked_set = set(ranked_ids)
        pairs = [(candidates_by_id[nid], scores[nid]) for nid in ranked_ids]
        seen_eids: set[str] = set()
        edges_out: list[dict[str, Any]] = []
        for e in collected_edges:
            if e.id not in seen_eids and e.source_node_id in ranked_set and e.target_node_id in ranked_set:
                seen_eids.add(e.id)
                edges_out.append(self.organizer.serialize_edge(e))
        return pairs, edges_out

    def _exec_execution_status(
        self,
        db: Session,
        *,
        candidates: list[KBNode],
        candidates_by_id: dict[str, KBNode],
        targeted_project_ids: set[str],
        limit: int,
    ) -> tuple[list[tuple[KBNode, float]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Query Layer 2 execution nodes (task, goal, checkpoint, handoff, priority, blocker) + mcp_sync_cursors."""
        scoped_ids: set[str] | None = None
        if targeted_project_ids:
            scoped_ids = self._collect_hub_neighbor_ids(db, targeted_project_ids)

        type_priority = {
            "handoff": 0.95,
            "priority": 0.90,
            "blocker": 0.88,
            "task": 0.85,
            "goal": 0.82,
            "checkpoint": 0.78,
        }
        now = utcnow()
        scored: list[tuple[KBNode, float]] = []
        for n in candidates:
            if n.status in ("superseded", "completed"):
                continue
            if scoped_ids is not None and n.id not in scoped_ids:
                continue
            base = type_priority.get(n.node_type, 0.70)
            if n.node_type == "handoff" and n.status in ("pending", "in_progress"):
                base += 0.05
            age_days = max(0.0, (now - _to_naive_utc(n.updated_at)).total_seconds() / 86400.0)
            recency = math.exp(-age_days / 14.0)
            score = base + 0.05 * recency + 0.03 * float(n.importance)
            scored.append((n, score))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        selected = scored[: max(1, limit)]

        # Also query mcp_sync_cursors directly
        cursor_rows = db.query(MCPSyncCursor).order_by(MCPSyncCursor.updated_at.desc()).limit(10).all()
        cursors = [
            {
                "client_id": c.client_id,
                "project_key": c.project_key,
                "last_episode_id": c.last_episode_id,
                "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            }
            for c in cursor_rows
        ]
        return selected, [], cursors

    def _exec_semantic_recall_rrf(
        self,
        db: Session,
        *,
        query: str,
        candidates: list[KBNode],
        candidates_by_id: dict[str, KBNode],
        targeted_hub_ids: set[str],
        limit: int,
        hops: int,
        rrf_k: float = 60.0,
    ) -> tuple[list[tuple[KBNode, float]], list[dict[str, Any]], str]:
        """Run sqlite-vec cosine (with NumPy fallback) + sanitized FTS5 BM25 fused via RRF (k=60)."""
        if not candidates:
            return [], [], "none"

        q_blob = self.organizer.embeddings.embed_text(query or "")
        q_vec = np.frombuffer(q_blob, dtype=np.float32)

        # 1. Sanitized FTS5 BM25 rank list (filtered to Stage-2 candidates)
        fts_ranks: dict[str, int] = {}
        bind = db.get_bind()
        fts_query = _build_fts_query(query)
        if bind is not None and bind.dialect.name == "sqlite" and fts_query:
            try:
                ensure_kb_fts5(db.connection())
                rows = db.execute(
                    text(
                        "SELECT node_id, bm25(kb_nodes_fts) AS rank "
                        "FROM kb_nodes_fts WHERE kb_nodes_fts MATCH :q "
                        "ORDER BY rank LIMIT 80"
                    ),
                    {"q": fts_query},
                ).fetchall()
                rank_pos = 1
                for nid, _bm25 in rows:
                    nid_str = str(nid)
                    if nid_str in candidates_by_id and nid_str not in fts_ranks:
                        fts_ranks[nid_str] = rank_pos
                        rank_pos += 1
            except Exception:
                pass

        # 2. Vector cosine rank list (sqlite-vec when available, else NumPy float32 BLOB)
        vec_sims: dict[str, float] = {}
        vector_backend = "numpy-blob"
        if _sqlite_vec_available(db):
            try:
                rows = db.execute(
                    text(
                        "SELECT id, vec_distance_cosine(embedding_blob, :qvec) AS dist "
                        "FROM kb_nodes WHERE embedding_blob IS NOT NULL AND embedding_dim = :dim"
                    ),
                    {"qvec": q_blob, "dim": self.organizer.embeddings.dim},
                ).fetchall()
                vector_backend = "sqlite-vec"
                for nid, dist in rows:
                    nid_str = str(nid)
                    if dist is not None and nid_str in candidates_by_id:
                        vec_sims[nid_str] = 1.0 - float(dist)
            except Exception:
                vector_backend = "numpy-blob"

        if vector_backend == "numpy-blob":
            q_norm = float(np.linalg.norm(q_vec))
            if q_norm > 0:
                for n in candidates:
                    if n.embedding_blob and n.embedding_dim == self.organizer.embeddings.dim:
                        n_vec = np.frombuffer(n.embedding_blob, dtype=np.float32)
                        n_norm = float(np.linalg.norm(n_vec))
                        if n_norm > 0:
                            vec_sims[n.id] = float(np.dot(q_vec, n_vec) / (q_norm * n_norm))

        vec_ranked_ids = sorted(vec_sims.keys(), key=lambda nid: vec_sims[nid], reverse=True)
        vec_ranks: dict[str, int] = {nid: idx + 1 for idx, nid in enumerate(vec_ranked_ids)}

        # 3. Reciprocal Rank Fusion (RRF, k=60) with relevance floor
        qualified_ids = {
            n.id
            for n in candidates
            if (n.id in fts_ranks) or (vec_sims.get(n.id, -1.0) >= 0.42)
        }
        if not qualified_ids:
            return [], [], vector_backend

        hub_neighbors = self._collect_hub_neighbor_ids(db, targeted_hub_ids)
        now = utcnow()
        from app.mcp.salience import compute_salience_boost, get_salience_map

        salience_map = get_salience_map(db, list(qualified_ids))
        rrf_scores: dict[str, float] = {}
        for n in candidates:
            if n.id not in qualified_ids:
                continue
            score = 0.0
            if n.id in fts_ranks:
                score += 1.0 / (rrf_k + fts_ranks[n.id])
            if n.id in vec_ranks and vec_sims.get(n.id, -1.0) >= 0.42:
                score += 1.0 / (rrf_k + vec_ranks[n.id])
            if n.id in targeted_hub_ids or n.id in hub_neighbors:
                score += 0.006
            age_days = max(0.0, (now - _to_naive_utc(n.updated_at)).total_seconds() / 86400.0)
            s_recency = math.exp(-age_days / 30.0)
            s_imp = max(0.0, min(1.0, float(n.importance)))
            score += 0.0015 * s_recency + 0.0015 * s_imp
            sal = salience_map.get(n.id)
            sal_boost = compute_salience_boost(
                recall_count=sal["recall_count"] if sal else 0,
                last_recalled_at=sal["last_recalled_at"] if sal else None,
                confidence=sal["confidence"] if sal else 1.0,
                updated_at=n.updated_at,
                now=now,
            )
            score *= sal_boost
            if n.status == "superseded":
                score *= 0.25
            rrf_scores[n.id] = score

        ranked_ids = sorted(rrf_scores.keys(), key=lambda nid: rrf_scores[nid], reverse=True)
        seed_ids = ranked_ids[: max(1, min(limit, len(ranked_ids)))]
        selected_scores: dict[str, float] = {nid: rrf_scores[nid] for nid in seed_ids}

        # 4. Optional N-hop graph expansion strictly within Stage-2 filtered candidates
        collected_edges: dict[str, KBEdge] = {}
        frontier = set(selected_scores.keys())
        for _ in range(max(0, hops)):
            if not frontier:
                break
            edges = (
                db.query(KBEdge)
                .filter(
                    KBEdge.valid_to.is_(None),
                    or_(
                        KBEdge.source_node_id.in_(frontier),
                        KBEdge.target_node_id.in_(frontier),
                    ),
                )
                .all()
            )
            next_frontier: set[str] = set()
            for e in edges:
                other_id = e.target_node_id if e.source_node_id in frontier else e.source_node_id
                other = candidates_by_id.get(other_id)
                if other is None:
                    continue
                collected_edges[e.id] = e
                if other_id not in selected_scores:
                    parent_id = e.source_node_id if other_id == e.target_node_id else e.target_node_id
                    hop_score = selected_scores.get(parent_id, 0.01) * 0.72 * (
                        0.25 if other.status == "superseded" else 1.0
                    )
                    selected_scores[other_id] = hop_score
                    next_frontier.add(other_id)
            frontier = next_frontier

        final_ids = sorted(selected_scores.keys(), key=lambda nid: selected_scores[nid], reverse=True)
        final_ids = final_ids[: max(1, limit)]
        final_set = set(final_ids)

        pairs = [(candidates_by_id[nid], selected_scores[nid]) for nid in final_ids]
        edges_out = [
            self.organizer.serialize_edge(e)
            for e in collected_edges.values()
            if e.source_node_id in final_set and e.target_node_id in final_set
        ]
        return pairs, edges_out, vector_backend

    @staticmethod
    def _collect_hub_neighbor_ids(db: Session, hub_ids: set[str]) -> set[str]:
        """Collect 1-hop neighbors plus 2-hop leaves under curated containment shelves."""
        if not hub_ids:
            return set()
        from app.mcp.librarian import CONTAINMENT_RELATIONS
        edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(
                    KBEdge.source_node_id.in_(hub_ids),
                    KBEdge.target_node_id.in_(hub_ids),
                ),
            )
            .all()
        )
        out = set(hub_ids)
        hop1_ids: set[str] = set()
        for e in edges:
            out.add(e.source_node_id)
            out.add(e.target_node_id)
            if e.source_node_id not in hub_ids:
                hop1_ids.add(e.source_node_id)
            if e.target_node_id not in hub_ids:
                hop1_ids.add(e.target_node_id)

        if hop1_ids:
            shelf_ids = {
                n.id
                for n in db.query(KBNode)
                .filter(
                    KBNode.id.in_(hop1_ids),
                    KBNode.node_type.in_(("feature", "pillar", "topic", "domain", "project")),
                    KBNode.status.notin_(("archived", "superseded")),
                )
                .all()
            }
            if shelf_ids:
                hop2_edges = (
                    db.query(KBEdge)
                    .filter(
                        KBEdge.valid_to.is_(None),
                        KBEdge.relation_type.in_(CONTAINMENT_RELATIONS),
                        or_(
                            KBEdge.source_node_id.in_(shelf_ids),
                            KBEdge.target_node_id.in_(shelf_ids),
                        ),
                    )
                    .all()
                )
                for e2 in hop2_edges:
                    out.add(e2.source_node_id)
                    out.add(e2.target_node_id)
        return out
