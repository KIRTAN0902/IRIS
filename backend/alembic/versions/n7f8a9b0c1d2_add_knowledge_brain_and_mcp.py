"""Add unified IRIS Brain knowledge graph, FTS5 index, and MCP coordination tables.

Revision ID: n7f8a9b0c1d2
Revises: m6e7f8a9b0c1
Create Date: 2026-12-05 12:40:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "n7f8a9b0c1d2"
down_revision = "m6e7f8a9b0c1"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    bind = op.get_bind()
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    if not _has_table("kb_nodes"):
        op.create_table(
            "kb_nodes",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("node_type", sa.String(length=40), nullable=False),
            sa.Column("canonical_key", sa.String(length=255), nullable=False),
            sa.Column("title", sa.String(length=500), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False, server_default=""),
            sa.Column("attributes_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("aliases_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("ref_table", sa.String(length=64), nullable=True),
            sa.Column("ref_id", sa.String(length=64), nullable=True),
            sa.Column("sensitivity", sa.String(length=20), nullable=False, server_default="operational"),
            sa.Column("importance", sa.Float(), nullable=False, server_default="0.5"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="active"),
            sa.Column("embedding_blob", sa.LargeBinary(), nullable=True),
            sa.Column("embedding_dim", sa.Integer(), nullable=True),
            sa.Column("source_client", sa.String(length=80), nullable=False, server_default="iris"),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("last_accessed_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_kb_nodes_node_type", "kb_nodes", ["node_type"])
        op.create_index("ix_kb_nodes_canonical_key", "kb_nodes", ["canonical_key"], unique=True)
        op.create_index("ix_kb_nodes_sensitivity", "kb_nodes", ["sensitivity"])
        op.create_index("ix_kb_nodes_status", "kb_nodes", ["status"])
        op.create_index("ix_kb_nodes_ref", "kb_nodes", ["ref_table", "ref_id"])
        op.create_index("ix_kb_nodes_type_status", "kb_nodes", ["node_type", "status"])

    if not _has_table("kb_edges"):
        op.create_table(
            "kb_edges",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "source_node_id",
                sa.String(length=36),
                sa.ForeignKey("kb_nodes.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "target_node_id",
                sa.String(length=36),
                sa.ForeignKey("kb_nodes.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("relation_type", sa.String(length=50), nullable=False),
            sa.Column("weight", sa.Float(), nullable=False, server_default="1.0"),
            sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("valid_from", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("valid_to", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_kb_edges_source_node_id", "kb_edges", ["source_node_id"])
        op.create_index("ix_kb_edges_target_node_id", "kb_edges", ["target_node_id"])
        op.create_index("ix_kb_edges_relation_type", "kb_edges", ["relation_type"])
        op.create_index(
            "ix_kb_edges_src_rel_tgt",
            "kb_edges",
            ["source_node_id", "relation_type", "target_node_id"],
        )

    if not _has_table("kb_episodes"):
        op.create_table(
            "kb_episodes",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("source_type", sa.String(length=40), nullable=False),
            sa.Column("source_client", sa.String(length=80), nullable=False, server_default="iris"),
            sa.Column("project_key", sa.String(length=255), nullable=True),
            sa.Column("raw_content", sa.Text(), nullable=False, server_default=""),
            sa.Column("structured_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("linked_node_ids_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_kb_episodes_source_type", "kb_episodes", ["source_type"])
        op.create_index("ix_kb_episodes_project_key", "kb_episodes", ["project_key"])

    if not _has_table("mcp_sync_cursors"):
        op.create_table(
            "mcp_sync_cursors",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("client_id", sa.String(length=120), nullable=False),
            sa.Column("project_key", sa.String(length=255), nullable=False),
            sa.Column("last_episode_id", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "client_id", "project_key", name="uq_mcp_sync_cursor_client_project"
            ),
        )

    if not _has_table("mcp_secret_approvals"):
        op.create_table(
            "mcp_secret_approvals",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("client_id", sa.String(length=120), nullable=False),
            sa.Column("scope_hint", sa.String(length=255), nullable=False, server_default="*"),
            sa.Column("approved_by", sa.String(length=80), nullable=False, server_default="local_user"),
            sa.Column("max_reads", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("reads_used", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_mcp_secret_approvals_client_id", "mcp_secret_approvals", ["client_id"])
        op.create_index("ix_mcp_secret_approvals_expires_at", "mcp_secret_approvals", ["expires_at"])

    if not _has_table("mcp_policy_audit"):
        op.create_table(
            "mcp_policy_audit",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("client_id", sa.String(length=120), nullable=False),
            sa.Column("operation", sa.String(length=80), nullable=False),
            sa.Column("tier", sa.String(length=20), nullable=False),
            sa.Column("decision", sa.String(length=30), nullable=False),
            sa.Column("redacted_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("details_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_mcp_policy_audit_client_id", "mcp_policy_audit", ["client_id"])
        op.create_index("ix_mcp_policy_audit_operation", "mcp_policy_audit", ["operation"])
        op.create_index("ix_mcp_policy_audit_tier", "mcp_policy_audit", ["tier"])
        op.create_index("ix_mcp_policy_audit_decision", "mcp_policy_audit", ["decision"])

    if is_sqlite:
        op.execute(
            sa.text(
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


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(sa.text("DROP TABLE IF EXISTS kb_nodes_fts"))
    for table in (
        "mcp_policy_audit",
        "mcp_secret_approvals",
        "mcp_sync_cursors",
        "kb_episodes",
        "kb_edges",
        "kb_nodes",
    ):
        if _has_table(table):
            op.drop_table(table)
