#!/usr/bin/env python3
"""Backfill embeddings for existing recipes with progress tracking.

Supports:
- Backfilling recipes without embeddings
- Re-embedding all recipes (--force-all)
- Re-embedding recipes with outdated models (--outdated-model)
- Automatic REINDEX after bulk updates
"""

import asyncio
import logging
import sys
from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dependencies.db import AsyncSessionLocal
from models.recipe_ingredients import RecipeIngredient
from models.recipes_names import Recipe
from services.ai.model_factory import get_current_embedding_model_name
from services.embedding_service import (
    generate_recipe_embedding,
    publish_recipe_embedding,
    recipe_embedding_inputs,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

BATCH_SIZE = 10
DELAY_BETWEEN_BATCHES = 1.0  # seconds
DELAY_ON_RATE_LIMIT = 30.0  # seconds
MAX_RETRIES = 3


async def get_pending_count(
    session,
    force_all: bool = False,
    outdated_model: str | None = None,
    no_model_recorded: bool = False,
) -> int:
    """Get count of recipes needing embeddings."""
    if force_all:
        # Count all recipes
        result = await session.execute(select(func.count(Recipe.id)))
    elif no_model_recorded:
        # Count recipes with embeddings but no model recorded
        result = await session.execute(
            select(func.count(Recipe.id)).where(
                and_(
                    Recipe.embedding.isnot(None),
                    Recipe.embedding_model.is_(None),
                )
            )
        )
    elif outdated_model:
        # Count recipes with specific outdated model or no model recorded
        result = await session.execute(
            select(func.count(Recipe.id)).where(
                or_(
                    Recipe.embedding_model == outdated_model,
                    Recipe.embedding_model.is_(None),
                )
            )
        )
    else:
        # Count recipes without embeddings
        result = await session.execute(
            select(func.count(Recipe.id)).where(Recipe.embedding.is_(None))
        )
    return result.scalar() or 0


async def get_outdated_model_stats(session) -> dict[str, int]:
    """Get counts of recipes by embedding model."""
    current_model = get_current_embedding_model_name()
    stats = {"current_model": current_model}

    # Group by embedding_model
    result = await session.execute(
        select(Recipe.embedding_model, func.count(Recipe.id))
        .where(Recipe.embedding.isnot(None))
        .group_by(Recipe.embedding_model)
    )
    for model, count in result.all():
        model_key = model if model else "(no model recorded)"
        stats[model_key] = count

    return stats


async def reindex_embedding_index(session) -> None:
    """Reindex the embedding vector index for optimal search performance.

    Note: Using non-concurrent REINDEX as CONCURRENTLY requires running outside
    a transaction block. This will lock the index during reindexing but ensures
    compatibility with the session context.
    """
    logger.info("🔄 Reindexing embedding vector index...")
    try:
        await session.execute(text("REINDEX INDEX idx_recipe_names_embedding"))
        logger.info("✅ Embedding index reindexed successfully")
    except Exception as e:
        logger.warning(f"⚠️ Failed to reindex (may not exist yet): {e}")


def _build_where_clause(
    force_all: bool, outdated_model: str | None, no_model_recorded: bool
):
    """Build the WHERE clause based on processing mode."""
    if force_all:
        return True  # All recipes
    if no_model_recorded:
        # Only recipes with embeddings but no model recorded
        return and_(Recipe.embedding.isnot(None), Recipe.embedding_model.is_(None))
    if outdated_model:
        return or_(
            Recipe.embedding_model == outdated_model,
            Recipe.embedding_model.is_(None),
        )
    return Recipe.embedding.is_(None)


async def _process_single_recipe(
    session: AsyncSession, recipe: Recipe, stats: dict, processed: int
) -> None:
    """Generate with retries, then conditionally publish in a short transaction."""
    recipe_id = recipe.id
    name = recipe.name
    expected_inputs = recipe_embedding_inputs(recipe, recipe.recipeingredients)
    for attempt in range(MAX_RETRIES):
        try:
            generated = await generate_recipe_embedding(recipe)
            break
        except Exception as e:
            if "rate" in str(e).lower() and attempt < MAX_RETRIES - 1:
                logger.warning(f"⏳ Rate limited, waiting {DELAY_ON_RATE_LIMIT}s...")
                await asyncio.sleep(DELAY_ON_RATE_LIMIT)
            else:
                stats["failed"] += 1
                logger.error(f"✗ Failed: {name} - {e}")
                return
    else:
        return

    published = await publish_recipe_embedding(
        session, recipe_id, expected_inputs, generated
    )
    await session.commit()
    if not published:
        stats["skipped"] += 1
        logger.info(
            "Skipped recipe %s: embedding inputs changed or recipe was deleted",
            recipe_id,
        )
        return
    stats["succeeded"] += 1
    remaining = stats["total_pending"] - processed
    logger.info(
        f"✓ [{processed}/{stats['total_pending']}] "
        f"{name[:40]}... ({remaining} remaining)"
    )


async def backfill_embeddings(
    dry_run: bool = False,
    limit: int | None = None,
    force_all: bool = False,
    outdated_model: str | None = None,
    no_model_recorded: bool = False,
) -> dict:
    """Backfill embeddings for recipes.

    Args:
        dry_run: If True, don't actually update the database
        limit: Maximum number of recipes to process (None for all)
        force_all: If True, regenerate embeddings for ALL recipes
        outdated_model: If set, only update recipes with this model name
        no_model_recorded: If True, only update recipes with embeddings but
            no model recorded

    Returns:
        Summary statistics
    """
    stats = {
        "total_pending": 0,
        "processed": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped": 0,
        "start_time": datetime.now(UTC),
        "mode": (
            "force_all"
            if force_all
            else (
                "no_model"
                if no_model_recorded
                else ("outdated" if outdated_model else "missing")
            )
        ),
    }

    async with AsyncSessionLocal() as session:
        # Show model statistics
        model_stats = await get_outdated_model_stats(session)
        logger.info(f"📊 Embedding model statistics: {model_stats}")

        stats["total_pending"] = await get_pending_count(
            session,
            force_all=force_all,
            outdated_model=outdated_model,
            no_model_recorded=no_model_recorded,
        )
        logger.info(f"📊 Found {stats['total_pending']} recipes to process")

        if dry_run:
            logger.info("🔍 DRY RUN - no changes will be made")
            return stats

        where_clause = _build_where_clause(force_all, outdated_model, no_model_recorded)
        processed = 0
        last_id = None

        while True:
            # Check limit
            if limit and processed >= limit:
                logger.info(f"🛑 Reached limit of {limit} recipes")
                break

            # Get batch of recipes
            stmt = (
                select(Recipe)
                .where(where_clause)
                .options(
                    selectinload(Recipe.recipeingredients).selectinload(
                        RecipeIngredient.ingredient
                    )
                )
                .order_by(Recipe.id)
                .limit(min(BATCH_SIZE, (limit - processed) if limit else BATCH_SIZE))
            )
            if last_id is not None:
                stmt = stmt.where(Recipe.id > last_id)

            result = await session.execute(stmt)
            recipes = result.scalars().all()

            if not recipes:
                logger.info("✅ All targeted recipes have been processed!")
                break

            last_id = recipes[-1].id
            await session.commit()

            # Process batch
            for recipe in recipes:
                processed += 1
                stats["processed"] = processed
                await _process_single_recipe(session, recipe, stats, processed)

            # Rate limiting between batches
            await asyncio.sleep(DELAY_BETWEEN_BATCHES)

        # Reindex embedding index after bulk updates
        if stats["succeeded"] > 0:
            await reindex_embedding_index(session)

    stats["end_time"] = datetime.now(UTC)
    stats["duration_seconds"] = (
        stats["end_time"] - stats["start_time"]
    ).total_seconds()

    return stats


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Backfill embeddings for recipes",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Backfill only recipes without embeddings
  python backfill_embeddings.py

  # Preview what would be processed
  python backfill_embeddings.py --dry-run

  # Force regenerate ALL embeddings (after model change)
  python backfill_embeddings.py --force-all

  # Update only recipes using a specific outdated model
  python backfill_embeddings.py --outdated-model gemini-embedding-exp-001

  # Update only recipes with embeddings but no model recorded
  python backfill_embeddings.py --no-model-recorded

  # Limit processing for testing
  python backfill_embeddings.py --limit 10
        """,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be processed without making changes",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Maximum number of recipes to process"
    )
    parser.add_argument(
        "--force-all",
        action="store_true",
        help="Regenerate embeddings for ALL recipes (use after model changes)",
    )
    parser.add_argument(
        "--outdated-model",
        type=str,
        default=None,
        help="Only update recipes with this specific embedding model name",
    )
    parser.add_argument(
        "--no-model-recorded",
        action="store_true",
        help="Only update recipes with embeddings but no model name recorded",
    )
    args = parser.parse_args()

    # Validate mutually exclusive options
    exclusive_flags = [args.force_all, args.outdated_model, args.no_model_recorded]
    if sum(bool(f) for f in exclusive_flags) > 1:
        parser.error(
            "--force-all, --outdated-model, and --no-model-recorded are "
            "mutually exclusive"
        )

    current_model = get_current_embedding_model_name()
    print(f"🔧 Current embedding model: {current_model}")

    stats = asyncio.run(
        backfill_embeddings(
            dry_run=args.dry_run,
            limit=args.limit,
            force_all=args.force_all,
            outdated_model=args.outdated_model,
            no_model_recorded=args.no_model_recorded,
        )
    )

    print("\n" + "=" * 50)
    print("📈 BACKFILL SUMMARY")
    print("=" * 50)
    print(f"Mode:          {stats.get('mode', 'missing')}")
    print(f"Total pending: {stats['total_pending']}")
    print(f"Processed:     {stats['processed']}")
    print(f"Succeeded:     {stats['succeeded']}")
    print(f"Failed:        {stats['failed']}")
    print(f"Skipped:       {stats['skipped']}")
    if "duration_seconds" in stats:
        print(f"Duration:      {stats['duration_seconds']:.1f}s")
    print("=" * 50)

    sys.exit(0 if stats["failed"] == 0 else 1)


if __name__ == "__main__":
    main()
