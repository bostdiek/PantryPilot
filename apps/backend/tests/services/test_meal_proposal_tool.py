"""Tests for the meal proposal tool."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import models
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models.users import User
from services.chat_agent.deps import ChatAgentDeps
from services.chat_agent.tool_recovery import is_failure_result, resilient_read_tool
from services.chat_agent.tools.meal_proposals import tool_propose_meal_for_day


# Block any real model requests in tests
models.ALLOW_MODEL_REQUESTS = False


class MockUser:
    """Mock user for testing."""

    def __init__(self, user_id: uuid.UUID | None = None) -> None:
        self.id = user_id or uuid.uuid4()
        self.is_admin = False


class MockChatAgentDeps:
    """Mock dependencies for chat agent tools."""

    def __init__(
        self,
        db: AsyncMock | None = None,
        user: MockUser | None = None,
        user_preferences: Any = None,
        memory_content: str | None = None,
    ) -> None:
        self.db = db or AsyncMock()
        self.user = user or MockUser()
        self.user_preferences = user_preferences
        self.memory_content = memory_content
        self.failed_tools: set[str] = set()
        self.recovered_tools: set[str] = set()
        self.model_calls_after_failure: dict[str, int] = {}
        self.retry_budget_lock = asyncio.Lock()

    @asynccontextmanager
    async def use_isolated_db(self):
        yield self.db

    def set_recipe(self, recipe_id: str, name: str) -> None:
        self.db.scalar.return_value = SimpleNamespace(
            id=uuid.UUID(recipe_id), user_id=self.user.id, name=name
        )


class MockRunContext:
    """Mock RunContext for testing tool functions."""

    def __init__(self, deps: MockChatAgentDeps | None = None) -> None:
        self.deps = deps or MockChatAgentDeps()


class TestProposeMealForDayTool:
    """Tests for the propose_meal_for_day tool function."""

    @pytest.mark.asyncio
    async def test_propose_existing_recipe_successfully(self) -> None:
        """Test proposing an existing recipe from user's collection."""
        # Arrange
        ctx = MockRunContext()
        recipe_id = str(uuid.uuid4())
        ctx.deps.set_recipe(recipe_id, "Mom's Lasagna")

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-01-26",
            day_label="Sunday",
            existing_recipe_id=recipe_id,
            existing_recipe_title="Mom's Lasagna",
            existing_recipe_image_url="https://example.com/lasagna.jpg",
            existing_recipe_detail_path=f"/recipes/{recipe_id}",
        )

        # Assert
        assert result["status"] == "ok"
        assert "meal_proposal" in result
        proposal = result["meal_proposal"]
        assert proposal["type"] == "meal_proposal"
        assert proposal["date"] == "2026-01-26"
        assert proposal["day_label"] == "Sunday"
        assert proposal["proposal_id"].startswith("2026-01-26-proposal-")
        assert proposal["existing_recipe"]["id"] == recipe_id
        assert proposal["existing_recipe"]["title"] == "Mom's Lasagna"
        assert (
            proposal["existing_recipe"]["image_url"]
            == "https://example.com/lasagna.jpg"
        )
        assert proposal["existing_recipe"]["detail_path"] == f"/recipes/{recipe_id}"
        assert proposal["new_recipe"] is None
        assert proposal["is_leftover"] is False
        assert proposal["is_eating_out"] is False
        assert "Proposed Mom's Lasagna for Sunday" in result["message"]

    @pytest.mark.asyncio
    async def test_propose_new_recipe_from_web(self) -> None:
        """Test proposing a new recipe from web search."""
        # Arrange
        ctx = MockRunContext()

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-01-27",
            day_label="Monday",
            new_recipe_title="Korean BBQ Tacos",
            new_recipe_source_url="https://example.com/korean-bbq-tacos",
            new_recipe_description="Fusion tacos with Korean marinated beef",
        )

        # Assert
        assert result["status"] == "ok"
        proposal = result["meal_proposal"]
        assert proposal["type"] == "meal_proposal"
        assert proposal["date"] == "2026-01-27"
        assert proposal["day_label"] == "Monday"
        assert proposal["existing_recipe"] is None
        assert proposal["new_recipe"]["title"] == "Korean BBQ Tacos"
        assert (
            proposal["new_recipe"]["source_url"]
            == "https://example.com/korean-bbq-tacos"
        )
        assert (
            proposal["new_recipe"]["description"]
            == "Fusion tacos with Korean marinated beef"
        )
        assert proposal["is_leftover"] is False
        assert proposal["is_eating_out"] is False

    @pytest.mark.asyncio
    async def test_propose_leftover_day(self) -> None:
        """Test proposing a leftover day."""
        # Arrange
        ctx = MockRunContext()

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-01-28",
            day_label="Tuesday",
            is_leftover=True,
            notes="Lasagna from Sunday should feed 4 people twice",
        )

        # Assert
        assert result["status"] == "ok"
        proposal = result["meal_proposal"]
        assert proposal["type"] == "meal_proposal"
        assert proposal["is_leftover"] is True
        assert proposal["is_eating_out"] is False
        assert proposal["existing_recipe"] is None
        assert proposal["new_recipe"] is None
        assert proposal["notes"] == "Lasagna from Sunday should feed 4 people twice"

    @pytest.mark.asyncio
    async def test_propose_eating_out(self) -> None:
        """Test proposing an eating out entry."""
        # Arrange
        ctx = MockRunContext()

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-01-29",
            day_label="Wednesday",
            is_eating_out=True,
            notes="Weekly date night at Italian restaurant",
        )

        # Assert
        assert result["status"] == "ok"
        proposal = result["meal_proposal"]
        assert proposal["type"] == "meal_proposal"
        assert proposal["is_eating_out"] is True
        assert proposal["is_leftover"] is False
        assert proposal["existing_recipe"] is None
        assert proposal["new_recipe"] is None
        assert proposal["notes"] == "Weekly date night at Italian restaurant"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("proposal_fields", "expected_field"),
        [
            ({"new_recipe_title": "Soup"}, "new_recipe"),
            ({"is_leftover": True}, "is_leftover"),
            ({"is_eating_out": True}, "is_eating_out"),
        ],
    )
    async def test_blank_existing_recipe_fields_do_not_block_other_proposals(
        self, proposal_fields: dict[str, Any], expected_field: str
    ) -> None:
        result = await tool_propose_meal_for_day(
            ctx=MockRunContext(),
            date="2026-01-27",
            day_label="Monday",
            existing_recipe_id="",
            existing_recipe_title=" ",
            existing_recipe_image_url="",
            existing_recipe_detail_path=" ",
            **proposal_fields,
        )

        assert result["status"] == "ok"
        proposal = result["meal_proposal"]
        assert proposal["existing_recipe"] is None
        if expected_field == "new_recipe":
            assert proposal[expected_field]["title"] == "Soup"
        else:
            assert proposal[expected_field] is True

    @pytest.mark.asyncio
    async def test_blank_new_recipe_does_not_override_special_meal(self) -> None:
        result = await tool_propose_meal_for_day(
            ctx=MockRunContext(),
            date="2026-01-27",
            day_label="Monday",
            new_recipe_title=" ",
            is_leftover=True,
        )
        assert result["meal_proposal"]["new_recipe"] is None
        assert result["meal_proposal"]["is_leftover"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("recipe_id", [None, "", " "])
    async def test_missing_meal_selection_is_rejected(self, recipe_id: str | None):
        result = await tool_propose_meal_for_day(
            ctx=MockRunContext(),
            date="2026-01-27",
            day_label="Monday",
            existing_recipe_id=recipe_id,
            new_recipe_title=" ",
        )
        assert result["error_code"] == "invalid_meal_proposal"
        assert "meal_proposal" not in result

    @pytest.mark.asyncio
    async def test_propose_with_notes(self) -> None:
        """Test proposing a meal with contextual notes."""
        # Arrange
        ctx = MockRunContext()
        recipe_id = str(uuid.uuid4())
        ctx.deps.set_recipe(recipe_id, "Quick Stir Fry")

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-01-30",
            day_label="Thursday",
            existing_recipe_id=recipe_id,
            existing_recipe_title="Quick Stir Fry",
            notes="Uses leftover scallions from Tuesday's Korean BBQ Tacos",
        )

        # Assert
        assert result["status"] == "ok"
        proposal = result["meal_proposal"]
        assert (
            proposal["notes"]
            == "Uses leftover scallions from Tuesday's Korean BBQ Tacos"
        )
        assert proposal["existing_recipe"]["title"] == "Quick Stir Fry"

    @pytest.mark.asyncio
    async def test_proposal_id_format(self) -> None:
        """Test that proposal_id follows expected format."""
        # Arrange
        ctx = MockRunContext()

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-02-01",
            day_label="Saturday",
            new_recipe_title="Test Recipe",
            new_recipe_source_url="https://example.com/test",
        )

        # Assert
        proposal = result["meal_proposal"]
        second_result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-02-01",
            day_label="Saturday",
            new_recipe_title="Test Recipe",
            new_recipe_source_url="https://example.com/test",
        )

        assert proposal["proposal_id"].startswith("2026-02-01-proposal-")
        assert second_result["meal_proposal"]["proposal_id"].startswith(
            "2026-02-01-proposal-"
        )
        assert proposal["proposal_id"] != second_result["meal_proposal"]["proposal_id"]

    @pytest.mark.asyncio
    async def test_minimal_existing_recipe_proposal(self) -> None:
        """Test proposing existing recipe with minimal fields."""
        # Arrange
        ctx = MockRunContext()
        recipe_id = str(uuid.uuid4())
        ctx.deps.set_recipe(recipe_id, "Simple Pasta")

        # Act
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-02-02",
            day_label="Sunday",
            existing_recipe_id=recipe_id,
            existing_recipe_title="Simple Pasta",
            # No image_url or detail_path
        )

        # Assert
        proposal = result["meal_proposal"]
        assert proposal["existing_recipe"]["id"] == recipe_id
        assert proposal["existing_recipe"]["title"] == "Simple Pasta"
        assert proposal["existing_recipe"]["image_url"] is None
        assert proposal["existing_recipe"]["detail_path"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("recipe_id", [None, "", "not-a-uuid", str(uuid.uuid4())])
    async def test_invalid_or_missing_recipe_rejected(
        self, recipe_id: str | None
    ) -> None:
        ctx = MockRunContext()
        ctx.deps.db.scalar.return_value = None

        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-02-02",
            day_label="Sunday",
            existing_recipe_id=recipe_id,
            existing_recipe_title="Unavailable",
            is_leftover=True,
        )

        assert result["status"] == "error"
        assert result["error_code"] == "recipe_unavailable"
        assert result["retryable"] is False
        assert "propose an available alternative" in result["message"]
        assert "meal_proposal" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("owner", ["other", "none"])
    async def test_inaccessible_recipe_rejected(self, owner: str) -> None:
        ctx = MockRunContext()
        recipe_id = str(uuid.uuid4())
        ctx.deps.set_recipe(recipe_id, "Private")
        ctx.deps.db.scalar.return_value.user_id = (
            uuid.uuid4() if owner == "other" else None
        )
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-02-02",
            day_label="Sunday",
            existing_recipe_id=recipe_id,
            existing_recipe_title="Private",
        )
        assert result["status"] == "error"
        assert result["error_code"] == "recipe_unavailable"
        assert "meal_proposal" not in result

    @pytest.mark.asyncio
    async def test_canonical_recipe_and_admin_override(self) -> None:
        ctx = MockRunContext()
        recipe_id = str(uuid.uuid4())
        ctx.deps.set_recipe(recipe_id, "Actual recipe")
        ctx.deps.db.scalar.return_value.user_id = uuid.uuid4()
        ctx.deps.user.is_admin = True
        result = await tool_propose_meal_for_day(
            ctx=ctx,
            date="2026-02-02",
            day_label="Sunday",
            existing_recipe_id=recipe_id.upper(),
            existing_recipe_title="Wrong title",
        )
        assert result["meal_proposal"]["existing_recipe"]["id"] == recipe_id
        assert result["meal_proposal"]["existing_recipe"]["title"] == "Actual recipe"

    @pytest.mark.asyncio
    async def test_transient_database_error_uses_recoverable_tool_result(self) -> None:
        ctx = MockRunContext()
        ctx.deps.db.scalar.side_effect = OperationalError(
            "SELECT recipe",
            {},
            RuntimeError("connection lost"),
            connection_invalidated=True,
        )
        tool = resilient_read_tool("propose_meal_for_day", tool_propose_meal_for_day)

        result = await tool(
            ctx=ctx,
            date="2026-01-27",
            day_label="Monday",
            existing_recipe_id=str(uuid.uuid4()),
            existing_recipe_title="Unavailable",
        )

        assert is_failure_result(result)
        assert result["error_code"] == "transient_database_error"
        assert result["retryable"] is True
        assert ctx.deps.db.scalar.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 3])
async def test_lookup_retries_do_not_expire_request_user(
    async_db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    user = User(
        id=uuid.uuid4(),
        username="proposaluser",
        email="proposal@example.test",
        hashed_password="test",
        is_admin=False,
    )
    async_db_session.add(user)
    await async_db_session.commit()
    user_id = user.id
    recipe_id = uuid.uuid4()
    attempts = 0

    async def scalar(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        assert session is not async_db_session
        attempts += 1
        if attempts <= failures:
            raise OperationalError(
                "SELECT recipe",
                {},
                RuntimeError("connection lost"),
                connection_invalidated=True,
            )
        return SimpleNamespace(id=recipe_id, user_id=user_id, name="Soup")

    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    deps = ChatAgentDeps(
        db=async_db_session,
        user=user,
        current_datetime=datetime.now(UTC),
        user_timezone="UTC",
    )
    tool = resilient_read_tool("propose_meal_for_day", tool_propose_meal_for_day)
    result = await tool(
        ctx=MockRunContext(deps),
        date="2026-01-27",
        day_label="Monday",
        existing_recipe_id=str(recipe_id),
    )
    assert user.id == user_id
    assert user.is_admin is False
    assert result["status"] == ("ok" if failures == 1 else "error")
    assert attempts == (2 if failures == 1 else 3)
