"""Unified IRIS Brain Knowledge Graph & MCP Coordination Models.

Stores canonical knowledge nodes, typed temporal edges, lossless multi-stream
episodes, FTS5 full-text index synchronization, MCP sync cursors, Tier-2 secret
approval tickets, and immutable outbound policy audit logs inside local SQLite.
"""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def _uuid() -> str:
    return str(uuid4())


KB_NODE_TYPES = (
    "project",
    "goal",
    "priority",
    "task",
    "checkpoint",
    "handoff",
    "decision",
    "fact",
    "habit_pattern",
    "preference",
    "person",
)

KB_RELATION_TYPES = (
    "BELONGS_TO",
    "PART_OF",
    "HAS_CHECKPOINT",
    "HAS_HANDOFF",
    "DECIDED_FOR",
    "ADVANCES",
    "BLOCKS",
    "SUPERSEDES",
    "DERIVED_FROM",
    "OBSERVED_IN",
    "ASSOCIATED_WITH",
)


class KBNode(Base):
    """Canonical node in IRIS's unified Knowledge Graph."""

    __tablename__ = "kb_nodes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    node_type: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    canonical_key: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    attributes_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    aliases_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    ref_table: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ref_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sensitivity: Mapped[str] = mapped_column(
        String(20), default="operational", index=True, nullable=False
    )  # operational | secret
    importance: Mapped[float] = mapped_column(Float, default=0.5, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), default="active", index=True, nullable=False
    )  # active | pending | in_progress | completed | superseded | archived
    embedding_blob: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding_dim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_client: Mapped[str] = mapped_column(String(80), default="iris", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), server_default=func.now(), nullable=False
    )
    last_accessed_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )

    outgoing_edges: Mapped[list["KBEdge"]] = relationship(
        "KBEdge",
        foreign_keys="KBEdge.source_node_id",
        back_populates="source_node",
        cascade="all, delete-orphan",
    )
    incoming_edges: Mapped[list["KBEdge"]] = relationship(
        "KBEdge",
        foreign_keys="KBEdge.target_node_id",
        back_populates="target_node",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index("ix_kb_nodes_ref", "ref_table", "ref_id"),
        Index("ix_kb_nodes_type_status", "node_type", "status"),
    )


class KBEdge(Base):
    """Typed temporal edge connecting two canonical KBNode records."""

    __tablename__ = "kb_edges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    source_node_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("kb_nodes.id", ondelete="CASCADE"), index=True, nullable=False
    )
    target_node_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("kb_nodes.id", ondelete="CASCADE"), index=True, nullable=False
    )
    relation_type: Mapped[str] = mapped_column(String(50), index=True, nullable=False)
    weight: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    valid_from: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )

    source_node: Mapped[KBNode] = relationship(
        "KBNode", foreign_keys=[source_node_id], back_populates="outgoing_edges"
    )
    target_node: Mapped[KBNode] = relationship(
        "KBNode", foreign_keys=[target_node_id], back_populates="incoming_edges"
    )

    __table_args__ = (
        Index("ix_kb_edges_src_rel_tgt", "source_node_id", "relation_type", "target_node_id"),
    )


class KBEpisode(Base):
    """Lossless multi-stream provenance log (unrestricted verbatim capture)."""

    __tablename__ = "kb_episodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_type: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    source_client: Mapped[str] = mapped_column(String(80), default="iris", nullable=False)
    project_key: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    raw_content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    structured_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    linked_node_ids_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )


class MCPSyncCursor(Base):
    """Tracks the last episode ID each external AI client has seen per project."""

    __tablename__ = "mcp_sync_cursors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(120), nullable=False)
    project_key: Mapped[str] = mapped_column(String(255), nullable=False)
    last_episode_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), onupdate=func.now(), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("client_id", "project_key", name="uq_mcp_sync_cursor_client_project"),
    )


class MCPSecretApproval(Base):
    """Single-use TTL approval ticket for Tier-2 outbound secret release."""

    __tablename__ = "mcp_secret_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    client_id: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    scope_hint: Mapped[str] = mapped_column(String(255), default="*", nullable=False)
    approved_by: Mapped[str] = mapped_column(String(80), default="local_user", nullable=False)
    max_reads: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    reads_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )


class MCPPolicyAudit(Base):
    """Immutable egress policy audit log (metadata only, never secret values)."""

    __tablename__ = "mcp_policy_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    operation: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    tier: Mapped[str] = mapped_column(String(20), index=True, nullable=False)  # operational | secrets
    decision: Mapped[str] = mapped_column(String(30), index=True, nullable=False)
    redacted_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    details_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now(), nullable=False
    )


def ensure_kb_fts5(connection) -> None:  # noqa: ANN001
    """Create the SQLite FTS5 virtual table for kb_nodes if running on SQLite."""
    if connection.dialect.name != "sqlite":
        return
    connection.execute(
        text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS kb_nodes_fts USING fts5("
            "node_id UNINDEXED, "
            "node_type, "
            "canonical_key, "
            "title, "
            "summary, "
            "aliases"
            ")"
        )
    )


@event.listens_for(KBNode.__table__, "after_create")
def _create_kb_fts5_after_create(target, connection, **kw):  # noqa: ANN001, ARG001
    ensure_kb_fts5(connection)


@event.listens_for(KBNode.__table__, "before_drop")
def _drop_kb_fts5_before_drop(target, connection, **kw):  # noqa: ANN001, ARG001
    if connection.dialect.name == "sqlite":
        connection.execute(text("DROP TABLE IF EXISTS kb_nodes_fts"))
