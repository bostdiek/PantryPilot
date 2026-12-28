"""Integration tests for the recipes API endpoints."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import status
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from api.v1.recipes import _get_or_create_ingredient, list_recipes
from models.recipes_names import Recipe
from schemas.recipes import RecipeCategory, RecipeDifficulty


class _RecordingResult:
    """Minimal SQLAlchemy-like result for route unit tests."""

    def __init__(self, *, total: int | None = None) -> None:
        self._total = total

    def scalar(self) -> int | None:
        return self._total

    def scalars(self) -> "_RecordingResult":
        return self

    def all(self) -> list[object]:
        return []


class _RecordingSession:
    """Capture executed statements while returning empty query results."""

    def __init__(self) -> None:
        self.statements: list[object] = []

    async def execute(self, stmt: object) -> _RecordingResult:
        self.statements.append(stmt)
        if len(self.statements) == 1:
            return _RecordingResult(total=0)
        return _RecordingResult()


class _IngredientResult:
    """Minimal scalar result for ingredient lookup tests."""

    def scalars(self) -> "_IngredientResult":
        return self

    def first(self) -> None:
        return None


class _IngredientSession:
    """Capture ingredient lookup and creation without a database."""

    def __init__(self) -> None:
        self.statements: list[object] = []
        self.added: list[object] = []

    async def execute(self, stmt: object) -> _IngredientResult:
        self.statements.append(stmt)
        return _IngredientResult()

    def add(self, value: object) -> None:
        self.added.append(value)

    async def flush(self) -> None:
        return None

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield


def test_given_recipe_mapping_when_searching_then_preserves_column_contract() -> None:
    # Arrange
    table = Recipe.__table__
    statement = select(Recipe).where(Recipe.name.ilike("%taco%"))

    # Act
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    indexed_columns = {
        column.name for index in table.indexes for column in index.columns
    }

    # Assert
    assert table.c.id.primary_key
    assert table.c.user_id.nullable is False
    assert table.c.name.nullable is False
    assert table.c.description.nullable is True
    assert {"id", "user_id", "name"} <= indexed_columns
    assert "recipe_names.name ILIKE" in compiled


@pytest.mark.asyncio
async def test_create_recipe(async_client: AsyncClient) -> None:
    """Test creating a new recipe."""
    # Prepare test data
    recipe_data = {
        "title": "Test Recipe",
        "description": "A test recipe for the integration test",
        "prep_time_minutes": 15,
        "cook_time_minutes": 30,
        "serving_min": 2,
        "serving_max": 4,
        "instructions": ["Step 1", "Step 2", "Step 3"],
        "difficulty": RecipeDifficulty.MEDIUM.value,
        "category": RecipeCategory.DINNER.value,
        "ethnicity": "Italian",
        "oven_temperature_f": 350,
        "user_notes": "Test notes",
        "ingredients": [
            {
                "name": "Test Ingredient 1",
                "quantity_value": 1.0,
                "quantity_unit": "cup",
                "prep": {"method": "chopped", "size_descriptor": "finely"},
                "is_optional": False,
            },
            {
                "name": "Test Ingredient 2",
                "quantity_value": 2.0,
                "quantity_unit": "tbsp",
                "is_optional": True,
            },
        ],
    }

    # Send the request
    response = await async_client.post(
        "/api/v1/recipes/",
        json=recipe_data,
    )

    # Verify response
    assert response.status_code == status.HTTP_201_CREATED

    # Validate response data
    response_wrapper = response.json()
    assert response_wrapper["success"] is True
    assert "data" in response_wrapper

    response_data = response_wrapper["data"]
    assert response_data["title"] == recipe_data["title"]
    assert response_data["description"] == recipe_data["description"]
    assert response_data["prep_time_minutes"] == recipe_data["prep_time_minutes"]
    assert response_data["cook_time_minutes"] == recipe_data["cook_time_minutes"]
    assert response_data["total_time_minutes"] == (
        recipe_data["prep_time_minutes"] + recipe_data["cook_time_minutes"]
    )
    assert response_data["serving_min"] == recipe_data["serving_min"]
    assert response_data["serving_max"] == recipe_data["serving_max"]
    assert response_data["instructions"] == recipe_data["instructions"]
    assert response_data["difficulty"] == recipe_data["difficulty"]
    assert response_data["category"] == recipe_data["category"]
    assert response_data["ethnicity"] == recipe_data["ethnicity"]
    assert response_data["oven_temperature_f"] == recipe_data["oven_temperature_f"]
    assert response_data["user_notes"] == recipe_data["user_notes"]

    # Validate ingredients
    assert len(response_data["ingredients"]) == len(recipe_data["ingredients"])

    # Verify IDs are in expected format (UUIDs)
    assert uuid.UUID(response_data["id"])
    for ingredient in response_data["ingredients"]:
        assert uuid.UUID(ingredient["id"])

    # Check ingredient data
    ingredient_names = [i["name"] for i in response_data["ingredients"]]
    assert "Test Ingredient 1" in ingredient_names
    assert "Test Ingredient 2" in ingredient_names

    # Check prep data for first ingredient
    ingredient_1 = next(
        i for i in response_data["ingredients"] if i["name"] == "Test Ingredient 1"
    )
    assert ingredient_1["prep"]["method"] == "chopped"
    assert ingredient_1["prep"]["size_descriptor"] == "finely"
    assert ingredient_1["is_optional"] is False

    # Check optional flag for second ingredient
    ingredient_2 = next(
        i for i in response_data["ingredients"] if i["name"] == "Test Ingredient 2"
    )
    assert ingredient_2["is_optional"] is True


@pytest.mark.asyncio
async def test_search_recipes_compact_default(async_client: AsyncClient) -> None:
    """Test that search returns compact results by default for token efficiency."""
    # Search for recipes (default should be compact)
    response = await async_client.get("/api/v1/recipes/?query=test")

    assert response.status_code == status.HTTP_200_OK

    response_wrapper = response.json()
    assert response_wrapper["success"] is True
    assert "data" in response_wrapper

    data = response_wrapper["data"]

    # Verify it's a compact response
    assert "items" in data
    assert "limit" in data
    assert "offset" in data
    assert "total" in data

    # If there are results, verify they have compact fields only
    if data["items"]:
        item = data["items"][0]
        # Compact fields should be present
        assert "id" in item
        assert "title" in item

        # Full recipe fields should NOT be present in compact mode
        assert "ingredients" not in item or item.get("ingredients") is None
        assert "instructions" not in item or item.get("instructions") is None


@pytest.mark.asyncio
async def test_search_recipes_full_when_requested(async_client: AsyncClient) -> None:
    """Test that include_full_recipe=true returns complete recipe data."""
    # Search with full recipe requested
    response = await async_client.get(
        "/api/v1/recipes/?query=test&include_full_recipe=true"
    )

    assert response.status_code == status.HTTP_200_OK

    response_wrapper = response.json()
    assert response_wrapper["success"] is True

    data = response_wrapper["data"]
    assert "items" in data

    # If there are results, verify they have full recipe details
    if data["items"]:
        item = data["items"][0]
        # Full recipe fields should be present
        assert "id" in item
        assert "title" in item
        # When full recipe is true, ingredients and instructions should be included
        # (Note: May be empty arrays but fields should exist)
        assert "ingredients" in item
        assert "instructions" in item


@pytest.mark.asyncio
async def test_search_recipes_token_efficiency(async_client: AsyncClient) -> None:
    """Verify compact search uses significantly fewer tokens than full search."""
    try:
        import tiktoken
    except ImportError:
        pytest.skip("tiktoken not available")

    encoding = tiktoken.get_encoding("cl100k_base")

    import json

    # Get compact results
    compact_response = await async_client.get(
        "/api/v1/recipes/?limit=10&include_full_recipe=false"
    )
    compact_json = compact_response.json()
    compact_tokens = len(
        encoding.encode(json.dumps(compact_json, separators=(",", ":"), sort_keys=True))
    )

    # Get full results
    full_response = await async_client.get(
        "/api/v1/recipes/?limit=10&include_full_recipe=true"
    )
    full_json = full_response.json()
    full_tokens = len(
        encoding.encode(json.dumps(full_json, separators=(",", ":"), sort_keys=True))
    )

    # Compact should use significantly fewer tokens
    # We expect at least 30% reduction when recipes exist
    if compact_json["data"]["items"]:
        token_reduction_pct = ((full_tokens - compact_tokens) / full_tokens) * 100
        assert token_reduction_pct >= 30, (
            f"Compact search should reduce tokens by at least 30%, "
            f"but only reduced by {token_reduction_pct:.1f}% "
            f"(compact: {compact_tokens}, full: {full_tokens})"
        )


@pytest.mark.asyncio
async def test_list_recipes_accepts_large_limit(async_client: AsyncClient) -> None:
    """Test that a limit of 500 is accepted and not clamped to 50."""
    response = await async_client.get("/api/v1/recipes/?limit=500")

    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    # The returned limit should reflect the requested 500, not be clamped to 50
    assert data["limit"] == 500


@pytest.mark.asyncio
async def test_list_recipes_limit_cap(async_client: AsyncClient) -> None:
    """Test that limits above 500 are clamped to 500, not 50."""
    response = await async_client.get("/api/v1/recipes/?limit=1000")

    assert response.status_code == status.HTTP_200_OK

    data = response.json()["data"]
    # Should be clamped at 500 max, not 50
    assert data["limit"] == 500


@pytest.mark.asyncio
async def test_list_recipes_orders_query_by_title_then_id() -> None:
    """Test that the list query orders recipes by title with a stable tie-breaker."""
    db = _RecordingSession()
    current_user = type(
        "CurrentUser",
        (),
        {"id": uuid.uuid4(), "is_admin": False},
    )()

    await list_recipes(
        db=db,
        current_user=current_user,
        include_full_recipe=False,
    )

    list_statement = db.statements[1]
    compiled = str(list_statement.compile(compile_kwargs={"literal_binds": True}))

    assert "ORDER BY recipe_names.name, recipe_names.id" in compiled
    assert "recipe_names.user_id =" in compiled
    assert "recipe_names.user_id IS NULL" not in compiled


@pytest.mark.asyncio
async def test_admin_list_excludes_null_owned_recipes() -> None:
    """Test that admin listing still requires explicit recipe ownership."""
    db = _RecordingSession()
    current_user = type(
        "CurrentUser",
        (),
        {"id": uuid.uuid4(), "is_admin": True},
    )()

    await list_recipes(
        db=db,
        current_user=current_user,
        include_full_recipe=False,
    )

    list_statement = db.statements[1]
    compiled = str(list_statement.compile(compile_kwargs={"literal_binds": True}))

    assert "recipe_names.user_id IS NOT NULL" in compiled


@pytest.mark.asyncio
async def test_ingredient_lookup_is_strictly_user_scoped() -> None:
    """Test recipe writes never reuse null-owned or cross-user ingredients."""
    db = _IngredientSession()
    user_id = uuid.uuid4()

    ingredient = await _get_or_create_ingredient(
        db=db,  # type: ignore[arg-type]
        name="Salt",
        user_id=user_id,
    )

    compiled = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "ingredient_names.user_id =" in compiled
    assert "ingredient_names.user_id IS NULL" not in compiled
    assert ingredient.user_id == user_id


@pytest.mark.asyncio
async def test_overflowing_quantity_is_a_validation_error(
    async_client: AsyncClient,
) -> None:
    """Test a quantity that parses to infinity returns 422, not 500."""
    response = await async_client.post(
        "/api/v1/recipes/",
        content=(
            '{"title": "Overflow", "prep_time_minutes": 1, "cook_time_minutes": 1,'
            ' "serving_min": 1, "instructions": ["Mix."], "category": "dinner",'
            ' "ingredients": [{"name": "salt", "quantity_value": 1e999}]}'
        ),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["success"] is False
