"""Persist ingredient order and source-bound step annotation proposals.

Adds ``recipe_ingredients.position`` so the snapshot's ``i1..iN`` refs follow
the saved list order, and creates ``recipe_step_annotation_proposals``. Each
proposal row is bound to the fingerprint of the exact source snapshot the
model saw. Partial unique indexes allow one active job per recipe, source, and
configuration, and one current approval per recipe.

The upgrade makes no provider calls and changes no instruction or ingredient
values. Existing rows get a position from their physical order, which matches
the unspecified order the application returned before.

Downgrade drops the proposal table, which permanently deletes all proposal
history, and removes the ``position`` column.

Revision ID: 20261222_24
Revises: 20261221_23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20261222_24"
down_revision: str | None = "20261221_23"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "recipe_step_annotation_proposals"
_ACTIVE_WHERE = (
    "processing_status IN ('queued', 'processing') AND superseded_at IS NULL"
)


def upgrade() -> None:
    op.add_column(
        "recipe_ingredients",
        sa.Column("position", sa.Integer(), nullable=True),
    )
    op.execute(
        """
        UPDATE recipe_ingredients AS ri
        SET position = ordered.rn
        FROM (
            SELECT id, ROW_NUMBER() OVER (
                PARTITION BY recipe_id ORDER BY ctid
            ) - 1 AS rn
            FROM recipe_ingredients
        ) AS ordered
        WHERE ri.id = ordered.id
        """
    )
    op.alter_column(
        "recipe_ingredients",
        "position",
        nullable=False,
        server_default=sa.text("0"),
    )
    op.create_index(
        "ix_recipe_ingredients_recipe_position",
        "recipe_ingredients",
        ["recipe_id", "position"],
    )

    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("recipe_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("contract_version", sa.String(32), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("model_config_version", sa.String(128), nullable=False),
        sa.Column("source_fingerprint", sa.CHAR(64), nullable=False),
        sa.Column("source_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=True),
        sa.Column(
            "processing_status",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
        sa.Column(
            "review_status",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'unreviewed'"),
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_recipe_step_annotation_proposals"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_recipe_step_annotation_proposals_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["recipe_id"],
            ["recipe_names.id"],
            name="fk_recipe_step_annotation_proposals_recipe_id_recipe_names",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "processing_status IN "
            "('queued', 'processing', 'completed', 'failed', 'cancelled')",
            name="ck_step_annotation_proposals_processing_status",
        ),
        sa.CheckConstraint(
            "review_status IN ('unreviewed', 'approved', 'rejected')",
            name="ck_step_annotation_proposals_review_status",
        ),
        sa.CheckConstraint(
            "review_status = 'unreviewed' OR processing_status = 'completed'",
            name="ck_step_annotation_proposals_review_requires_completed",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_step_annotation_proposals_attempt_count",
        ),
    )
    op.create_index(
        "uq_step_annotation_proposals_active",
        _TABLE,
        [
            "recipe_id",
            "source_fingerprint",
            "contract_version",
            "prompt_version",
            "model_config_version",
        ],
        unique=True,
        postgresql_where=sa.text(_ACTIVE_WHERE),
    )
    op.create_index(
        "uq_step_annotation_proposals_current_approval",
        _TABLE,
        ["recipe_id"],
        unique=True,
        postgresql_where=sa.text(
            "review_status = 'approved' AND superseded_at IS NULL"
        ),
    )
    op.create_index(
        "ix_step_annotation_proposals_user_recipe",
        _TABLE,
        ["user_id", "recipe_id"],
    )
    op.create_index(
        "ix_step_annotation_proposals_recipe_source",
        _TABLE,
        [
            "recipe_id",
            "source_fingerprint",
            "contract_version",
            "prompt_version",
            "model_config_version",
            "created_at",
            "id",
        ],
    )
    op.create_index(
        "ix_step_annotation_proposals_ready",
        _TABLE,
        ["next_attempt_at"],
        postgresql_where=sa.text(
            "processing_status = 'queued' AND superseded_at IS NULL"
        ),
    )
    op.create_index(
        "ix_step_annotation_proposals_superseded_at",
        _TABLE,
        ["superseded_at"],
        postgresql_where=sa.text("superseded_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_step_annotation_proposals_superseded_at", table_name=_TABLE)
    op.drop_index("ix_step_annotation_proposals_ready", table_name=_TABLE)
    op.drop_index("ix_step_annotation_proposals_recipe_source", table_name=_TABLE)
    op.drop_index("ix_step_annotation_proposals_user_recipe", table_name=_TABLE)
    op.drop_index("uq_step_annotation_proposals_current_approval", table_name=_TABLE)
    op.drop_index("uq_step_annotation_proposals_active", table_name=_TABLE)
    op.drop_table(_TABLE)
    op.drop_index(
        "ix_recipe_ingredients_recipe_position", table_name="recipe_ingredients"
    )
    op.drop_column("recipe_ingredients", "position")
