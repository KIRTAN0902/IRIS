"""IRIS Brain & MCP coordination package."""

from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, normalize_canonical_key
from app.mcp.policy import ContextPolicyEngine, PolicyDecision
from app.mcp.service import IrisBrainService

__all__ = [
    "ContextPolicyEngine",
    "EmbeddingService",
    "IrisBrainService",
    "KnowledgeOrganizer",
    "PolicyDecision",
    "normalize_canonical_key",
]
