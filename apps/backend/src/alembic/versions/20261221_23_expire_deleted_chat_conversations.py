"""Expire deleted conversation markers after creation authorizations expire.

Revision ID: 20261221_23
Revises: 20261221_22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "20261221_23"
down_revision: str | None = "20261221_22"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "deleted_chat_conversations",
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.add_column(
        "deleted_chat_conversations",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE deleted_chat_conversations SET expires_at = now() + interval '2 hours'"
    )
    op.alter_column("deleted_chat_conversations", "expires_at", nullable=False)
    op.create_index(
        "ix_deleted_chat_conversations_expires_at",
        "deleted_chat_conversations",
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_deleted_chat_conversations_expires_at",
        table_name="deleted_chat_conversations",
    )
    op.drop_column("deleted_chat_conversations", "expires_at")
    op.drop_column("deleted_chat_conversations", "deleted_at")
