"""Add composite indexes on tasks and time_blocks for hot lookup paths.

Revision ID: m6e7f8a9b0c1
Revises: l5d6e7f8a9b0
Create Date: 2026-11-29 07:00:00.000000

Creates:
- ``ix_tasks_user_status_deadline`` on ``tasks (user_id, status, deadline)``
- ``ix_time_blocks_user_window`` on ``time_blocks (user_id, start_time, end_time)``

Safe on both SQLite and PostgreSQL.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "m6e7f8a9b0c1"
down_revision = "l5d6e7f8a9b0"
branch_labels = None
depends_on = None


def _existing_index_names(table_name: str) -> set[str]:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    if "ix_tasks_user_status_deadline" not in _existing_index_names("tasks"):
        op.create_index(
            "ix_tasks_user_status_deadline",
            "tasks",
            ["user_id", "status", "deadline"],
            unique=False,
        )
    if "ix_time_blocks_user_window" not in _existing_index_names("time_blocks"):
        op.create_index(
            "ix_time_blocks_user_window",
            "time_blocks",
            ["user_id", "start_time", "end_time"],
            unique=False,
        )


def downgrade() -> None:
    if "ix_time_blocks_user_window" in _existing_index_names("time_blocks"):
        op.drop_index("ix_time_blocks_user_window", table_name="time_blocks")
    if "ix_tasks_user_status_deadline" in _existing_index_names("tasks"):
        op.drop_index("ix_tasks_user_status_deadline", table_name="tasks")
