"""PostgreSQL tests for source-bound step annotation proposals."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import selectinload

from api.v1.recipes import (
    _get_or_create_ingredient,
    create_recipe,
    delete_recipe,
    get_recipe,
    update_recipe,
)
from crud.step_annotation_proposals import (
    CompletionOutcome,
    ProposalVersions,
    complete_proposal_if_current,
    enqueue_pending_proposal,
    get_current_proposals,
    lock_recipe_for_source_change,
    purge_expired_proposals,
    sync_recipe_source_binding,
)
from crud.step_annotation_source import CONTRACT_VERSION, load_current_source
from models.base import Base
from models.ingredient_names import Ingredient
from models.recipe_ingredients import RecipeIngredient
from models.recipes_names import Recipe
from models.step_annotation_proposals import StepAnnotationProposal
from models.users import User
from schemas.recipes import RecipeCreate, RecipeUpdate
from scripts import backfill_embeddings as backfill


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("PANTRYPILOT_TEST_POSTGRES_URL"),
        reason="PANTRYPILOT_TEST_POSTGRES_URL is required for PostgreSQL tests",
    ),
]

VERSIONS = ProposalVersions(
    contract_version=CONTRACT_VERSION,
    prompt_version="prompt-1",
    model_config_version="model-1",
)
INGREDIENTS = [
    {"name": "flour", "quantity_value": 2, "quantity_unit": "cup"},
    {"name": "milk", "quantity_value": 0.1, "quantity_unit": "cup"},
    {"name": "salt", "quantity_value": None, "quantity_unit": None},
]


@dataclass
class Env:
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    user: User
    other_user: User


@pytest_asyncio.fixture
async def env() -> AsyncIterator[Env]:
    url = os.environ["PANTRYPILOT_TEST_POSTGRES_URL"]
    schema = f"step_annotations_{uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    engine = create_async_engine(
        url,
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync_connection: Base.metadata.create_all(
                    sync_connection, checkfirst=False
                )
            )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        user_id, other_id = uuid4(), uuid4()
        async with sessions() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        username="annotation-owner",
                        email="annotation-owner@example.com",
                        hashed_password="test",
                    ),
                    User(
                        id=other_id,
                        username="annotation-other",
                        email="annotation-other@example.com",
                        hashed_password="test",
                    ),
                ]
            )
            await session.commit()
        with (
            patch(
                "api.v1.recipes.check_recipe_duplicate",
                AsyncMock(return_value={"exact_match": None, "is_duplicate": False}),
            ),
            patch(
                "api.v1.recipes.generate_recipe_embedding",
                AsyncMock(side_effect=RuntimeError("no provider in tests")),
            ),
        ):
            yield Env(
                engine=engine,
                sessions=sessions,
                user=cast(User, SimpleNamespace(id=user_id, is_admin=False)),
                other_user=cast(User, SimpleNamespace(id=other_id, is_admin=False)),
            )
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def _create(env: Env, ingredients: list[dict[str, Any]] | None = None) -> UUID:
    payload = RecipeCreate.model_validate(
        {
            "title": f"Pancakes {uuid4().hex[:8]}",
            "prep_time_minutes": 5,
            "cook_time_minutes": 10,
            "serving_min": 2,
            "instructions": ["Whisk the flour and milk.", "Cook the batter."],
            "category": "breakfast",
            "ingredients": ingredients if ingredients is not None else INGREDIENTS,
        }
    )
    async with env.sessions() as session:
        response = await create_recipe(payload, session, env.user)
    assert response.data is not None
    return response.data.id


async def _update(env: Env, recipe_id: UUID, **changes: Any) -> None:
    async with env.sessions() as session:
        await update_recipe(
            recipe_id, RecipeUpdate.model_validate(changes), session, env.user
        )


async def _enqueue(env: Env, recipe_id: UUID) -> StepAnnotationProposal:
    async with env.sessions() as session:
        owner = await lock_recipe_for_source_change(session, recipe_id)
        assert owner is not None
        source = await sync_recipe_source_binding(session, recipe_id)
        assert source is not None
        proposal = await enqueue_pending_proposal(
            session,
            user_id=owner,
            recipe_id=recipe_id,
            source=source,
            versions=VERSIONS,
        )
        await session.commit()
    return proposal


async def _claim(env: Env, proposal_id: UUID) -> UUID:
    token = uuid4()
    async with env.sessions() as session:
        proposal = await session.get(StepAnnotationProposal, proposal_id)
        assert proposal is not None
        proposal.processing_status = "processing"
        proposal.claim_token = token
        await session.commit()
    return token


async def _reload(env: Env, proposal_id: UUID) -> StepAnnotationProposal | None:
    async with env.sessions() as session:
        return await session.get(StepAnnotationProposal, proposal_id)


async def test_metadata_and_identical_edits_keep_proposals_current(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)

    await _update(env, recipe_id, title="Renamed pancakes", description="Fluffy")
    await _update(env, recipe_id, ingredients=INGREDIENTS)

    current = await _reload(env, proposal.id)
    assert current is not None
    assert current.superseded_at is None
    assert current.processing_status == "queued"
    async with env.sessions() as session:
        source = await load_current_source(session, recipe_id)
    assert source is not None
    assert source.fingerprint == proposal.source_fingerprint
    assert source.snapshot["ingredients"][1]["quantity"] == "0.1"


async def test_recipe_read_and_resave_keeps_empty_prep_approval(env: Env) -> None:
    recipe_id = await _create(env, [INGREDIENTS[0]])
    async with env.sessions() as session:
        ingredient = (
            await session.execute(
                select(RecipeIngredient).where(RecipeIngredient.recipe_id == recipe_id)
            )
        ).scalar_one()
        ingredient.prep = {"method": None, "size_descriptor": "", "size_unit": "large"}
        await session.commit()

    proposal = await _enqueue(env, recipe_id)
    async with env.sessions() as session:
        row = await session.get(StepAnnotationProposal, proposal.id)
        assert row is not None
        row.processing_status = "completed"
        row.review_status = "approved"
        await session.commit()

    async with env.sessions() as session:
        response = await get_recipe(recipe_id, session, env.user)
    assert response.data is not None
    ingredients = [
        item.model_dump(exclude={"id"}) for item in response.data.ingredients
    ]
    assert ingredients[0]["prep"] == {"method": None, "size_descriptor": ""}
    await _update(env, recipe_id, title="Renamed pancakes", ingredients=ingredients)

    async with env.sessions() as session:
        current = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
    assert current is not None and current.approved is not None
    assert current.approved.id == proposal.id


async def test_title_edit_keeps_saved_ingredient_quantities_and_units(env: Env) -> None:
    recipe_id = await _create(env)
    exact_quantity = Decimal("0.1000000000000000055511151231")
    async with env.sessions() as session:
        ingredient = (
            await session.execute(
                select(RecipeIngredient).where(
                    RecipeIngredient.recipe_id == recipe_id,
                    RecipeIngredient.position == 1,
                )
            )
        ).scalar_one()
        ingredient.quantity_value = exact_quantity
        ingredient.quantity_unit = ""
        await session.commit()

    proposal = await _enqueue(env, recipe_id)
    async with env.sessions() as session:
        row = await session.get_one(StepAnnotationProposal, proposal.id)
        row.processing_status = "completed"
        row.review_status = "approved"
        await session.commit()
        response = await get_recipe(recipe_id, session, env.user)
    assert response.data is not None
    assert response.data.ingredients[1].quantity_value == 0.1
    assert [item.quantity_unit for item in response.data.ingredients] == [
        "cup",
        "",
        None,
    ]

    await _update(env, recipe_id, title="Renamed pancakes")

    async with env.sessions() as session:
        current = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
    assert current is not None and current.approved is not None
    assert current.approved.id == proposal.id
    assert current.source is not None
    ingredients = current.source.snapshot["ingredients"]
    assert ingredients[1]["quantity"] == str(exact_quantity)
    assert [item["unit"] for item in ingredients] == ["cup", "", None]


@pytest.mark.parametrize(
    "changes",
    [
        {"instructions": ["Cook the batter.", "Whisk the flour and milk."]},
        {"serving_max": 4},
        {"ingredients": [INGREDIENTS[1], INGREDIENTS[0], INGREDIENTS[2]]},
        {"ingredients": [{**INGREDIENTS[0], "quantity_value": 3}, *INGREDIENTS[1:]]},
    ],
    ids=["steps", "servings", "ingredient-order", "quantity"],
)
async def test_source_changes_supersede_and_cancel(
    env: Env, changes: dict[str, Any]
) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)

    await _update(env, recipe_id, **changes)

    stale = await _reload(env, proposal.id)
    assert stale is not None
    assert stale.superseded_at is not None
    assert stale.processing_status == "cancelled"
    async with env.sessions() as session:
        current = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
    assert current is not None
    assert current.latest is None and current.approved is None

    # Restoring the old content never revives the superseded row.
    await _update(env, recipe_id, ingredients=INGREDIENTS)
    replacement = await _enqueue(env, recipe_id)
    assert replacement.id != proposal.id


async def test_enqueue_rejects_non_owner_without_occupying_active_slot(
    env: Env,
) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        await lock_recipe_for_source_change(session, recipe_id)
        source = await sync_recipe_source_binding(session, recipe_id)
        assert source is not None
        with pytest.raises(PermissionError, match="owner"):
            await enqueue_pending_proposal(
                session,
                user_id=env.other_user.id,
                recipe_id=recipe_id,
                source=source,
                versions=VERSIONS,
            )
        await session.commit()

    proposal = await _enqueue(env, recipe_id)
    assert proposal.user_id == env.user.id
    async with env.sessions() as session:
        current = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
    assert current is not None and current.latest is not None
    assert current.latest.id == proposal.id


async def test_concurrent_enqueues_create_one_active_row(env: Env) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        source = await load_current_source(session, recipe_id)
    assert source is not None

    async with env.sessions() as first, env.sessions() as second:
        winner = await enqueue_pending_proposal(
            first,
            user_id=env.user.id,
            recipe_id=recipe_id,
            source=source,
            versions=VERSIONS,
        )
        racing = asyncio.create_task(
            enqueue_pending_proposal(
                second,
                user_id=env.user.id,
                recipe_id=recipe_id,
                source=source,
                versions=VERSIONS,
            )
        )
        await asyncio.sleep(0.2)
        assert not racing.done()
        await first.commit()
        loser = await asyncio.wait_for(racing, timeout=5)
        await second.commit()

    assert loser.id == winner.id
    async with env.sessions() as session:
        rows = (
            (
                await session.execute(
                    select(StepAnnotationProposal).where(
                        StepAnnotationProposal.recipe_id == recipe_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1


async def test_completion_outcomes(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    token = await _claim(env, proposal.id)

    async with env.sessions() as session:
        outcome = await complete_proposal_if_current(
            session, proposal_id=proposal.id, claim_token=uuid4(), payload={}
        )
        assert outcome is CompletionOutcome.LOST_CLAIM
    async with env.sessions() as session:
        outcome = await complete_proposal_if_current(
            session, proposal_id=proposal.id, claim_token=token, payload={"ok": 1}
        )
        await session.commit()
    assert outcome is CompletionOutcome.COMPLETED
    completed = await _reload(env, proposal.id)
    assert completed is not None
    assert completed.processing_status == "completed"
    assert completed.payload == {"ok": 1}
    assert completed.claim_token is None
    async with env.sessions() as session:
        outcome = await complete_proposal_if_current(
            session, proposal_id=proposal.id, claim_token=token, payload={}
        )
    assert outcome is CompletionOutcome.LOST_CLAIM

    async with env.sessions() as session:
        outcome = await complete_proposal_if_current(
            session, proposal_id=uuid4(), claim_token=token, payload={}
        )
    assert outcome is CompletionOutcome.MISSING


async def test_completion_waits_for_an_inflight_edit(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    token = await _claim(env, proposal.id)

    async with env.sessions() as editor, env.sessions() as worker:
        await lock_recipe_for_source_change(editor, recipe_id)
        recipe = await editor.get(Recipe, recipe_id)
        assert recipe is not None
        recipe.instructions = ["Edited while the worker ran."]
        await sync_recipe_source_binding(editor, recipe_id)

        completion = asyncio.create_task(
            complete_proposal_if_current(
                worker, proposal_id=proposal.id, claim_token=token, payload={}
            )
        )
        await asyncio.sleep(0.2)
        assert not completion.done()
        await editor.commit()
        outcome = await asyncio.wait_for(completion, timeout=5)
        await worker.commit()

    assert outcome is CompletionOutcome.STALE
    stale = await _reload(env, proposal.id)
    assert stale is not None
    assert stale.processing_status == "cancelled"
    assert stale.payload is None


async def test_edit_waits_for_an_inflight_completion(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    token = await _claim(env, proposal.id)

    async with env.sessions() as worker:
        outcome = await complete_proposal_if_current(
            worker, proposal_id=proposal.id, claim_token=token, payload={"ok": 1}
        )
        assert outcome is CompletionOutcome.COMPLETED
        edit = asyncio.create_task(
            _update(env, recipe_id, instructions=["Edited after completion."])
        )
        await asyncio.sleep(0.2)
        assert not edit.done()
        await worker.commit()
        await asyncio.wait_for(edit, timeout=5)

    completed = await _reload(env, proposal.id)
    assert completed is not None
    assert completed.processing_status == "completed"
    assert completed.superseded_at is not None


async def test_deleted_recipe_cascades_and_blocks_completion(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    token = await _claim(env, proposal.id)

    async with env.sessions() as session:
        await delete_recipe(recipe_id, session, env.user)

    assert await _reload(env, proposal.id) is None
    async with env.sessions() as session:
        outcome = await complete_proposal_if_current(
            session, proposal_id=proposal.id, claim_token=token, payload={}
        )
    assert outcome is CompletionOutcome.MISSING

    # With its recipes and ingredients gone, the owner can be deleted too.
    async with env.sessions() as session:
        await session.execute(
            delete(Ingredient).where(Ingredient.user_id == env.user.id)
        )
        await session.execute(delete(User).where(User.id == env.user.id))
        await session.commit()


async def test_owner_foreign_key_cascades(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    async with env.sessions() as session:
        row = await session.get(StepAnnotationProposal, proposal.id)
        assert row is not None
        row.user_id = env.other_user.id
        await session.commit()
    async with env.sessions() as session:
        owned = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
    assert owned is not None and owned.latest is None
    async with env.sessions() as session:
        await session.execute(delete(User).where(User.id == env.other_user.id))
        await session.commit()
    assert await _reload(env, proposal.id) is None


async def test_one_current_approval_per_recipe(env: Env) -> None:
    recipe_id = await _create(env)
    first = await _enqueue(env, recipe_id)
    async with env.sessions() as session:
        source = await load_current_source(session, recipe_id)
        assert source is not None
        second = StepAnnotationProposal(
            user_id=env.user.id,
            recipe_id=recipe_id,
            contract_version=CONTRACT_VERSION,
            prompt_version="prompt-2",
            model_config_version="model-1",
            source_fingerprint=source.fingerprint,
            source_snapshot=source.snapshot,
            processing_status="completed",
            review_status="approved",
        )
        session.add(second)
        row = await session.get(StepAnnotationProposal, first.id)
        assert row is not None
        row.processing_status = "completed"
        await session.commit()

    async with env.sessions() as session:
        row = await session.get(StepAnnotationProposal, first.id)
        assert row is not None
        row.review_status = "approved"
        with pytest.raises(
            IntegrityError, match="uq_step_annotation_proposals_current_approval"
        ):
            await session.commit()

    async with env.sessions() as session:
        row = await session.get(StepAnnotationProposal, first.id)
        assert row is not None
        row.processing_status = "failed"
        row.review_status = "approved"
        with pytest.raises(IntegrityError, match="review_requires_completed"):
            await session.commit()

    async with env.sessions() as session:
        current = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
        hidden = await get_current_proposals(
            session, user_id=env.other_user.id, recipe_id=recipe_id
        )
    assert current is not None and current.approved is not None
    assert current.approved.id == second.id
    assert hidden is None


async def test_purge_expires_old_completed_repeats_and_keeps_current_history(
    env: Env,
) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        source = await load_current_source(session, recipe_id)
    assert source is not None
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=30)
    old = now - timedelta(days=31)

    def row(**values: Any) -> StepAnnotationProposal:
        proposal_values: dict[str, Any] = {
            "user_id": env.user.id,
            "recipe_id": recipe_id,
            "contract_version": CONTRACT_VERSION,
            "prompt_version": f"prompt-{uuid4().hex[:6]}",
            "model_config_version": "model-1",
            "source_fingerprint": source.fingerprint,
            "source_snapshot": source.snapshot,
        }
        proposal_values.update(values)
        return StepAnnotationProposal(**proposal_values)

    repeat_key = {"prompt_version": "repeat"}
    active_key = {"prompt_version": "active"}
    rows = {
        "old_superseded": row(processing_status="completed", superseded_at=old),
        "new_superseded": row(processing_status="completed", superseded_at=now),
        "old_failed": row(processing_status="failed", updated_at=old),
        "old_cancelled": row(processing_status="cancelled", updated_at=old),
        "old_queued": row(processing_status="queued", updated_at=old),
        "old_processing": row(processing_status="processing", updated_at=old),
        "old_repeat": row(
            **repeat_key,
            processing_status="completed",
            created_at=old,
            updated_at=old,
        ),
        "repeat_at_cutoff": row(
            **repeat_key,
            processing_status="completed",
            created_at=old,
            updated_at=cutoff,
        ),
        "latest_repeat": row(
            **repeat_key,
            processing_status="completed",
            created_at=now,
            updated_at=now,
        ),
        "old_latest": row(
            prompt_version="old-latest",
            processing_status="completed",
            created_at=old,
            updated_at=old,
        ),
        "other_configuration": row(
            **repeat_key,
            model_config_version="model-2",
            processing_status="completed",
            created_at=old,
            updated_at=old,
        ),
        "old_approved": row(
            **repeat_key,
            processing_status="completed",
            review_status="approved",
            created_at=old,
            updated_at=old,
        ),
        "old_rejected": row(
            **repeat_key,
            processing_status="completed",
            review_status="rejected",
            created_at=old,
            updated_at=old,
        ),
        "old_with_newer_active": row(
            **active_key,
            processing_status="completed",
            created_at=old,
            updated_at=old,
        ),
        "newer_active": row(
            **active_key,
            processing_status="queued",
            created_at=now,
            updated_at=now,
        ),
    }
    async with env.sessions() as session:
        session.add_all(rows.values())
        await session.commit()
        deleted = await purge_expired_proposals(session, older_than=cutoff)
        await session.commit()

    assert deleted == 4
    for purged in (
        "old_superseded",
        "old_failed",
        "old_cancelled",
        "old_repeat",
    ):
        assert await _reload(env, rows[purged].id) is None
    for kept in (
        "new_superseded",
        "repeat_at_cutoff",
        "latest_repeat",
        "old_latest",
        "other_configuration",
        "old_approved",
        "old_rejected",
        "old_with_newer_active",
        "newer_active",
        "old_queued",
        "old_processing",
    ):
        assert await _reload(env, rows[kept].id) is not None


async def test_purge_skips_locked_completed_repeat(env: Env) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        source = await load_current_source(session, recipe_id)
    assert source is not None
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=30)
    old = now - timedelta(days=31)
    repeated = StepAnnotationProposal(
        id=UUID(int=1),
        user_id=env.user.id,
        recipe_id=recipe_id,
        contract_version=CONTRACT_VERSION,
        prompt_version="locked-repeat",
        model_config_version="model-1",
        source_fingerprint=source.fingerprint,
        source_snapshot=source.snapshot,
        processing_status="completed",
        created_at=old,
        updated_at=old,
    )
    latest = StepAnnotationProposal(
        id=UUID(int=2),
        user_id=env.user.id,
        recipe_id=recipe_id,
        contract_version=CONTRACT_VERSION,
        prompt_version="locked-repeat",
        model_config_version="model-1",
        source_fingerprint=source.fingerprint,
        source_snapshot=source.snapshot,
        processing_status="completed",
        created_at=old,
        updated_at=old,
    )
    async with env.sessions() as session:
        session.add_all((repeated, latest))
        await session.commit()

    async with env.sessions() as locker:
        async with locker.begin():
            await locker.execute(
                select(StepAnnotationProposal)
                .where(StepAnnotationProposal.id == repeated.id)
                .with_for_update()
            )
            async with env.sessions() as purger:
                deleted = await asyncio.wait_for(
                    purge_expired_proposals(purger, older_than=cutoff), timeout=5
                )
                await purger.commit()
            assert deleted == 0

    async with env.sessions() as purger:
        deleted = await purge_expired_proposals(purger, older_than=cutoff)
        await purger.commit()
    assert deleted == 1
    assert await _reload(env, repeated.id) is None
    assert await _reload(env, latest.id) is not None


async def test_ingredient_order_is_persisted(env: Env) -> None:
    recipe_id = await _create(env)
    reordered = [INGREDIENTS[2], INGREDIENTS[0]]
    await _update(env, recipe_id, ingredients=reordered)

    async with env.sessions() as session:
        recipe = (
            await session.execute(
                select(Recipe)
                .where(Recipe.id == recipe_id)
                .options(
                    selectinload(Recipe.recipeingredients).selectinload(
                        RecipeIngredient.ingredient
                    )
                )
            )
        ).scalar_one()
        source = await load_current_source(session, recipe_id)
    names = [ri.ingredient.ingredient_name for ri in recipe.recipeingredients]
    assert names == ["salt", "flour"]
    assert [ri.position for ri in recipe.recipeingredients] == [0, 1]
    assert source is not None
    assert [item["name"] for item in source.snapshot["ingredients"]] == names


async def test_embedding_refresh_holds_no_recipe_lock(env: Env) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    token = await _claim(env, proposal.id)
    embedding_started = asyncio.Event()
    release = asyncio.Event()

    async def slow_embedding(*_args: Any) -> tuple[str, list[float], str]:
        embedding_started.set()
        await release.wait()
        return "context", [0.0] * 768, "test-model"

    with patch("api.v1.recipes.generate_recipe_embedding", slow_embedding):
        edit = asyncio.create_task(_update(env, recipe_id, title="Renamed"))
        await asyncio.wait_for(embedding_started.wait(), timeout=5)
        async with env.sessions() as worker:
            outcome = await asyncio.wait_for(
                complete_proposal_if_current(
                    worker, proposal_id=proposal.id, claim_token=token, payload={}
                ),
                timeout=5,
            )
            await worker.commit()
        assert outcome is CompletionOutcome.COMPLETED
        async with env.sessions() as session:
            await asyncio.wait_for(
                delete_recipe(recipe_id, session, env.user), timeout=5
            )
        release.set()
        await asyncio.wait_for(edit, timeout=5)

    async with env.sessions() as session:
        assert await session.get(Recipe, recipe_id) is None


async def test_embedding_refresh_skips_a_superseded_edit(env: Env) -> None:
    recipe_id = await _create(env)
    calls = 0
    embedding_started = asyncio.Event()
    release = asyncio.Event()

    async def embedding(recipe: Recipe) -> tuple[str, list[float], str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            embedding_started.set()
            await release.wait()
        return recipe.name, [0.0] * 768, "test-model"

    with patch("api.v1.recipes.generate_recipe_embedding", embedding):
        first = asyncio.create_task(_update(env, recipe_id, title="First"))
        await asyncio.wait_for(embedding_started.wait(), timeout=5)
        await _update(env, recipe_id, title="Second")
        release.set()
        await asyncio.wait_for(first, timeout=5)

    async with env.sessions() as session:
        recipe = await session.get_one(Recipe, recipe_id)
        assert recipe.name == "Second"
        assert recipe.search_context == "Second"


async def test_unrepresentable_legacy_source_supersedes_and_still_saves(
    env: Env,
) -> None:
    recipe_id = await _create(env)
    proposal = await _enqueue(env, recipe_id)
    async with env.sessions() as session:
        await session.execute(
            text(
                "UPDATE recipe_ingredients SET quantity_value = 'Infinity' "
                "WHERE recipe_id = :recipe_id AND position = 0"
            ),
            {"recipe_id": recipe_id},
        )
        await session.commit()

    await _update(env, recipe_id, title="Still saveable")

    stale = await _reload(env, proposal.id)
    assert stale is not None
    assert stale.superseded_at is not None
    assert stale.processing_status == "cancelled"
    async with env.sessions() as session:
        current = await get_current_proposals(
            session, user_id=env.user.id, recipe_id=recipe_id
        )
    assert current is not None
    assert current.source is None
    assert current.approved is None
    assert current.latest is None


async def test_update_applies_to_state_committed_while_waiting(env: Env) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        original = (await session.get_one(Recipe, recipe_id)).name

    async with env.sessions() as editor:
        await lock_recipe_for_source_change(editor, recipe_id)
        recipe = await editor.get_one(Recipe, recipe_id)
        recipe.name = "Edited concurrently"
        await editor.flush()
        restore = asyncio.create_task(_update(env, recipe_id, title=original))
        await asyncio.sleep(0.2)
        assert not restore.done()
        await editor.commit()
        await asyncio.wait_for(restore, timeout=5)

    async with env.sessions() as session:
        assert (await session.get_one(Recipe, recipe_id)).name == original


@pytest.mark.parametrize(
    "second_edit",
    [
        {"instructions": ["Whisk everything.", "Cook the batter."]},
        {"instructions": ["Whisk the flour and milk. Cook the batter."]},
    ],
    ids=["instructions-only", "same-joined-text"],
)
async def test_embedding_refresh_follows_an_edit_that_makes_it_stale(
    env: Env, second_edit: dict[str, Any]
) -> None:
    recipe_id = await _create(env)
    calls = 0
    embedding_started = asyncio.Event()
    release = asyncio.Event()

    async def embedding(recipe: Recipe) -> tuple[str, list[float], str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            embedding_started.set()
            await release.wait()
        return repr(recipe.instructions), [0.0] * 768, "test-model"

    with patch("api.v1.recipes.generate_recipe_embedding", embedding):
        first = asyncio.create_task(_update(env, recipe_id, title="Renamed"))
        await asyncio.wait_for(embedding_started.wait(), timeout=5)
        await _update(env, recipe_id, **second_edit)
        release.set()
        await asyncio.wait_for(first, timeout=5)

    assert calls == 2
    async with env.sessions() as session:
        recipe = await session.get_one(Recipe, recipe_id)
        assert recipe.search_context == repr(second_edit["instructions"])


async def test_resave_retries_a_failed_embedding_refresh(env: Env) -> None:
    recipe_id = await _create(env)
    await _update(env, recipe_id, title="Renamed")

    async def embedding(recipe: Recipe) -> tuple[str, list[float], str]:
        return recipe.name, [0.0] * 768, "test-model"

    with patch("api.v1.recipes.generate_recipe_embedding", embedding):
        await _update(env, recipe_id, title="Renamed")

    async with env.sessions() as session:
        recipe = await session.get_one(Recipe, recipe_id)
        assert recipe.search_context == "Renamed"


@pytest.mark.parametrize("edit_result", [None, "published", "missing"])
async def test_backfill_only_publishes_for_current_inputs(
    env: Env, edit_result: str | None
) -> None:
    recipe_id = await _create(env)

    async def edit_embedding(recipe: Recipe) -> tuple[str, list[float], str]:
        if edit_result == "missing":
            raise RuntimeError("provider unavailable during edit")
        return recipe.name, [0.5] * 768, "edit-model"

    async def backfill_embedding(recipe: Recipe) -> tuple[str, list[float], str]:
        context = recipe.name
        if edit_result is not None:
            await asyncio.wait_for(_update(env, recipe_id, title="New revision"), 5)
        return context, [0.25] * 768, "backfill-model"

    with (
        patch.object(backfill, "AsyncSessionLocal", env.sessions),
        patch.object(backfill, "generate_recipe_embedding", backfill_embedding),
        patch.object(backfill, "reindex_embedding_index", AsyncMock()),
        patch.object(backfill, "DELAY_BETWEEN_BATCHES", 0),
        patch("api.v1.recipes.generate_recipe_embedding", edit_embedding),
    ):
        stats = await asyncio.wait_for(backfill.backfill_embeddings(), timeout=10)

    assert stats["processed"] == 1
    assert stats["skipped"] == int(edit_result is not None)
    assert stats["succeeded"] == int(edit_result is None)
    async with env.sessions() as session:
        recipe = await session.get_one(Recipe, recipe_id)
        if edit_result == "missing":
            assert recipe.embedding is None
            assert recipe.search_context is None
        else:
            assert recipe.search_context == recipe.name
            if edit_result == "published":
                assert recipe.embedding_model == "edit-model"
                assert recipe.embedding == [0.5] * 768
            else:
                assert recipe.embedding_model == "backfill-model"
                assert recipe.embedding == [0.25] * 768


@pytest.mark.parametrize(
    "changes",
    [
        {"title": "Renamed"},
        {"ingredients": [{"name": "oats"}, *INGREDIENTS[1:]]},
    ],
    ids=["title", "ingredient-name"],
)
async def test_cancelled_refresh_leaves_no_stale_embedding(
    env: Env, changes: dict[str, Any]
) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        recipe = await session.get_one(Recipe, recipe_id)
        recipe.embedding = [0.5] * 768
        recipe.embedding_model = "test-model"
        recipe.embedding_generated_at = datetime.now(UTC)
        recipe.search_context = "Old context"
        recipe.search_context_generated_at = recipe.embedding_generated_at
        await session.commit()

    with patch(
        "api.v1.recipes.generate_recipe_embedding",
        AsyncMock(side_effect=asyncio.CancelledError),
    ) as refresh:
        with pytest.raises(asyncio.CancelledError):
            await _update(env, recipe_id, **changes)
    refresh.assert_awaited_once()

    async with env.sessions() as session:
        response = await get_recipe(recipe_id, session, env.user)
        recipe = await session.get_one(Recipe, recipe_id)
        assert response.data is not None
        if "title" in changes:
            assert response.data.title == "Renamed"
        else:
            assert response.data.ingredients[0].name == "oats"
        assert recipe.embedding is None
        assert recipe.embedding_model is None
        assert recipe.embedding_generated_at is None
        assert recipe.search_context is None
        assert recipe.search_context_generated_at is None


async def test_current_proposals_wait_for_an_inflight_edit(env: Env) -> None:
    recipe_id = await _create(env)
    await _enqueue(env, recipe_id)

    async with env.sessions() as editor, env.sessions() as reader:
        await lock_recipe_for_source_change(editor, recipe_id)
        recipe = await editor.get_one(Recipe, recipe_id)
        recipe.instructions = ["Edited while the page loaded."]
        await editor.flush()
        await sync_recipe_source_binding(editor, recipe_id)
        lookup = asyncio.create_task(
            get_current_proposals(reader, user_id=env.user.id, recipe_id=recipe_id)
        )
        await asyncio.sleep(0.2)
        assert not lookup.done()
        await editor.commit()
        current = await asyncio.wait_for(lookup, timeout=5)

    assert current is not None
    assert current.source is not None
    assert current.latest is None
    assert current.approved is None


async def test_repeated_enqueues_on_one_connection(env: Env) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as session:
        ids = set()
        for _ in range(8):
            await lock_recipe_for_source_change(session, recipe_id)
            source = await sync_recipe_source_binding(session, recipe_id)
            assert source is not None
            proposal = await enqueue_pending_proposal(
                session,
                user_id=env.user.id,
                recipe_id=recipe_id,
                source=source,
                versions=VERSIONS,
            )
            ids.add(proposal.id)
        await session.commit()
    assert len(ids) == 1


async def test_enqueue_recovers_when_active_row_ends_after_conflict(
    env: Env,
) -> None:
    recipe_id = await _create(env)
    existing = await _enqueue(env, recipe_id)
    async with env.sessions() as session:
        await lock_recipe_for_source_change(session, recipe_id)
        source = await sync_recipe_source_binding(session, recipe_id)
        assert source is not None
        real_execute = session.execute
        failed = False

        async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal failed
            result = await real_execute(statement, *args, **kwargs)
            if not failed and getattr(statement, "is_insert", False):
                failed = True
                async with env.sessions() as worker:
                    row = await worker.get_one(StepAnnotationProposal, existing.id)
                    row.processing_status = "failed"
                    await worker.commit()
            return result

        with patch.object(session, "execute", execute):
            proposal = await enqueue_pending_proposal(
                session,
                user_id=env.user.id,
                recipe_id=recipe_id,
                source=source,
                versions=VERSIONS,
            )
        await session.commit()
    assert proposal.id != existing.id
    assert proposal.processing_status == "queued"


async def test_ingredient_conflict_keeps_earlier_changes(env: Env) -> None:
    recipe_id = await _create(env)
    async with env.sessions() as editor, env.sessions() as other:
        await lock_recipe_for_source_change(editor, recipe_id)
        recipe = await editor.get_one(Recipe, recipe_id)
        recipe.name = "Saffron rice"
        await editor.flush()
        other.add(
            Ingredient(id=uuid4(), user_id=env.user.id, ingredient_name="saffron")
        )
        await other.flush()
        create = asyncio.create_task(
            _get_or_create_ingredient(editor, "saffron", env.user.id)
        )
        await asyncio.sleep(0.2)
        assert not create.done()
        await other.commit()
        ingredient = await asyncio.wait_for(create, timeout=5)
        assert recipe.id == recipe_id
        await editor.commit()

    async with env.sessions() as session:
        assert (await session.get_one(Recipe, recipe_id)).name == "Saffron rice"
        assert ingredient.user_id == env.user.id
