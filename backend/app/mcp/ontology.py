"""Canonical Two-Layer Ontology Loader & Deterministic Validator for IRIS Brain.

Enforces ontological structure ONLY (valid classes, layer membership, canonical key
normalization, domain/range edge triples, and SUPERSEDES acyclicity). NEVER blocks
or strips secrets on inbound writes.
"""

from __future__ import annotations

from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from sqlalchemy.orm import Session

from app.mcp.organizer import normalize_canonical_key as _base_normalize_key
from app.models.knowledge_brain import KBEdge

_DEFAULT_ONTOLOGY_PATH = Path(__file__).with_name("ontology.yaml")

LayerName = Literal["knowledge", "execution"]


class OntologyValidationError(ValueError):
    """Raised when a node class or relation violates IRIS's canonical ontology."""


class IrisOntology:
    """Loaded representation of `ontology.yaml` (Two-Layer Brain Model)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or _DEFAULT_ONTOLOGY_PATH
        with self.path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

        self.version: int = int(raw.get("version", 2))
        self.name: str = str(raw.get("name", "iris-unified-ontology"))
        self.classes: dict[str, dict[str, Any]] = dict(raw.get("classes") or {})
        self.relations: dict[str, dict[str, Any]] = {
            str(k).upper(): dict(v or {}) for k, v in (raw.get("relations") or {}).items()
        }

        self._alias_map: dict[str, str] = {}
        for cls_name, spec in self.classes.items():
            cname = cls_name.strip().lower()
            self._alias_map[cname] = cname
            for alias in spec.get("aliases") or []:
                self._alias_map[str(alias).strip().lower()] = cname

    def get_layer(self, node_type: str) -> LayerName:
        key = self._alias_map.get((node_type or "").strip().lower(), (node_type or "").strip().lower())
        spec = self.classes.get(key) or {}
        layer = str(spec.get("layer") or "knowledge").lower()
        return "execution" if layer == "execution" else "knowledge"

    def get_classes_by_layer(self, layer: str) -> set[str]:
        target = (layer or "knowledge").strip().lower()
        return {
            cls_name
            for cls_name, spec in self.classes.items()
            if str(spec.get("layer") or "knowledge").lower() == target
        }

    def is_functional_by_parent_topic(self, node_type: str) -> bool:
        spec = self.classes.get(node_type.strip().lower()) or {}
        return bool(spec.get("functional_by_parent_topic", False))

    def get_prompt_schema_summary(self) -> str:
        """Compact (<300 token) ontology summary prioritizing Layer 1 durable knowledge & bridges."""
        l1 = ", ".join(sorted(self.get_classes_by_layer("knowledge")))
        l2 = ", ".join(sorted(self.get_classes_by_layer("execution")))
        func_list = ", ".join(
            sorted(k for k, v in self.classes.items() if v.get("functional_by_parent_topic"))
        )
        return (
            f"IRIS Two-Layer Ontology v{self.version}\n"
            f"Prioritize durable Layer 1 (knowledge) nodes over transient todos:\n"
            f"  Layer 1 (knowledge): {l1}\n"
            f"  Layer 2 (execution): {l2}\n"
            f"Functional (single active per parent+topic, newer triggers SUPERSEDES): {func_list}\n"
            f"Key Relations: WORKS_ON (self->project), DEFINES (identity->self), "
            f"APPLIES_CONCEPT (project/knowledge/decision->concept), USES_TECH (project/knowledge/decision->tech), "
            f"RELATES_TO (concept<->concept/tech), KNOWS_ABOUT (project/self->knowledge), "
            f"DECIDED_FOR (decision->project), TARGETS (goal->project/self), PART_OF, ADVANCES, SUPERSEDES (same_class, acyclic)."
        )

    def to_introspection_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "name": self.name,
            "layers": {
                "knowledge": sorted(self.get_classes_by_layer("knowledge")),
                "execution": sorted(self.get_classes_by_layer("execution")),
            },
            "classes": {
                k: {
                    "parent": v.get("parent"),
                    "layer": self.get_layer(k),
                    "key_prefix": v.get("key_prefix"),
                    "functional_by_parent_topic": bool(v.get("functional_by_parent_topic", False)),
                }
                for k, v in self.classes.items()
            },
            "relations": {
                k: {
                    "domain": list(v.get("domain") or []),
                    "range": list(v.get("range") or []),
                    "same_class": bool(v.get("same_class", False)),
                    "acyclic": bool(v.get("acyclic", False)),
                    "inverse_hint": v.get("inverse_hint"),
                }
                for k, v in self.relations.items()
            },
        }


class OntologyValidator:
    """Deterministic validator enforcing `ontology.yaml` rules before graph commits."""

    def __init__(self, ontology: IrisOntology | None = None) -> None:
        self.ontology = ontology or get_default_ontology()

    def normalize_node_type(self, raw_type: str) -> str:
        key = (raw_type or "").strip().lower()
        canonical = self.ontology._alias_map.get(key)
        if not canonical:
            raise OntologyValidationError(
                f"Unknown ontology node_type '{raw_type}'. Allowed classes: {sorted(self.ontology.classes.keys())}"
            )
        return canonical

    def normalize_canonical_key(
        self,
        node_type: str,
        title: str,
        explicit_key: str | None = None,
    ) -> str:
        canonical_type = self.normalize_node_type(node_type)
        raw = explicit_key if explicit_key else title
        return _base_normalize_key(canonical_type, raw)

    def validate_edge(
        self,
        source_type: str,
        relation_type: str,
        target_type: str,
    ) -> tuple[bool, str | None]:
        """Validate (source_class, relation, target_class) against ontology domain/range rules."""
        try:
            src = self.normalize_node_type(source_type)
            tgt = self.normalize_node_type(target_type)
        except OntologyValidationError as exc:
            return False, str(exc)

        rel = (relation_type or "").strip().upper()
        spec = self.ontology.relations.get(rel)
        if spec is None:
            return False, f"Unknown ontology relation '{relation_type}'."

        if spec.get("same_class") and src != tgt:
            return (
                False,
                f"Relation '{rel}' requires same_class=True, got '{src}' -> '{tgt}'.",
            )

        domain = spec.get("domain") or []
        rng = spec.get("range") or []
        if "*" not in domain and src not in domain:
            return (
                False,
                f"Relation '{rel}' domain violation: source '{src}' not in {domain}.",
            )
        if "*" not in rng and tgt not in rng:
            return (
                False,
                f"Relation '{rel}' range violation: target '{tgt}' not in {rng}.",
            )
        return True, None

    def check_supersedes_acyclic(
        self,
        db: Session,
        new_node_id: str,
        old_node_id: str,
    ) -> bool:
        """Return True iff adding `new_node_id -[SUPERSEDES]-> old_node_id` creates no cycle."""
        if not new_node_id or not old_node_id or new_node_id == old_node_id:
            return False

        visited: set[str] = {old_node_id}
        queue: deque[str] = deque([old_node_id])
        while queue:
            cur = queue.popleft()
            next_edges = (
                db.query(KBEdge.target_node_id)
                .filter(
                    KBEdge.source_node_id == cur,
                    KBEdge.relation_type == "SUPERSEDES",
                )
                .all()
            )
            for (nxt,) in next_edges:
                if nxt == new_node_id:
                    return False
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return True


@lru_cache(maxsize=1)
def get_default_ontology() -> IrisOntology:
    return IrisOntology()
