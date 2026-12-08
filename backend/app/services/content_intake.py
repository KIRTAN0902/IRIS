"""External Content Intake Pipeline: GitHub, Articles, Docs, YouTube & Instagram (Wave 3B).

Converts shared links and optional DM/user notes into clean, SHA-256 deduplicated
Brain v2 knowledge strictly via ``BrainGateway.ingest`` inside ``begin_immediate_write(db)``,
preserving ``sleeping`` project status and guaranteeing 0 ``DEGREE=0`` orphans.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.core.logging import get_logger
from app.mcp.bridges import SELF_CANONICAL_KEY, SELF_TITLE, extract_bridges
from app.mcp.gateway import BrainGateway
from app.mcp.ingestion import IngestEnvelope
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, normalize_canonical_key
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEpisode
from app.services.web_research import SSRFError, WebResearchService

logger = get_logger("iris.content_intake")

_TRACKING_PARAMS: frozenset[str] = frozenset({
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "igsh",
    "igshid",
    "fbclid",
    "gclid",
    "ref",
    "s",
    "si",
    "feature",
})

_GITHUB_REPO_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:/.*)?$")
_INSTAGRAM_LOGIN_MARKERS = (
    "login • instagram",
    "log in to instagram",
    "sign up • instagram",
    "create an account or log in to instagram",
)

SOURCE_CLIENT_MAP: dict[str, str] = {
    "github": "github_intake",
    "instagram": "instagram_intake",
    "article": "article_intake",
    "docs": "article_intake",
    "youtube": "article_intake",
}


def canonicalize_url(url: str) -> str:
    """Normalize URL scheme/host and strip tracking query parameters for deterministic dedup."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    kept_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    kept_qs.sort()
    query = urlencode(kept_qs)
    return urlunparse((scheme, netloc, path, "", query, ""))


def detect_source_type(url: str, hint: str = "auto") -> str:
    """Detect normalized intake source type ('github' | 'instagram' | 'youtube' | 'article')."""
    h = (hint or "auto").strip().lower()
    if h in ("github", "instagram", "youtube", "article", "docs"):
        return "article" if h == "docs" else h

    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    if host == "github.com" and _GITHUB_REPO_RE.match(parsed.path or ""):
        return "github"
    if host in ("instagram.com", "instagr.am") or host.endswith(".instagram.com"):
        return "instagram"
    if host in ("youtube.com", "youtu.be", "m.youtube.com"):
        return "youtube"
    return "article"


def compute_intake_fingerprint(canonical_url: str, note: str = "") -> str:
    """Deterministic SHA-256 fingerprint from canonicalized URL + normalized user note."""
    norm_note = re.sub(r"\s+", " ", (note or "").strip().lower())
    basis = f"{canonical_url}|{norm_note}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _normalize_slug(text_val: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text_val or "").lower()).strip("-")
    return slug[:64] or "item"


class ContentIntakeService:
    """Multi-source external link intake pipeline routed 100% through BrainGateway."""

    def __init__(
        self,
        *,
        web_research: WebResearchService | None = None,
        gateway: BrainGateway | None = None,
        policy: ContextPolicyEngine | None = None,
    ) -> None:
        self.policy = policy or ContextPolicyEngine()
        self.web_research = web_research or WebResearchService(policy=self.policy)
        self.organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        self.gateway = gateway or BrainGateway(organizer=self.organizer, policy=self.policy)

    async def _extract_github(self, url: str, note: str) -> dict[str, Any]:
        parsed = urlparse(url)
        m = _GITHUB_REPO_RE.match(parsed.path or "")
        owner = m.group(1) if m else ""
        repo = m.group(2) if m else ""
        full_name = f"{owner}/{repo}" if (owner and repo) else url

        headers = {"Accept": "application/vnd.github+json"}
        gh_token = (os.getenv("GITHUB_TOKEN") or "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        description = ""
        language = ""
        topics: list[str] = []
        stars = 0
        readme_excerpt = ""
        degraded = False

        if owner and repo:
            try:
                status, _final, _ctype, body = await self.web_research.fetch_safe(
                    f"https://api.github.com/repos/{owner}/{repo}",
                    headers=headers,
                )
                if status == 200:
                    data = json.loads(body.decode("utf-8", errors="replace"))
                    full_name = str(data.get("full_name") or full_name)
                    description = str(data.get("description") or "").strip()
                    language = str(data.get("language") or "").strip()
                    topics = [str(t).strip() for t in (data.get("topics") or []) if str(t).strip()][:10]
                    stars = int(data.get("stargazers_count") or 0)
                else:
                    degraded = True
            except SSRFError:
                raise
            except Exception:
                degraded = True

            if not degraded:
                try:
                    r_status, _r_final, _r_ctype, r_body = await self.web_research.fetch_safe(
                        f"https://api.github.com/repos/{owner}/{repo}/readme",
                        headers=headers,
                    )
                    if r_status == 200:
                        rdata = json.loads(r_body.decode("utf-8", errors="replace"))
                        if rdata.get("encoding") == "base64" and rdata.get("content"):
                            raw_md = base64.b64decode(rdata["content"]).decode("utf-8", errors="replace")
                        else:
                            raw_md = str(rdata.get("content") or "")
                        clean_md = re.sub(r"\s+", " ", raw_md).strip()
                        readme_excerpt = clean_md[:1200]
                except Exception:
                    pass

        title = f"GitHub Repo: {full_name}"
        summary_parts: list[str] = []
        if description:
            summary_parts.append(description)
        meta_bits: list[str] = []
        if language:
            meta_bits.append(f"Language: {language}")
        if stars:
            meta_bits.append(f"Stars: {stars}")
        if topics:
            meta_bits.append("Topics: " + ", ".join(topics[:6]))
        if meta_bits:
            summary_parts.append(" | ".join(meta_bits))
        if note:
            summary_parts.append(f"Note: {note}")
        if readme_excerpt and not description:
            summary_parts.append(readme_excerpt[:300])
        if not summary_parts:
            summary_parts.append(f"Saved GitHub repository reference: {full_name} ({url})")

        raw_parts = [f"URL: {url}", f"Repo: {full_name}"]
        if description:
            raw_parts.append(f"Description: {description}")
        if meta_bits:
            raw_parts.append(" | ".join(meta_bits))
        if note:
            raw_parts.append(f"User Note: {note}")
        if readme_excerpt:
            raw_parts.append(f"README Excerpt:\n{readme_excerpt}")

        return {
            "source_type": "github",
            "source_client": SOURCE_CLIENT_MAP["github"],
            "title": title[:180],
            "summary": " — ".join(summary_parts)[:600],
            "raw_excerpt": "\n".join(raw_parts)[:3000],
            "degraded_fallback": degraded,
            "extra_techs": [language] if language else [],
            "extra_topics": topics,
            "metadata": {
                "repo": full_name,
                "language": language,
                "stars": stars,
                "topics": topics,
            },
        }

    async def _extract_instagram(self, url: str, note: str) -> dict[str, Any]:
        read_res = await self.web_research.read_url(url, max_chars=1800)
        if read_res.get("ssrf_blocked"):
            raise SSRFError(str(read_res.get("error") or "URL blocked by SSRF guard."))

        degraded = False
        og_title = ""
        og_desc = ""
        body_text = ""

        if not read_res.get("ok"):
            degraded = True
        else:
            og = read_res.get("og") or {}
            og_title = str(og.get("title") or read_res.get("title") or "").strip()
            og_desc = str(og.get("description") or "").strip()
            body_text = str(read_res.get("content") or "").strip()
            combined_low = f"{og_title} {body_text[:400]}".lower()
            if any(m in combined_low for m in _INSTAGRAM_LOGIN_MARKERS) or (
                not og_desc and len(body_text) < 40
            ):
                degraded = True
                og_title = ""
                og_desc = ""
                body_text = ""

        parsed = urlparse(url)
        seg = [s for s in (parsed.path or "").split("/") if s]
        short_ref = "/".join(seg[:2]) if seg else "post"

        if not degraded and og_title:
            title = f"Instagram: {og_title[:140]}"
        elif note:
            title = f"Instagram Save ({short_ref}): {note[:100]}"
        else:
            title = f"Instagram Save: {short_ref}"

        summary_parts: list[str] = []
        if og_desc:
            summary_parts.append(og_desc[:320])
        if note:
            summary_parts.append(f"Note: {note[:300]}")
        if not summary_parts:
            summary_parts.append(f"Saved Instagram reference ({short_ref}) at {url}")

        raw_parts = [f"URL: {url}", f"Source: instagram ({short_ref})"]
        if og_title:
            raw_parts.append(f"Title: {og_title}")
        if og_desc:
            raw_parts.append(f"Description: {og_desc}")
        if note:
            raw_parts.append(f"User Note/Caption: {note}")
        if body_text and not degraded:
            raw_parts.append(f"Excerpt:\n{body_text[:1500]}")

        return {
            "source_type": "instagram",
            "source_client": SOURCE_CLIENT_MAP["instagram"],
            "title": title[:180],
            "summary": " — ".join(summary_parts)[:600],
            "raw_excerpt": "\n".join(raw_parts)[:3000],
            "degraded_fallback": degraded,
            "extra_techs": [],
            "extra_topics": [],
            "metadata": {"short_ref": short_ref, "login_wall_fallback": degraded},
        }

    async def _extract_article(self, url: str, source_type: str, note: str) -> dict[str, Any]:
        read_res = await self.web_research.read_url(url, max_chars=2400)
        if read_res.get("ssrf_blocked"):
            raise SSRFError(str(read_res.get("error") or "URL blocked by SSRF guard."))

        degraded = not bool(read_res.get("ok"))
        og = read_res.get("og") or {}
        page_title = str(og.get("title") or read_res.get("title") or "").strip()
        og_desc = str(og.get("description") or "").strip()
        body_text = str(read_res.get("content") or "").strip()
        domain = str(read_res.get("domain") or urlparse(url).hostname or "").lower()

        if not page_title:
            page_title = note[:100] if note else (domain or url)

        summary_parts: list[str] = []
        if og_desc:
            summary_parts.append(og_desc[:320])
        elif body_text:
            summary_parts.append(body_text[:320])
        if note:
            summary_parts.append(f"Note: {note[:240]}")
        if not summary_parts:
            summary_parts.append(f"Saved {source_type} link from {domain}: {url}")

        raw_parts = [f"URL: {url}", f"Title: {page_title}"]
        if og_desc:
            raw_parts.append(f"Description: {og_desc}")
        if note:
            raw_parts.append(f"User Note: {note}")
        if body_text:
            raw_parts.append(f"Content Excerpt:\n{body_text[:2200]}")

        return {
            "source_type": source_type,
            "source_client": SOURCE_CLIENT_MAP.get(source_type, "article_intake"),
            "title": page_title[:180],
            "summary": " — ".join(summary_parts)[:600],
            "raw_excerpt": "\n".join(raw_parts)[:3000],
            "degraded_fallback": degraded,
            "extra_techs": [],
            "extra_topics": [],
            "metadata": {"domain": domain, "site_name": og.get("site_name") or domain},
        }

    async def extract(
        self,
        url: str,
        *,
        note: str = "",
        source_type: str = "auto",
    ) -> dict[str, Any]:
        """Fetch and extract clean metadata + summary from a supported URL without writing to DB."""
        raw_url = (url or "").strip()
        if not raw_url:
            raise ValueError("URL must not be empty.")
        # Validate SSRF immediately before any extractor runs
        await self.web_research._validate_url_async(raw_url)
        canon_url = canonicalize_url(raw_url)
        clean_note = (note or "").strip()
        detected = detect_source_type(canon_url, hint=source_type)

        if detected == "github":
            extracted = await self._extract_github(canon_url, clean_note)
        elif detected == "instagram":
            extracted = await self._extract_instagram(canon_url, clean_note)
        else:
            extracted = await self._extract_article(canon_url, detected, clean_note)

        extracted["canonical_url"] = canon_url
        extracted["original_url"] = raw_url
        extracted["note"] = clean_note
        extracted["fingerprint"] = compute_intake_fingerprint(canon_url, clean_note)
        return extracted

    def _persist_extracted_sync(
        self,
        db: Session,
        extracted: dict[str, Any],
        *,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Persist extracted content strictly via BrainGateway.ingest inside begin_immediate_write."""
        canon_url = extracted["canonical_url"]
        fp = extracted["fingerprint"]
        source_client = extracted["source_client"]
        title = extracted["title"]
        summary = extracted["summary"]
        raw_excerpt = extracted["raw_excerpt"]
        project_hint = (project or "").strip() or None

        # Detect global tech & concept bridges from title + summary + excerpt + GitHub language/topics
        bridge_text = " ".join(
            [
                title,
                summary,
                raw_excerpt[:1000],
                " ".join(extracted.get("extra_techs") or []),
                " ".join(extracted.get("extra_topics") or []),
            ]
        )
        bridges = extract_bridges(bridge_text)
        tech_bridges: dict[str, str] = {b["canonical_key"]: b["title"] for b in bridges.get("tech") or []}
        concept_bridges: dict[str, str] = {b["canonical_key"]: b["title"] for b in bridges.get("concept") or []}

        # Include explicit GitHub primary language as a tech bridge if not already matched
        for lang in extracted.get("extra_techs") or []:
            clean_lang = (lang or "").strip()
            if clean_lang:
                tkey = normalize_canonical_key("tech", clean_lang)
                tech_bridges.setdefault(tkey, clean_lang)

        know_key = f"knowledge:intake-{fp[:16]}"
        anchor_key = normalize_canonical_key("project", project_hint) if project_hint else SELF_CANONICAL_KEY

        structured_nodes: list[dict[str, Any]] = []
        structured_edges: list[dict[str, Any]] = []

        if not project_hint:
            structured_nodes.append(
                {
                    "node_type": "self",
                    "canonical_key": SELF_CANONICAL_KEY,
                    "title": SELF_TITLE,
                    "summary": "Personal identity root anchor for Kirtan's unified IRIS Brain.",
                    "status": "active",
                    "importance": 1.0,
                }
            )

        structured_nodes.append(
            {
                "node_type": "knowledge",
                "canonical_key": know_key,
                "title": title,
                "summary": summary,
                "parent_key": anchor_key,
                "topic_key": f"intake-{fp[:12]}",
                "importance": 0.7,
                "attributes": {
                    "url": canon_url,
                    "source_type": extracted["source_type"],
                    "source_client": source_client,
                    "degraded_fallback": bool(extracted.get("degraded_fallback")),
                },
            }
        )
        structured_edges.append(
            {
                "source_key": know_key,
                "target_key": anchor_key,
                "relation_type": "BELONGS_TO",
            }
        )

        for tkey, ttitle in list(tech_bridges.items())[:8]:
            structured_nodes.append(
                {
                    "node_type": "tech",
                    "canonical_key": tkey,
                    "title": ttitle,
                    "summary": f"Shared technology bridge: {ttitle}",
                    "importance": 0.65,
                }
            )
            structured_edges.append(
                {
                    "source_key": know_key,
                    "target_key": tkey,
                    "relation_type": "USES_TECH",
                }
            )
            if project_hint:
                structured_edges.append(
                    {
                        "source_key": anchor_key,
                        "target_key": tkey,
                        "relation_type": "USES_TECH",
                    }
                )

        for ckey, ctitle in list(concept_bridges.items())[:6]:
            structured_nodes.append(
                {
                    "node_type": "concept",
                    "canonical_key": ckey,
                    "title": ctitle,
                    "summary": f"Shared conceptual pattern: {ctitle}",
                    "importance": 0.65,
                }
            )
            structured_edges.append(
                {
                    "source_key": know_key,
                    "target_key": ckey,
                    "relation_type": "APPLIES_CONCEPT",
                }
            )

        envelope = IngestEnvelope(
            source_type="content_intake",
            source_client=source_client,
            raw_content=raw_excerpt,
            project_hint=project_hint,
            structured_nodes=structured_nodes,
            structured_edges=structured_edges,
            structured_meta={
                "url": canon_url,
                "title": title,
                "source_type": extracted["source_type"],
                "source_client": source_client,
                "note": extracted.get("note") or "",
                "degraded_fallback": bool(extracted.get("degraded_fallback")),
                "metadata": extracted.get("metadata") or {},
            },
            fingerprint=fp,
        )

        with begin_immediate_write(db):
            ingest_res = self.gateway.ingest(db, envelope)

        if ingest_res.skipped_duplicate:
            return {
                "ok": True,
                "status": "NOOP",
                "skipped_duplicate": True,
                "fingerprint": fp,
                "url": canon_url,
                "source_type": extracted["source_type"],
                "source_client": source_client,
                "title": title,
                "episode_id": None,
                "node_ids": [],
                "edges_created": 0,
            }

        return {
            "ok": True,
            "status": "INGESTED",
            "skipped_duplicate": False,
            "fingerprint": fp,
            "url": canon_url,
            "source_type": extracted["source_type"],
            "source_client": source_client,
            "title": title,
            "summary": summary,
            "anchor_key": anchor_key,
            "degraded_fallback": bool(extracted.get("degraded_fallback")),
            "episode_id": ingest_res.episode_id,
            "node_ids": ingest_res.node_ids,
            "edges_created": ingest_res.edges_created,
            "bridges": {
                "tech": list(tech_bridges.keys()),
                "concept": list(concept_bridges.keys()),
            },
        }

    async def ingest_url(
        self,
        db: Session,
        url: str,
        *,
        note: str = "",
        project: str | None = None,
        source_type: str = "auto",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Extract and ingest a single URL into Brain v2 (supports dry_run preview)."""
        try:
            extracted = await self.extract(url, note=note, source_type=source_type)
        except SSRFError as exc:
            return {"ok": False, "url": url, "ssrf_blocked": True, "error": str(exc)}
        except ValueError as exc:
            return {"ok": False, "url": url, "error": str(exc)}

        if dry_run:
            preview = {
                "ok": True,
                "status": "DRY_RUN",
                "dry_run": True,
                "fingerprint": extracted["fingerprint"],
                "url": extracted["canonical_url"],
                "source_type": extracted["source_type"],
                "source_client": extracted["source_client"],
                "title": extracted["title"],
                "summary": extracted["summary"],
                "degraded_fallback": bool(extracted.get("degraded_fallback")),
            }
            scrubbed, _ = self.policy.scrub_outbound_payload(preview)
            return scrubbed if isinstance(scrubbed, dict) else preview

        result = await asyncio.to_thread(self._persist_extracted_sync, db, extracted, project=project)
        scrubbed, _ = self.policy.scrub_outbound_payload(result)
        return scrubbed if isinstance(scrubbed, dict) else result

    async def ingest_batch(
        self,
        db: Session,
        items: list[dict[str, Any]],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Batch ingest multi-item link / Instagram DM / bookmark drops."""
        results: list[dict[str, Any]] = []
        ingested = 0
        duplicates = 0
        failed = 0

        for item in items:
            raw_url = str(item.get("url") or "").strip()
            note = str(item.get("note") or item.get("caption") or item.get("dm_text") or "").strip()
            proj = item.get("project")
            stype = str(item.get("source_type") or "auto")
            res = await self.ingest_url(
                db,
                raw_url,
                note=note,
                project=str(proj) if proj else None,
                source_type=stype,
                dry_run=dry_run,
            )
            results.append(res)
            if not res.get("ok"):
                failed += 1
            elif res.get("skipped_duplicate"):
                duplicates += 1
            else:
                ingested += 1

        return {
            "ok": failed == 0,
            "total": len(items),
            "ingested": ingested,
            "duplicates": duplicates,
            "failed": failed,
            "items": results,
        }

    def list_recent_intake(self, db: Session, *, limit: int = 20) -> list[dict[str, Any]]:
        """List recent content intake episodes newest-first (screen-safe)."""
        cap = max(1, min(int(limit or 20), 100))
        rows = (
            db.query(KBEpisode)
            .filter(KBEpisode.source_type == "content_intake")
            .order_by(KBEpisode.created_at.desc())
            .limit(cap)
            .all()
        )
        out: list[dict[str, Any]] = []
        for ep in rows:
            try:
                meta = json.loads(ep.structured_json or "{}")
            except Exception:
                meta = {}
            entry = {
                "episode_id": ep.id,
                "source_client": ep.source_client,
                "project_key": ep.project_key,
                "url": meta.get("url"),
                "title": meta.get("title"),
                "source_type": meta.get("source_type"),
                "fingerprint": meta.get("import_fingerprint"),
                "degraded_fallback": bool(meta.get("degraded_fallback")),
                "created_at": ep.created_at.isoformat() if ep.created_at else None,
            }
            scrubbed, _ = self.policy.scrub_outbound_payload(entry)
            out.append(scrubbed if isinstance(scrubbed, dict) else entry)
        return out


default_content_intake_service = ContentIntakeService()
