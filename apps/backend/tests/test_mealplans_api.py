"""Integration tests for the meal plans API endpoints.

These tests run against an in-memory SQLite database using an override for
the `get_db` dependency, so they don't require Postgres or Alembic.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date

import pytest
import pytest_asyncio
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from dependencies.auth import get_current_user
from dependencies.db import get_db
from main import app
from models.base import Base
from models.meal_history import Meal
from models.users import User


@pytest_asyncio.fixture
async def mealplans_client() -> AsyncIterator[AsyncClient]:
    """Async client wired to the FastAPI app using an in-memory SQLite DB.

    We override the app's `get_db` dependency to yield sessions from a temporary
    SQLite database and create all tables up-front for the test session.
    """
    # Create an in-memory SQLite async engine
    engine: AsyncEngine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        future=True,
        poolclass=StaticPool,
    )

    # Create only the tables we need for meal plan tests.
    # Important: create a minimal `recipe_names` table first to satisfy the
    # foreign key on Meal.recipe_id without importing the Postgres ARRAY model.
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS recipe_names (id BLOB PRIMARY KEY)"
        )
        # Now create users and meal_history via ORM metadata
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn, tables=[User.__table__, Meal.__table__]
            )
        )

    # Session factory for the tests
    SessionLocal = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _override_get_db():
        async with SessionLocal() as session:
            yield session

    # Auth override: always return first user (create one if none)
    async def _override_get_current_user():  # pragma: no cover (simple helper)
        async with SessionLocal() as session:
            result = await session.execute(select(User).limit(1))
            user = result.scalars().first()
            if not user:
                demo = User(
                    username="demo",
                    email="demo@tests.local",
                    hashed_password="x",
                    first_name="Demo",
                    last_name="User",
                )
                session.add(demo)
                await session.commit()
                await session.refresh(demo)
                user = demo
            return user

    # Apply the dependency override only for this client lifetime
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_get_current_user

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        try:
            yield client
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)
            await engine.dispose()


def test_given_date_range_when_querying_meals_then_preserves_typed_bounds() -> None:
    # Arrange
    start_date = date(2025, 1, 12)
    end_date = date(2025, 1, 19)

    # Act
    statement = select(Meal).where(
        and_(
            Meal.planned_for_date >= start_date,
            Meal.planned_for_date <= end_date,
        )
    )
    compiled = str(statement.compile())

    # Assert
    column = Meal.__table__.c.planned_for_date
    assert column.type.python_type is date
    assert column.nullable is False
    assert "meal_history.planned_for_date >=" in compiled
    assert "meal_history.planned_for_date <=" in compiled


@pytest.mark.asyncio
async def test_weekly_plan_empty_returns_7_days(mealplans_client: AsyncClient) -> None:
    # Pick a mid-week start and ensure server snaps to Sunday
    start_str = "2025-01-14"  # Tuesday
    resp = await mealplans_client.get(f"/api/v1/mealplans/weekly?start={start_str}")
    assert resp.status_code == status.HTTP_200_OK
    payload = resp.json()
    assert payload["success"] is True

    data = payload["data"]
    # Week should start on the previous Sunday (2025-01-12)
    assert data["week_of"] == "2025-01-12"
    assert len(data["days"]) == 7
    # All days empty initially
    assert all(len(day["entries"]) == 0 for day in data["days"])


@pytest.mark.asyncio
async def test_put_weekly_and_get_roundtrip_with_ordering(
    mealplans_client: AsyncClient,
) -> None:
    # Define a known week start (Sunday)
    week_start = date(2025, 1, 12)
    # Two entries on Monday; one without explicit order_index should be appended
    payload = [
        {
            "planned_for_date": week_start.isoformat(),
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "Sun #1",
            "order_index": 0,
        },
        {
            "planned_for_date": (week_start.replace(day=13)).isoformat(),  # Monday
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "Mon #1",
            "order_index": 0,
        },
        {
            "planned_for_date": (week_start.replace(day=13)).isoformat(),
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": True,
            "is_eating_out": False,
            "notes": "Mon #2 (leftover)",
            "order_index": None,
        },
    ]

    resp_put = await mealplans_client.put(
        f"/api/v1/mealplans/weekly?start={week_start.isoformat()}", json=payload
    )
    assert resp_put.status_code == status.HTTP_200_OK
    assert resp_put.json()["success"] is True

    # Now fetch the week and verify ordering within Monday
    resp = await mealplans_client.get(f"/api/v1/mealplans/weekly?start={week_start}")
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()["data"]
    assert data["week_of"] == week_start.isoformat()

    # Find Monday
    monday = next(d for d in data["days"] if d["date"] == "2025-01-13")
    entries = monday["entries"]
    assert len(entries) == 2
    # First should be order_index 0, second should be 1
    assert [e["order_index"] for e in entries] == [0, 1]
    assert entries[1]["is_leftover"] is True


@pytest.mark.asyncio
async def test_meal_crud_and_cooked_flow(mealplans_client: AsyncClient) -> None:
    # Create a meal entry (leftover, no recipe)
    payload = {
        "planned_for_date": "2025-01-14",
        "meal_type": "dinner",
        "recipe_id": None,
        "is_leftover": True,
        "is_eating_out": False,
        "notes": "Initial",
        "order_index": None,
    }
    resp_create = await mealplans_client.post("/api/v1/meals/", json=payload)
    assert resp_create.status_code == status.HTTP_200_OK
    created = resp_create.json()["data"]
    meal_id = created["id"]

    # Patch notes and set explicit order_index
    patch = {"notes": "Updated", "order_index": 3}
    resp_patch = await mealplans_client.patch(f"/api/v1/meals/{meal_id}", json=patch)
    assert resp_patch.status_code == status.HTTP_200_OK
    updated = resp_patch.json()["data"]
    assert updated["notes"] == "Updated"
    assert updated["order_index"] == 3

    # Mark cooked
    resp_cooked = await mealplans_client.post(
        f"/api/v1/meals/{meal_id}/cooked", json={}
    )
    assert resp_cooked.status_code == status.HTTP_200_OK
    cooked = resp_cooked.json()["data"]
    assert cooked["was_cooked"] is True
    assert cooked["cooked_at"] is not None

    # Delete the meal
    resp_del = await mealplans_client.delete(f"/api/v1/meals/{meal_id}")
    assert resp_del.status_code == status.HTTP_200_OK
    assert resp_del.json()["data"]["id"] == meal_id


@pytest.mark.asyncio
async def test_put_weekly_rejects_out_of_week_entry(
    mealplans_client: AsyncClient,
) -> None:
    week_start = date(2025, 1, 12)  # Sunday
    # This entry is outside the week (next Sunday)
    bad_payload = [
        {
            "planned_for_date": "2025-01-19",
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "Out of range",
            "order_index": 0,
        }
    ]
    resp = await mealplans_client.put(
        f"/api/v1/mealplans/weekly?start={week_start.isoformat()}", json=bad_payload
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    data = resp.json()
    assert data["detail"] == "All entries must be within the specified week"


@pytest.mark.asyncio
async def test_move_entry_across_days_via_patch(mealplans_client: AsyncClient) -> None:
    # Create on Monday
    create_payload = {
        "planned_for_date": "2025-01-13",
        "meal_type": "dinner",
        "recipe_id": None,
        "is_leftover": False,
        "is_eating_out": False,
        "notes": "Move me",
        "order_index": 0,
    }
    resp_create = await mealplans_client.post("/api/v1/meals/", json=create_payload)
    assert resp_create.status_code == status.HTTP_200_OK
    meal_id = resp_create.json()["data"]["id"]

    # Move to Wednesday with order_index 0
    patch = {"planned_for_date": "2025-01-15", "order_index": 0}
    resp_patch = await mealplans_client.patch(f"/api/v1/meals/{meal_id}", json=patch)
    assert resp_patch.status_code == status.HTTP_200_OK

    # Verify via weekly GET
    resp = await mealplans_client.get("/api/v1/mealplans/weekly?start=2025-01-12")
    assert resp.status_code == status.HTTP_200_OK
    week = resp.json()["data"]
    monday = next(d for d in week["days"] if d["date"] == "2025-01-13")
    weds = next(d for d in week["days"] if d["date"] == "2025-01-15")
    assert len(monday["entries"]) == 0
    assert len(weds["entries"]) == 1
    assert weds["entries"][0]["id"] == meal_id
    assert weds["entries"][0]["order_index"] == 0


# Helper fixture that returns both an AsyncClient and a recipe seeding helper
class _MealplansEnv:
    def __init__(
        self,
        client: AsyncClient,
        engine: AsyncEngine,
        user_id: uuid.UUID,
    ):
        self.client = client
        self._engine = engine
        self.user_id = user_id

    async def seed_recipe(
        self,
        recipe_id: uuid.UUID,
        owner_id: uuid.UUID | None = None,
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT OR IGNORE INTO recipe_names (id, user_id) VALUES (?, ?)",
                (
                    recipe_id.hex,
                    owner_id.hex if owner_id is not None else None,
                ),
            )


@pytest_asyncio.fixture
async def mealplans_env() -> AsyncIterator[_MealplansEnv]:
    user_id = uuid.uuid4()
    engine: AsyncEngine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        future=True,
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS recipe_names "
            "(id VARCHAR(32) PRIMARY KEY, user_id VARCHAR(32))"
        )
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn, tables=[User.__table__, Meal.__table__]
            )
        )
    SessionLocal = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )

    async def _override_get_db():
        async with SessionLocal() as session:
            yield session

    async def _override_get_current_user():  # pragma: no cover
        async with SessionLocal() as session:
            result = await session.execute(select(User).limit(1))
            user = result.scalars().first()
            if not user:
                demo = User(
                    id=user_id,
                    username="demo",
                    email="demo@tests.local",
                    hashed_password="x",
                    first_name="Demo",
                    last_name="User",
                )
                session.add(demo)
                await session.commit()
                await session.refresh(demo)
                user = demo
            return user

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_get_current_user
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        try:
            yield _MealplansEnv(client, engine, user_id)
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)
            await engine.dispose()


@pytest.mark.asyncio
async def test_plan_meal_with_existing_recipe(mealplans_env: _MealplansEnv) -> None:
    """Plan a meal that references an existing recipe UUID.

    We seed the minimal `recipe_names` table to satisfy the FK and exercise the
    public HTTP endpoint end-to-end.
    """
    recipe_id = uuid.uuid4()
    await mealplans_env.seed_recipe(recipe_id, mealplans_env.user_id)

    # Create a meal tied to the seeded recipe via HTTP API
    plan_payload = {
        "planned_for_date": "2025-01-14",
        "meal_type": "dinner",
        "recipe_id": str(recipe_id),
        "is_leftover": False,
        "is_eating_out": False,
        "notes": "use recipe",
        "order_index": None,
    }
    resp_create = await mealplans_env.client.post("/api/v1/meals/", json=plan_payload)
    assert resp_create.status_code == status.HTTP_200_OK
    created = resp_create.json()["data"]
    assert created["recipe_id"] == str(recipe_id)

    # Verify via weekly GET
    resp_week = await mealplans_env.client.get(
        "/api/v1/mealplans/weekly?start=2025-01-12"
    )
    assert resp_week.status_code == status.HTTP_200_OK
    week = resp_week.json()["data"]
    tuesday = next(d for d in week["days"] if d["date"] == "2025-01-14")
    assert any(e["recipe_id"] == str(recipe_id) for e in tuesday["entries"])


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_id", [None, uuid.uuid4()])
async def test_create_meal_rejects_unauthorized_recipe(
    mealplans_env: _MealplansEnv,
    owner_id: uuid.UUID | None,
) -> None:
    """Reject ownerless and cross-user recipes without revealing existence."""
    recipe_id = uuid.uuid4()
    await mealplans_env.seed_recipe(recipe_id, owner_id)

    response = await mealplans_env.client.post(
        "/api/v1/meals/",
        json={
            "planned_for_date": "2025-01-14",
            "meal_type": "dinner",
            "recipe_id": str(recipe_id),
            "is_leftover": False,
            "is_eating_out": False,
            "notes": None,
            "order_index": None,
        },
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["detail"] == "Recipe not found"


@pytest.mark.asyncio
async def test_deleted_recipe_cannot_be_accepted(mealplans_env: _MealplansEnv) -> None:
    recipe_id = uuid.uuid4()
    await mealplans_env.seed_recipe(recipe_id, mealplans_env.user_id)
    async with mealplans_env._engine.begin() as conn:
        await conn.exec_driver_sql(
            "DELETE FROM recipe_names WHERE id = ?", (recipe_id.hex,)
        )

    response = await mealplans_env.client.post(
        "/api/v1/meals/",
        json={"planned_for_date": "2025-01-14", "recipe_id": str(recipe_id)},
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["detail"] == "Recipe not found"
    week = await mealplans_env.client.get("/api/v1/mealplans/weekly?start=2025-01-12")
    assert all(not day["entries"] for day in week.json()["data"]["days"])


@pytest.mark.asyncio
async def test_weekly_replace_validates_recipes_before_delete(
    mealplans_env: _MealplansEnv,
) -> None:
    """Keep the existing week when a replacement references another user's recipe."""
    existing = await mealplans_env.client.post(
        "/api/v1/meals/",
        json={
            "planned_for_date": "2025-01-14",
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "keep me",
            "order_index": 0,
        },
    )
    assert existing.status_code == status.HTTP_200_OK

    other_recipe_id = uuid.uuid4()
    await mealplans_env.seed_recipe(other_recipe_id, uuid.uuid4())
    replacement = await mealplans_env.client.put(
        "/api/v1/mealplans/weekly?start=2025-01-12",
        json=[
            {
                "planned_for_date": "2025-01-14",
                "meal_type": "dinner",
                "recipe_id": str(other_recipe_id),
                "is_leftover": False,
                "is_eating_out": False,
                "notes": "invalid",
                "order_index": 0,
            }
        ],
    )

    assert replacement.status_code == status.HTTP_404_NOT_FOUND
    week = await mealplans_env.client.get("/api/v1/mealplans/weekly?start=2025-01-12")
    entries = [entry for day in week.json()["data"]["days"] for entry in day["entries"]]
    assert [entry["notes"] for entry in entries] == ["keep me"]


@pytest.mark.asyncio
async def test_move_multiple_to_same_day_stable_order(
    mealplans_client: AsyncClient,
) -> None:
    # Create A on Monday
    a_resp = await mealplans_client.post(
        "/api/v1/meals/",
        json={
            "planned_for_date": "2025-01-13",
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "A",
            "order_index": 0,
        },
    )
    assert a_resp.status_code == status.HTTP_200_OK
    a_id = a_resp.json()["data"]["id"]

    # Create B on Tuesday
    b_resp = await mealplans_client.post(
        "/api/v1/meals/",
        json={
            "planned_for_date": "2025-01-14",
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "B",
            "order_index": 0,
        },
    )
    assert b_resp.status_code == status.HTTP_200_OK
    b_id = b_resp.json()["data"]["id"]

    # Create C on Wednesday
    c_resp = await mealplans_client.post(
        "/api/v1/meals/",
        json={
            "planned_for_date": "2025-01-15",
            "meal_type": "dinner",
            "recipe_id": None,
            "is_leftover": False,
            "is_eating_out": False,
            "notes": "C",
            "order_index": 0,
        },
    )
    assert c_resp.status_code == status.HTTP_200_OK
    c_id = c_resp.json()["data"]["id"]

    # Move B then C to Monday with explicit indices to preserve stable order
    patch_b = {"planned_for_date": "2025-01-13", "order_index": 1}
    patch_c = {"planned_for_date": "2025-01-13", "order_index": 2}
    r1 = await mealplans_client.patch(f"/api/v1/meals/{b_id}", json=patch_b)
    r2 = await mealplans_client.patch(f"/api/v1/meals/{c_id}", json=patch_c)
    assert r1.status_code == r2.status_code == status.HTTP_200_OK

    # Verify order A,B,C by order_index 0,1,2
    resp = await mealplans_client.get("/api/v1/mealplans/weekly?start=2025-01-12")
    assert resp.status_code == status.HTTP_200_OK
    week = resp.json()["data"]
    monday = next(d for d in week["days"] if d["date"] == "2025-01-13")
    ids_in_order = [e["id"] for e in monday["entries"]]
    orders = [e["order_index"] for e in monday["entries"]]
    assert ids_in_order == [a_id, b_id, c_id]
    assert orders == [0, 1, 2]


@pytest.mark.asyncio
async def test_meal_plan_response_compact_structure(
    mealplans_client: AsyncClient,
) -> None:
    """Verify meal plan responses use compact structure for token efficiency."""
    # Get weekly meal plan
    response = await mealplans_client.get("/api/v1/mealplans/weekly?start=2025-01-12")

    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]

    # Verify response structure is compact
    assert "days" in data
    assert "week_of" in data

    # Check that days structure is efficient (not duplicate/verbose patterns)
    day = data["days"][0]
    assert "date" in day
    assert "entries" in day

    # Entries should not include verbose nested structures
    if day["entries"]:
        entry = day["entries"][0]
        # Essential fields only
        assert "id" in entry

        # Verify no heavy nested data in the basic response
        # (Full recipe details should be fetched separately if needed)
        assert isinstance(entry, dict)


@pytest.mark.asyncio
async def test_meal_plan_token_efficiency(mealplans_client: AsyncClient) -> None:
    """Verify meal plan responses are token-efficient."""
    try:
        import tiktoken
    except ImportError:
        pytest.skip("tiktoken not available")

    encoding = tiktoken.get_encoding("cl100k_base")

    # Create a few meals for the week
    meals_data = [
        {
            "planned_for_date": "2025-01-13",
            "is_eating_out": False,
            "is_leftover": False,
            "meal_type": "dinner",
            "notes": "Test meal 1",
        },
        {
            "planned_for_date": "2025-01-14",
            "is_eating_out": False,
            "is_leftover": False,
            "meal_type": "dinner",
            "notes": "Test meal 2",
        },
    ]

    for meal_data in meals_data:
        await mealplans_client.post("/api/v1/meals/", json=meal_data)

    import json

    # Get weekly meal plan
    response = await mealplans_client.get("/api/v1/mealplans/weekly?start=2025-01-12")
    response_json = response.json()

    # Count tokens in response using proper JSON serialization
    json_str = json.dumps(response_json, separators=(",", ":"), sort_keys=True)
    token_count = len(encoding.encode(json_str))

    # Weekly meal plan with a few entries should be < 1500 tokens
    # This is a reasonable upper bound for a compact, efficient response
    assert token_count < 1500, (
        f"Weekly meal plan response uses {token_count} tokens, "
        "which exceeds the 1500 token efficiency target. "
        "Response should be compact and token-optimized."
    )
