"""Lifecycle of source-bound step annotation proposals.

Every proposal is bound to the fingerprint of the snapshot its model saw. These
helpers keep that binding honest with one lock protocol:

* **Recipe first.** Any transaction that changes recipe source, approves or
  rejects a proposal, or completes one locks the ``recipe_names`` row with
  ``SELECT ... FOR UPDATE`` before touching proposal or ingredient rows.
  Claims, retries, failures, and the retention purge lock only proposal rows
  and never wait for a recipe afterwards, so the two locks can't deadlock.
* **Workers hold no lock during provider I/O.** A worker claims a queued row
  with ``FOR UPDATE SKIP LOCKED`` in its own short transaction, sets
  ``processing_status``, ``claim_token``, ``claimed_at``, and
  ``lease_expires_at``, and commits before calling the provider. It then
  calls :func:`complete_proposal_if_current` in a new transaction.
* **Conditional completion.** A result is stored only while the claim still
  holds and the recipe's live fingerprint still equals the row's.
* **Transactional invalidation.** Every recipe save calls
  :func:`sync_recipe_source_binding` before it commits, so a changed source
  supersedes older rows in the same transaction. Supersession is permanent:
  restoring earlier content doesn't make an old row current again.
* **Approval.** A review write locks the recipe, checks the row's fingerprint
  against :func:`get_current_proposals`, supersedes any earlier current
  approval, and then approves. The partial unique index
  ``uq_step_annotation_proposals_current_approval`` rejects a second current
  approval.

Callers own the commit. No helper commits or rolls back.
"""

from __future__ import annotations

import enum
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, case, delete, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from crud.step_annotation_source import CurrentSource, load_current_source
from models.recipes_names import Recipe
from models.step_annotation_proposals import (
    ACTIVE_PROCESSING_STATUSES,
    ACTIVE_PROPOSAL_INDEX_COLUMNS,
    ACTIVE_PROPOSAL_INDEX_PREDICATE,
    ACTIVE_PROPOSAL_INDEX_WHERE,
    PROCESSING_CANCELLED,
    PROCESSING_COMPLETED,
    PROCESSING_PROCESSING,
    REVIEW_APPROVED,
    REVIEW_UNREVIEWED,
    TERMINAL_UNREVIEWABLE_STATUSES,
    StepAnnotationProposal,
)


logger = logging.getLogger(__name__)

_ENQUEUE_ATTEMPTS = 3


@dataclass(frozen=True)
class ProposalVersions:
    """The configuration a proposal was generated with."""

    contract_version: str
    prompt_version: str
    model_config_version: str


class CompletionOutcome(enum.StrEnum):
    """Result of :func:`complete_proposal_if_current`."""

    COMPLETED = "completed"
    STALE = "stale"
    LOST_CLAIM = "lost_claim"
    MISSING = "missing"


@dataclass(frozen=True)
class CurrentProposals:
    """The proposals of a recipe that match its live source.

    ``source`` is ``None`` when the saved source can't be snapshotted, for
    example a legacy infinite quantity. No proposal is current then.
    """

    source: CurrentSource | None
    approved: StepAnnotationProposal | None
    latest: StepAnnotationProposal | None


async def lock_recipe_for_source_change(
    db: AsyncSession, recipe_id: uuid.UUID
) -> uuid.UUID | None:
    """Lock the recipe row and return its owner id, or ``None`` if missing.

    Take this lock before reading or writing proposal rows for the recipe.
    """
    result = await db.execute(
        select(Recipe.user_id).where(Recipe.id == recipe_id).with_for_update()
    )
    return result.scalar_one_or_none()


async def sync_recipe_source_binding(
    db: AsyncSession, recipe_id: uuid.UUID
) -> CurrentSource | None:
    """Supersede proposals whose source no longer matches the saved recipe.

    Precondition: the caller holds the recipe lock and has applied every source
    change in this transaction. Active rows that are superseded become
    ``cancelled``. Returns the live source, or ``None`` when the recipe is gone
    or its saved source can't be represented, for example a legacy infinite
    quantity. In that case every current row is superseded.
    """
    try:
        source = await load_current_source(db, recipe_id)
    except ValueError:
        logger.warning(
            "Recipe %s has a source that can't be snapshotted; "
            "superseding its step annotation proposals",
            recipe_id,
        )
        await _supersede(db, StepAnnotationProposal.recipe_id == recipe_id)
        return None
    if source is None:
        return None
    await _supersede(
        db,
        StepAnnotationProposal.recipe_id == recipe_id,
        StepAnnotationProposal.source_fingerprint != source.fingerprint,
    )
    return source


async def _supersede(db: AsyncSession, *criteria: ColumnElement[bool]) -> None:
    now = datetime.now(UTC)
    await db.execute(
        update(StepAnnotationProposal)
        .where(*criteria, StepAnnotationProposal.superseded_at.is_(None))
        .values(
            processing_status=case(
                (
                    StepAnnotationProposal.processing_status.in_(
                        ACTIVE_PROCESSING_STATUSES
                    ),
                    PROCESSING_CANCELLED,
                ),
                else_=StepAnnotationProposal.processing_status,
            ),
            superseded_at=now,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )


async def enqueue_pending_proposal(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    recipe_id: uuid.UUID,
    source: CurrentSource,
    versions: ProposalVersions,
) -> StepAnnotationProposal:
    """Return the active proposal for this source and configuration.

    Inserts a queued row unless one already exists, so concurrent callers never
    create duplicates. Precondition: the caller holds the recipe lock and
    ``source`` came from :func:`sync_recipe_source_binding` in this transaction.
    Only the locked recipe's owner can enqueue work. A worker can still mark
    the active row failed without the recipe lock, so the insert is retried.
    """
    if await lock_recipe_for_source_change(db, recipe_id) != user_id:
        raise PermissionError("Only the recipe owner can enqueue a proposal")

    for _ in range(_ENQUEUE_ATTEMPTS):
        proposal = await _insert_or_get_active(
            db, user_id=user_id, recipe_id=recipe_id, source=source, versions=versions
        )
        if proposal is not None:
            return proposal
    raise RuntimeError(f"Couldn't enqueue a proposal for recipe {recipe_id}")


async def _insert_or_get_active(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    recipe_id: uuid.UUID,
    source: CurrentSource,
    versions: ProposalVersions,
) -> StepAnnotationProposal | None:
    now = datetime.now(UTC)
    inserted = await db.execute(
        pg_insert(StepAnnotationProposal)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            recipe_id=recipe_id,
            contract_version=versions.contract_version,
            prompt_version=versions.prompt_version,
            model_config_version=versions.model_config_version,
            source_fingerprint=source.fingerprint,
            source_snapshot=source.snapshot,
            next_attempt_at=now,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=list(ACTIVE_PROPOSAL_INDEX_COLUMNS),
            index_where=ACTIVE_PROPOSAL_INDEX_PREDICATE,
        )
        .returning(StepAnnotationProposal.id)
    )
    inserted_id = inserted.scalar_one_or_none()
    if inserted_id is not None:
        return await db.get_one(StepAnnotationProposal, inserted_id)
    result = await db.execute(
        select(StepAnnotationProposal).where(
            StepAnnotationProposal.recipe_id == recipe_id,
            StepAnnotationProposal.source_fingerprint == source.fingerprint,
            StepAnnotationProposal.contract_version == versions.contract_version,
            StepAnnotationProposal.prompt_version == versions.prompt_version,
            StepAnnotationProposal.model_config_version
            == versions.model_config_version,
            ACTIVE_PROPOSAL_INDEX_WHERE,
        )
    )
    return result.scalar_one_or_none()


async def complete_proposal_if_current(
    db: AsyncSession,
    *,
    proposal_id: uuid.UUID,
    claim_token: uuid.UUID,
    payload: dict[str, Any],
) -> CompletionOutcome:
    """Store a generation result only if the claim and source still hold.

    Locks the recipe, then the proposal. A row whose source changed is
    superseded and reported as ``stale``. Call this in a transaction opened
    after provider I/O finished.
    """
    recipe_id = (
        await db.execute(
            select(StepAnnotationProposal.recipe_id).where(
                StepAnnotationProposal.id == proposal_id
            )
        )
    ).scalar_one_or_none()
    if recipe_id is None:
        return CompletionOutcome.MISSING
    if await lock_recipe_for_source_change(db, recipe_id) is None:
        return CompletionOutcome.MISSING

    proposal = (
        await db.execute(
            select(StepAnnotationProposal)
            .where(StepAnnotationProposal.id == proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if proposal is None:
        return CompletionOutcome.MISSING
    if proposal.superseded_at is not None:
        # Supersession only happens when the recipe source changed.
        return CompletionOutcome.STALE
    if (
        proposal.processing_status != PROCESSING_PROCESSING
        or proposal.claim_token != claim_token
    ):
        return CompletionOutcome.LOST_CLAIM

    try:
        source = await load_current_source(db, recipe_id)
    except ValueError:
        source = None
    now = datetime.now(UTC)
    # Saves supersede rows before this point, so this only catches a source
    # changed outside the save hook. The recipe is locked, so a missing source
    # means it can't be snapshotted.
    if source is None or source.fingerprint != proposal.source_fingerprint:
        proposal.processing_status = PROCESSING_CANCELLED
        proposal.superseded_at = now
        proposal.updated_at = now
        await db.flush()
        return CompletionOutcome.STALE

    proposal.processing_status = PROCESSING_COMPLETED
    proposal.payload = payload
    proposal.completed_at = now
    proposal.claim_token = None
    proposal.lease_expires_at = None
    proposal.updated_at = now
    await db.flush()
    return CompletionOutcome.COMPLETED


async def get_current_proposals(
    db: AsyncSession, *, user_id: uuid.UUID, recipe_id: uuid.UUID
) -> CurrentProposals | None:
    """Return the owner's current proposals for a recipe.

    Returns ``None`` when the recipe doesn't exist or isn't owned by
    ``user_id``. Only rows bound to the live fingerprint and not superseded are
    returned. When the saved source can't be snapshotted, no row is current.
    A shared recipe lock keeps the source and both rows from one committed
    state. Take the exclusive recipe lock first when the result guards a write.
    """
    owner_id = (
        await db.execute(
            select(Recipe.user_id)
            .where(Recipe.id == recipe_id)
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if owner_id != user_id:
        return None
    try:
        source = await load_current_source(db, recipe_id)
    except ValueError:
        return CurrentProposals(source=None, approved=None, latest=None)
    if source is None:
        return None

    current = (
        StepAnnotationProposal.recipe_id == recipe_id,
        StepAnnotationProposal.user_id == user_id,
        StepAnnotationProposal.superseded_at.is_(None),
        StepAnnotationProposal.source_fingerprint == source.fingerprint,
    )
    approved = (
        await db.execute(
            select(StepAnnotationProposal).where(
                *current, StepAnnotationProposal.review_status == REVIEW_APPROVED
            )
        )
    ).scalar_one_or_none()
    latest = (
        await db.execute(
            select(StepAnnotationProposal)
            .where(*current)
            .order_by(
                StepAnnotationProposal.created_at.desc(),
                StepAnnotationProposal.id.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return CurrentProposals(source=source, approved=approved, latest=latest)


async def purge_expired_proposals(db: AsyncSession, *, older_than: datetime) -> int:
    """Delete proposal history that can no longer become current.

    Removes rows superseded before ``older_than`` and failed or cancelled rows
    last updated before it. It also removes old completed, unreviewed repeats
    when a newer unreviewed completion exists for the same source and
    configuration. The newest unreviewed completion and non-superseded reviewed
    rows are kept. Rows locked by a concurrent save or review are skipped until
    the next run. Returns the number of rows deleted.
    """
    newer = aliased(StepAnnotationProposal)
    has_newer_unreviewed_completion = (
        select(newer.id)
        .where(
            newer.recipe_id == StepAnnotationProposal.recipe_id,
            newer.source_fingerprint == StepAnnotationProposal.source_fingerprint,
            newer.contract_version == StepAnnotationProposal.contract_version,
            newer.prompt_version == StepAnnotationProposal.prompt_version,
            newer.model_config_version == StepAnnotationProposal.model_config_version,
            newer.processing_status == PROCESSING_COMPLETED,
            newer.review_status == REVIEW_UNREVIEWED,
            newer.superseded_at.is_(None),
            tuple_(newer.created_at, newer.id)
            > tuple_(StepAnnotationProposal.created_at, StepAnnotationProposal.id),
        )
        .exists()
    )
    expired = (
        select(StepAnnotationProposal.id)
        .where(
            or_(
                StepAnnotationProposal.superseded_at < older_than,
                (
                    StepAnnotationProposal.processing_status.in_(
                        TERMINAL_UNREVIEWABLE_STATUSES
                    )
                )
                & (StepAnnotationProposal.updated_at < older_than),
                (
                    (StepAnnotationProposal.processing_status == PROCESSING_COMPLETED)
                    & (StepAnnotationProposal.review_status == REVIEW_UNREVIEWED)
                    & StepAnnotationProposal.superseded_at.is_(None)
                    & (StepAnnotationProposal.updated_at < older_than)
                    & has_newer_unreviewed_completion
                ),
            )
        )
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(
        delete(StepAnnotationProposal)
        .where(StepAnnotationProposal.id.in_(expired.scalar_subquery()))
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)
