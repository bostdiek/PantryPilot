"""Source-bound step ingredient annotation proposals.

Each row is one generation attempt for a recipe, bound to the fingerprint of the
exact source snapshot the model saw. Processing and review states are separate:
only a completed row can be approved or rejected, and a row stops being current
once ``superseded_at`` is set.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import CHAR, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import conv

from .base import Base


PROCESSING_QUEUED = "queued"
PROCESSING_PROCESSING = "processing"
PROCESSING_COMPLETED = "completed"
PROCESSING_FAILED = "failed"
PROCESSING_CANCELLED = "cancelled"
PROCESSING_STATUSES = (
    PROCESSING_QUEUED,
    PROCESSING_PROCESSING,
    PROCESSING_COMPLETED,
    PROCESSING_FAILED,
    PROCESSING_CANCELLED,
)
ACTIVE_PROCESSING_STATUSES = (PROCESSING_QUEUED, PROCESSING_PROCESSING)
TERMINAL_UNREVIEWABLE_STATUSES = (PROCESSING_FAILED, PROCESSING_CANCELLED)

REVIEW_UNREVIEWED = "unreviewed"
REVIEW_APPROVED = "approved"
REVIEW_REJECTED = "rejected"
REVIEW_STATUSES = (REVIEW_UNREVIEWED, REVIEW_APPROVED, REVIEW_REJECTED)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({quoted})"


class StepAnnotationProposal(Base):
    __tablename__ = "recipe_step_annotation_proposals"
    __table_args__ = (
        sa.CheckConstraint(
            _in_list("processing_status", PROCESSING_STATUSES),
            name=conv("ck_step_annotation_proposals_processing_status"),
        ),
        sa.CheckConstraint(
            _in_list("review_status", REVIEW_STATUSES),
            name=conv("ck_step_annotation_proposals_review_status"),
        ),
        sa.CheckConstraint(
            "review_status = 'unreviewed' OR processing_status = 'completed'",
            name=conv("ck_step_annotation_proposals_review_requires_completed"),
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name=conv("ck_step_annotation_proposals_attempt_count"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    recipe_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("recipe_names.id", ondelete="CASCADE"),
        nullable=False,
    )
    contract_version: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    model_config_version: Mapped[str] = mapped_column(String(128), nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    source_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    processing_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=PROCESSING_QUEUED,
        server_default=sa.text("'queued'"),
    )
    review_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=REVIEW_UNREVIEWED,
        server_default=sa.text("'unreviewed'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    claim_token: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    superseded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


ACTIVE_PROPOSAL_INDEX_COLUMNS = (
    StepAnnotationProposal.recipe_id,
    StepAnnotationProposal.source_fingerprint,
    StepAnnotationProposal.contract_version,
    StepAnnotationProposal.prompt_version,
    StepAnnotationProposal.model_config_version,
)
# Literal SQL so ON CONFLICT can infer the partial index. With bound
# parameters, PostgreSQL can't match the predicate once it switches to a
# generic plan for a prepared statement.
ACTIVE_PROPOSAL_INDEX_PREDICATE = sa.text(
    "processing_status IN ('queued', 'processing') AND superseded_at IS NULL"
)
ACTIVE_PROPOSAL_INDEX_WHERE = sa.and_(
    StepAnnotationProposal.processing_status.in_(ACTIVE_PROCESSING_STATUSES),
    StepAnnotationProposal.superseded_at.is_(None),
)

sa.Index(
    "uq_step_annotation_proposals_active",
    *ACTIVE_PROPOSAL_INDEX_COLUMNS,
    unique=True,
    postgresql_where=ACTIVE_PROPOSAL_INDEX_WHERE,
)
sa.Index(
    "uq_step_annotation_proposals_current_approval",
    StepAnnotationProposal.recipe_id,
    unique=True,
    postgresql_where=sa.and_(
        StepAnnotationProposal.review_status == REVIEW_APPROVED,
        StepAnnotationProposal.superseded_at.is_(None),
    ),
)
sa.Index(
    "ix_step_annotation_proposals_user_recipe",
    StepAnnotationProposal.user_id,
    StepAnnotationProposal.recipe_id,
)
sa.Index(
    "ix_step_annotation_proposals_recipe_source",
    *ACTIVE_PROPOSAL_INDEX_COLUMNS,
    StepAnnotationProposal.created_at,
    StepAnnotationProposal.id,
)
sa.Index(
    "ix_step_annotation_proposals_ready",
    StepAnnotationProposal.next_attempt_at,
    postgresql_where=sa.and_(
        StepAnnotationProposal.processing_status == PROCESSING_QUEUED,
        StepAnnotationProposal.superseded_at.is_(None),
    ),
)
sa.Index(
    "ix_step_annotation_proposals_superseded_at",
    StepAnnotationProposal.superseded_at,
    postgresql_where=StepAnnotationProposal.superseded_at.is_not(None),
)
