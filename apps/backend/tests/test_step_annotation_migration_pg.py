"""PostgreSQL test for the step annotation proposal migration."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from models.step_annotation_proposals import StepAnnotationProposal


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("PANTRYPILOT_TEST_POSTGRES_URL"),
        reason="PANTRYPILOT_TEST_POSTGRES_URL is required for PostgreSQL tests",
    ),
]

PREVIOUS = "20261221_23"
REVISION = "20261222_24"
SCRIPT_LOCATION = Path(__file__).resolve().parents[1] / "src" / "alembic"


@pytest_asyncio.fixture
async def database_url(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    base = make_url(os.environ["PANTRYPILOT_TEST_POSTGRES_URL"])
    name = f"step_annotation_migration_{uuid4().hex}"
    admin = create_async_engine(base, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", url)
    try:
        yield url
    finally:
        async with admin.connect() as connection:
            await connection.execute(
                text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            )
        await admin.dispose()


def _config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(SCRIPT_LOCATION))
    return config


async def _scalar_list(connection: AsyncConnection, sql: str) -> list[str]:
    return list((await connection.execute(text(sql))).scalars().all())


async def _source_values(engine: AsyncEngine) -> list[tuple[object, ...]]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT r.name, r.instructions, n.ingredient_name, ri.quantity_value "
                "FROM recipe_ingredients ri "
                "JOIN recipe_names r ON r.id = ri.recipe_id "
                "JOIN ingredient_names n ON n.id = ri.ingredient_id "
                "ORDER BY r.name, n.ingredient_name"
            )
        )
        return [tuple(row) for row in rows]


async def test_upgrade_backfills_order_and_downgrade_removes_everything(
    database_url: str,
) -> None:
    config = _config()
    await asyncio.to_thread(command.upgrade, config, PREVIOUS)

    engine = create_async_engine(database_url)
    user_id = uuid4()
    recipes = {
        "Pancakes": (uuid4(), ["flour", "milk", "salt"]),
        "Toast": (uuid4(), ["bread", "butter"]),
    }
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (id, username, email, hashed_password) "
                    "VALUES (:id, 'migration-user', 'migration@example.com', 'x')"
                ),
                {"id": user_id},
            )
            for title, (recipe_id, names) in recipes.items():
                await connection.execute(
                    text(
                        "INSERT INTO recipe_names (id, user_id, name, instructions) "
                        "VALUES (:id, :user_id, :name, ARRAY['Mix.', 'Cook.'])"
                    ),
                    {"id": recipe_id, "user_id": user_id, "name": title},
                )
                for name in names:
                    ingredient_id = uuid4()
                    await connection.execute(
                        text(
                            "INSERT INTO ingredient_names "
                            "(id, user_id, ingredient_name) "
                            "VALUES (:id, :user_id, :name)"
                        ),
                        {"id": ingredient_id, "user_id": user_id, "name": name},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO recipe_ingredients "
                            "(id, recipe_id, ingredient_id, quantity_value) "
                            "VALUES (:id, :recipe_id, :ingredient_id, 1.25)"
                        ),
                        {
                            "id": uuid4(),
                            "recipe_id": recipe_id,
                            "ingredient_id": ingredient_id,
                        },
                    )
        before = await _source_values(engine)

        await asyncio.to_thread(command.upgrade, config, REVISION)

        async with engine.connect() as connection:
            ordered = (
                await connection.execute(
                    text(
                        "SELECT n.ingredient_name, ri.position "
                        "FROM recipe_ingredients ri "
                        "JOIN ingredient_names n ON n.id = ri.ingredient_id "
                        "JOIN recipe_names r ON r.id = ri.recipe_id "
                        "ORDER BY r.name, ri.position"
                    )
                )
            ).all()
            assert [tuple(row) for row in ordered] == [
                ("flour", 0),
                ("milk", 1),
                ("salt", 2),
                ("bread", 0),
                ("butter", 1),
            ]
            table = StepAnnotationProposal.__table__
            assert sorted(
                await _scalar_list(
                    connection,
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'recipe_step_annotation_proposals'::regclass "
                    "AND contype = 'c'",
                )
            ) == sorted(
                str(constraint.name)
                for constraint in table.constraints
                if constraint.name and str(constraint.name).startswith("ck_")
            )
            keys = (
                await connection.execute(
                    text(
                        "SELECT conname, contype::text, confdeltype::text "
                        "FROM pg_constraint "
                        "WHERE conrelid = "
                        "'recipe_step_annotation_proposals'::regclass "
                        "AND contype IN ('p', 'f')"
                    )
                )
            ).all()
            assert sorted(tuple(row) for row in keys) == sorted(
                [
                    (str(table.primary_key.name), "p", " "),
                    *((str(fk.name), "f", "c") for fk in table.foreign_key_constraints),
                ]
            )
            index_defs = dict(
                (
                    await connection.execute(
                        text(
                            "SELECT indexname, indexdef FROM pg_indexes "
                            "WHERE tablename IN "
                            "('recipe_step_annotation_proposals', "
                            "'recipe_ingredients')"
                        )
                    )
                ).all()
            )
            assert {str(index.name) for index in table.indexes} <= set(index_defs)
            assert "ix_recipe_ingredients_recipe_position" in index_defs
            assert index_defs["ix_step_annotation_proposals_recipe_source"].endswith(
                "USING btree (recipe_id, source_fingerprint, contract_version, "
                "prompt_version, model_config_version, created_at, id)"
            )
            assert (
                "WHERE (((processing_status)::text = ANY "
                "((ARRAY['queued'::character varying, "
                "'processing'::character varying])::text[])) "
                "AND (superseded_at IS NULL))"
            ) in index_defs["uq_step_annotation_proposals_active"]
            assert (
                "WHERE (((review_status)::text = 'approved'::text) "
                "AND (superseded_at IS NULL))"
            ) in index_defs["uq_step_annotation_proposals_current_approval"]

        assert await _source_values(engine) == before

        await asyncio.to_thread(command.downgrade, config, PREVIOUS)

        async with engine.connect() as connection:
            assert (
                await connection.execute(
                    text("SELECT to_regclass('recipe_step_annotation_proposals')")
                )
            ).scalar() is None
            assert (
                await _scalar_list(
                    connection,
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'recipe_ingredients' "
                    "AND column_name = 'position'",
                )
                == []
            )
        assert await _source_values(engine) == before
    finally:
        await engine.dispose()
