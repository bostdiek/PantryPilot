"""Tests for chat conversation history endpoints (Phase 1 integration)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from api.v1.chat import (
    _convert_db_messages_to_pydantic_ai,
    _extract_text_from_blocks,
    _generate_conversation_title,
)
from dependencies.auth import get_current_user
from dependencies.db import get_db
from main import app
from services.chat_agent.tool_recovery import failure_result


# -----------------------------------------------------------------------------
# Helper Classes for Mocking
# -----------------------------------------------------------------------------


class _MockChatMessage:
    """Mock ChatMessage for testing conversion functions."""

    def __init__(
        self,
        *,
        id: UUID | None = None,
        role: str = "user",
        content_blocks: list[dict[str, Any]] | None = None,
        tool_calls: list[Any] | None = None,
        created_at: datetime | None = None,
        message_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.id = id or uuid4()
        self.role = role
        self.content_blocks = content_blocks or []
        self.tool_calls = tool_calls or []
        self.created_at = created_at or datetime.now(UTC)
        self.message_metadata = message_metadata or {}


class _MockChatToolCall:
    """Mock ChatToolCall for testing tool reconstruction."""

    def __init__(
        self,
        *,
        id: UUID | None = None,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        status: str = "success",
        error: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        call_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.id = id or uuid4()
        self.tool_name = tool_name
        self.arguments = arguments or {}
        self.result = result
        self.status = status
        self.error = error
        self.started_at = started_at or datetime.now(UTC)
        self.finished_at = finished_at
        self.call_metadata = call_metadata or {}


class _MockConversation:
    """Mock ChatConversation for testing."""

    def __init__(
        self,
        *,
        id: UUID | None = None,
        user_id: UUID | None = None,
        title: str | None = None,
        created_at: datetime | None = None,
        last_activity_at: datetime | None = None,
        recipe_id: UUID | None = None,
        recipe_title: str | None = None,
        is_current_for_recipe: bool = False,
    ) -> None:
        self.id = id or uuid4()
        self.user_id = user_id or uuid4()
        self.title = title
        self.created_at = created_at or datetime.now(UTC)
        self.last_activity_at = last_activity_at or datetime.now(UTC)
        self.recipe_id = recipe_id
        self.recipe = (
            SimpleNamespace(id=recipe_id, name=recipe_title)
            if recipe_id is not None and recipe_title is not None
            else None
        )
        self.is_current_for_recipe = is_current_for_recipe


class _ScalarsResult:
    """Mock for SQLAlchemy scalars() result."""

    def __init__(self, items: list[Any] | None = None, single: Any | None = None):
        self._items = items or []
        self._single = single

    def all(self) -> list[Any]:
        return self._items

    def one_or_none(self) -> Any | None:
        return self._single


class _ExecuteResult:
    """Mock for SQLAlchemy execute() result."""

    def __init__(self, items: list[Any] | None = None, single: Any | None = None):
        self._items = items or []
        self._single = single
        self._scalar_value: int | None = None

    def scalars(self) -> _ScalarsResult:
        return _ScalarsResult(items=self._items, single=self._single)

    def scalar(self) -> int | None:
        return self._scalar_value


class _FakeDbSession:
    """Fake async DB session for testing."""

    def __init__(
        self,
        *,
        conversations: list[_MockConversation] | None = None,
        messages: list[_MockChatMessage] | None = None,
        conversation: _MockConversation | None = None,
        total_count: int = 0,
    ) -> None:
        self._conversations = conversations or []
        self._messages = messages or []
        self._conversation = conversation
        self._total_count = total_count
        self.added: list[Any] = []
        self.commits: int = 0
        self._call_count = 0
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> _ExecuteResult:
        self._call_count += 1
        self.statements.append(stmt)
        # First call is usually count query
        if self._call_count == 1 and self._total_count > 0:
            result = _ExecuteResult()
            result._scalar_value = self._total_count
            return result
        # Return conversations or messages based on what's set
        if self._conversations:
            return _ExecuteResult(items=self._conversations)
        if self._messages:
            return _ExecuteResult(items=self._messages)
        if self._conversation:
            return _ExecuteResult(single=self._conversation)
        return _ExecuteResult()

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


# -----------------------------------------------------------------------------
# Unit Tests for Helper Functions
# -----------------------------------------------------------------------------


class TestExtractTextFromBlocks:
    """Tests for _extract_text_from_blocks helper."""

    def test_extract_single_text_block(self) -> None:
        blocks = [{"type": "text", "text": "Hello world"}]
        result = _extract_text_from_blocks(blocks)
        assert result == "Hello world"

    def test_extract_multiple_text_blocks(self) -> None:
        blocks = [
            {"type": "text", "text": "First line"},
            {"type": "text", "text": "Second line"},
        ]
        result = _extract_text_from_blocks(blocks)
        assert result == "First line\nSecond line"

    def test_ignore_non_text_blocks(self) -> None:
        blocks = [
            {"type": "text", "text": "Hello"},
            {"type": "link", "url": "https://example.com"},
            {"type": "text", "text": "World"},
        ]
        result = _extract_text_from_blocks(blocks)
        assert result == "Hello\nWorld"

    def test_empty_blocks(self) -> None:
        blocks: list[dict[str, Any]] = []
        result = _extract_text_from_blocks(blocks)
        assert result == ""

    def test_blocks_with_empty_text(self) -> None:
        blocks = [
            {"type": "text", "text": ""},
            {"type": "text", "text": "Valid"},
        ]
        result = _extract_text_from_blocks(blocks)
        assert result == "Valid"


class TestConvertDbMessagesToPydanticAi:
    """Tests for _convert_db_messages_to_pydantic_ai helper."""

    def test_convert_user_message(self) -> None:
        messages = [
            _MockChatMessage(
                role="user",
                content_blocks=[{"type": "text", "text": "Hello"}],
            )
        ]
        result = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(result) == 1
        # ModelRequest for user messages
        assert hasattr(result[0], "parts")

    def test_convert_assistant_message(self) -> None:
        messages = [
            _MockChatMessage(
                role="assistant",
                content_blocks=[{"type": "text", "text": "Hi there!"}],
            )
        ]
        result = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(result) == 1
        # ModelResponse for assistant messages
        assert hasattr(result[0], "parts")

    def test_convert_mixed_conversation(self) -> None:
        messages = [
            _MockChatMessage(
                role="user",
                content_blocks=[{"type": "text", "text": "Question?"}],
            ),
            _MockChatMessage(
                role="assistant",
                content_blocks=[{"type": "text", "text": "Answer!"}],
            ),
            _MockChatMessage(
                role="user",
                content_blocks=[{"type": "text", "text": "Follow up"}],
            ),
        ]
        result = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(result) == 3

    def test_skip_empty_content_messages(self) -> None:
        messages = [
            _MockChatMessage(
                role="user",
                content_blocks=[{"type": "text", "text": "Hello"}],
            ),
            _MockChatMessage(
                role="assistant",
                content_blocks=[],  # Empty
            ),
            _MockChatMessage(
                role="user",
                content_blocks=[{"type": "text", "text": "Still here"}],
            ),
        ]
        result = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(result) == 2

    def test_skip_system_and_tool_roles(self) -> None:
        messages = [
            _MockChatMessage(
                role="system",
                content_blocks=[{"type": "text", "text": "System prompt"}],
            ),
            _MockChatMessage(
                role="tool",
                content_blocks=[{"type": "text", "text": "Tool result"}],
            ),
            _MockChatMessage(
                role="user",
                content_blocks=[{"type": "text", "text": "User message"}],
            ),
        ]
        result = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(result) == 1

    def test_reconstruct_tool_calls_and_returns(self) -> None:
        started_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        finished_at = datetime(2026, 1, 1, 12, 0, 5, tzinfo=UTC)

        tool_call_success = _MockChatToolCall(
            id=UUID("00000000-0000-0000-0000-000000000001"),
            tool_name="get_daily_weather",
            arguments={"city": "Paris"},
            result={"temperature": 72, "conditions": "sunny"},
            status="success",
            started_at=started_at,
            finished_at=finished_at,
            call_metadata={"tool_call_id": "call_123"},
        )
        tool_call_error = _MockChatToolCall(
            id=UUID("00000000-0000-0000-0000-000000000002"),
            tool_name="get_something_else",
            arguments={"q": "x"},
            result=None,
            status="error",
            error="boom",
            started_at=datetime(2026, 1, 1, 12, 0, 10, tzinfo=UTC),
            finished_at=datetime(2026, 1, 1, 12, 0, 11, tzinfo=UTC),
            call_metadata={},
        )

        messages = [
            _MockChatMessage(
                role="assistant",
                content_blocks=[{"type": "text", "text": "Let me check."}],
                tool_calls=[tool_call_error, tool_call_success],
                created_at=started_at,
            )
        ]

        history = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(history) == 2
        assert isinstance(history[0], ModelResponse)
        assert isinstance(history[1], ModelRequest)

        response_parts = history[0].parts
        assert len(response_parts) == 3
        assert isinstance(response_parts[0], TextPart)
        assert isinstance(response_parts[1], ToolCallPart)
        assert isinstance(response_parts[2], ToolCallPart)

        assert response_parts[1].tool_name == "get_daily_weather"
        assert response_parts[1].args == {"city": "Paris"}
        assert response_parts[1].tool_call_id == "call_123"

        assert response_parts[2].tool_name == "get_something_else"
        assert response_parts[2].args == {"q": "x"}
        assert response_parts[2].tool_call_id == str(
            UUID("00000000-0000-0000-0000-000000000002")
        )

        request_parts = history[1].parts
        assert len(request_parts) == 2
        assert isinstance(request_parts[0], ToolReturnPart)
        assert request_parts[0].tool_name == "get_daily_weather"
        assert request_parts[0].content == {"temperature": 72, "conditions": "sunny"}
        assert request_parts[0].tool_call_id == "call_123"
        assert isinstance(request_parts[1], ToolReturnPart)
        assert request_parts[1].tool_call_id == str(tool_call_error.id)
        assert request_parts[1].content == failure_result(
            "tool_unavailable", retryable=False
        )

    def test_given_failed_tool_when_replayed_then_preserves_sanitized_result(
        self,
    ) -> None:
        # Arrange
        result = failure_result("transient_database_error")
        tool_call = _MockChatToolCall(
            tool_name="search_recipes",
            arguments={"query": "pasta"},
            result=result,
            status="error",
            call_metadata={"tool_call_id": "failed-1"},
        )
        messages = [
            _MockChatMessage(
                role="assistant",
                content_blocks=[{"type": "text", "text": "Search was unavailable"}],
                tool_calls=[tool_call],
            )
        ]

        # Act
        history = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]

        # Assert
        assert isinstance(history[1], ModelRequest)
        assert isinstance(history[1].parts[0], ToolReturnPart)
        assert history[1].parts[0].content == result

    @pytest.mark.parametrize(
        "metadata",
        [{"streaming": False, "error": True}, {"streaming": True}],
    )
    def test_given_incomplete_assistant_when_replayed_then_omits_its_calls(
        self,
        metadata: dict[str, bool],
    ) -> None:
        # Arrange
        messages = [
            _MockChatMessage(
                role="assistant",
                tool_calls=[
                    _MockChatToolCall(
                        tool_name="search_recipes", result={"recipes": []}
                    )
                ],
                message_metadata=metadata,
            )
        ]

        # Act
        history = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]

        # Assert
        assert history == []

    def test_tool_returns_fallbacks_and_empty_text(self) -> None:
        started_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        tool_call_no_metadata = _MockChatToolCall(
            id=UUID("00000000-0000-0000-0000-000000000003"),
            tool_name="get_daily_weather",
            arguments={"city": "Paris"},
            result={"temperature": 72, "conditions": "sunny"},
            status="success",
            started_at=started_at,
            finished_at=None,
            call_metadata={},
        )

        messages = [
            _MockChatMessage(
                role="assistant",
                content_blocks=[],
                tool_calls=[tool_call_no_metadata],
                created_at=started_at,
            )
        ]

        history = _convert_db_messages_to_pydantic_ai(messages)  # type: ignore[arg-type]
        assert len(history) == 2
        assert isinstance(history[0], ModelResponse)
        assert isinstance(history[1], ModelRequest)

        response_parts = history[0].parts
        assert len(response_parts) == 1
        assert isinstance(response_parts[0], ToolCallPart)
        assert response_parts[0].tool_name == "get_daily_weather"
        assert response_parts[0].args == {"city": "Paris"}
        assert response_parts[0].tool_call_id == str(
            UUID("00000000-0000-0000-0000-000000000003")
        )

        request_parts = history[1].parts
        assert len(request_parts) == 1
        assert isinstance(request_parts[0], ToolReturnPart)
        assert request_parts[0].tool_name == "get_daily_weather"
        assert request_parts[0].content == {"temperature": 72, "conditions": "sunny"}
        assert request_parts[0].tool_call_id == str(
            UUID("00000000-0000-0000-0000-000000000003")
        )
        assert request_parts[0].timestamp == started_at


class TestGenerateConversationTitle:
    """Tests for _generate_conversation_title helper."""

    def test_generates_title_with_date_and_time(self) -> None:
        title = _generate_conversation_title()
        assert title.startswith("Chat started ")
        # Should contain date format like "Jan 17, 2026"
        assert "at" in title


# -----------------------------------------------------------------------------
# Integration Tests for Endpoints
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_conversations_empty() -> None:
    """Test listing conversations when user has none."""
    user_id = uuid4()
    db = _FakeDbSession(conversations=[], total_count=0)

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get("/api/v1/chat/conversations")

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body["conversations"] == []
        assert body["total"] == 0
        assert body["has_more"] is False
        assert len(db.statements) == 2
        assert all(
            "recipe_names.user_id =" in str(statement) for statement in db.statements
        )
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_list_conversations_with_data() -> None:
    """Test listing conversations with existing data."""
    user_id = uuid4()
    conv1 = _MockConversation(user_id=user_id, title="First chat")
    conv2 = _MockConversation(user_id=user_id, title="Second chat")

    # Custom db session that returns count first, then conversations
    class _ConvListDbSession:
        def __init__(self):
            self._call_count = 0

        async def execute(self, stmt):
            self._call_count += 1
            if self._call_count == 1:
                # Count query
                result = _ExecuteResult()
                result._scalar_value = 2
                return result
            # Conversations query
            return _ExecuteResult(items=[conv1, conv2])

    db = _ConvListDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get("/api/v1/chat/conversations")

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert len(body["conversations"]) == 2
        assert body["total"] == 2
        assert body["has_more"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_list_conversations_pagination() -> None:
    """Test pagination parameters for conversation list."""
    user_id = uuid4()

    class _PaginatedDbSession:
        def __init__(self):
            self._call_count = 0

        async def execute(self, stmt):
            self._call_count += 1
            if self._call_count == 1:
                result = _ExecuteResult()
                result._scalar_value = 50  # 50 total conversations
                return result
            # Return 20 conversations (default limit)
            convs = [_MockConversation(user_id=user_id) for _ in range(20)]
            return _ExecuteResult(items=convs)

    db = _PaginatedDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/api/v1/chat/conversations", params={"limit": 20, "offset": 0}
            )

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert len(body["conversations"]) == 20
        assert body["total"] == 50
        assert body["has_more"] is True
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_get_message_history_conversation_not_found() -> None:
    """Test message history returns 404 for non-existent conversation."""
    user_id = uuid4()
    conversation_id = uuid4()

    class _NotFoundDbSession:
        def __init__(self) -> None:
            self.statements: list[Any] = []

        async def execute(self, stmt):
            self.statements.append(stmt)
            return _ExecuteResult(single=None)  # No conversation found

    db = _NotFoundDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/api/v1/chat/conversations/{conversation_id}/messages"
            )

        assert resp.status_code == status.HTTP_404_NOT_FOUND
        body = resp.json()
        assert "not found" in body["detail"].lower()
        assert len(db.statements) == 1
        assert "recipe_names.user_id =" in str(db.statements[0])
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_get_message_history_empty() -> None:
    """Test message history for conversation with no messages."""
    user_id = uuid4()
    conversation_id = uuid4()
    conv = _MockConversation(id=conversation_id, user_id=user_id)

    class _EmptyMessagesDbSession:
        def __init__(self):
            self._call_count = 0

        async def execute(self, stmt):
            self._call_count += 1
            if self._call_count == 1:
                # Conversation lookup
                return _ExecuteResult(single=conv)
            # Messages query - empty
            return _ExecuteResult(items=[])

    db = _EmptyMessagesDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/api/v1/chat/conversations/{conversation_id}/messages"
            )

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body["messages"] == []
        assert body["has_more"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_get_message_history_with_messages() -> None:
    """Test message history returns messages correctly."""
    user_id = uuid4()
    conversation_id = uuid4()
    conv = _MockConversation(id=conversation_id, user_id=user_id)

    msg1 = _MockChatMessage(
        role="user",
        content_blocks=[{"type": "text", "text": "Hello"}],
        created_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    msg2 = _MockChatMessage(
        role="assistant",
        content_blocks=[{"type": "text", "text": "Hi there!"}],
        created_at=datetime.now(UTC) - timedelta(minutes=4),
    )

    class _MessagesDbSession:
        def __init__(self):
            self._call_count = 0

        async def execute(self, stmt):
            self._call_count += 1
            if self._call_count == 1:
                return _ExecuteResult(single=conv)
            # Return newest-first (DESC) to simulate ORDER BY created_at DESC;
            # the endpoint reverses the list before responding (ascending order).
            return _ExecuteResult(items=[msg2, msg1])

    db = _MessagesDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/api/v1/chat/conversations/{conversation_id}/messages"
            )

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert len(body["messages"]) == 2
        assert body["messages"][0]["role"] == "user"
        assert body["messages"][1]["role"] == "assistant"
        assert body["has_more"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_get_message_history_pagination() -> None:
    """Test message history pagination with has_more flag."""
    user_id = uuid4()
    conversation_id = uuid4()
    conv = _MockConversation(id=conversation_id, user_id=user_id)

    # Create 51 messages to trigger has_more (limit + 1)
    messages = [
        _MockChatMessage(
            role="user",
            content_blocks=[{"type": "text", "text": f"Message {i}"}],
        )
        for i in range(51)
    ]

    class _PaginatedMessagesDbSession:
        def __init__(self):
            self._call_count = 0

        async def execute(self, stmt):
            self._call_count += 1
            if self._call_count == 1:
                return _ExecuteResult(single=conv)
            return _ExecuteResult(items=messages)

    db = _PaginatedMessagesDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/api/v1/chat/conversations/{conversation_id}/messages",
                params={"limit": 50},
            )

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        # Should return 50 messages (not 51) with has_more=True
        assert len(body["messages"]) == 50
        assert body["has_more"] is True
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_get_message_history_forbidden_different_user() -> None:
    """Test that accessing another user's conversation returns 404.

    Note: We return 404 rather than 403 to avoid leaking conversation existence
    information. The query filters by user_id so different user's conversations
    appear as "not found" rather than "forbidden".
    """
    current_user_id = uuid4()
    conversation_id = uuid4()

    # Scenario: Conversation with `conversation_id` belongs to a different user
    # than `current_user_id`. The query filters by user_id, so it returns None
    # as if the conversation doesn't exist.

    class _DifferentUserDbSession:
        async def execute(self, stmt):
            # Query filters by user_id, so this returns None
            # (conversation exists but doesn't match current user)
            return _ExecuteResult(single=None)

    db = _DifferentUserDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=current_user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/api/v1/chat/conversations/{conversation_id}/messages"
            )

        # Returns 404 to prevent information leakage
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        body = resp.json()
        assert "not found" in body["detail"].lower()
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_list_conversations_only_returns_user_owned() -> None:
    """Test that conversation list only returns conversations owned by current user.

    The endpoint filters by user_id, so other users' conversations are never visible.
    """
    current_user_id = uuid4()

    # Create conversations - only the ones belonging to current user should be returned
    recipe_id = uuid4()
    user_conv1 = _MockConversation(
        user_id=current_user_id,
        title="My chat 1",
        recipe_id=recipe_id,
        recipe_title="Tomato Soup",
        is_current_for_recipe=True,
    )
    user_conv2 = _MockConversation(user_id=current_user_id, title="My chat 2")
    # Note: Other user's conversations would not be returned by the filtered query

    class _FilteredConvDbSession:
        def __init__(self):
            self._call_count = 0

        async def execute(self, stmt):
            self._call_count += 1
            if self._call_count == 1:
                # Count query - only 2 conversations for this user
                result = _ExecuteResult()
                result._scalar_value = 2
                return result
            # Conversations query - already filtered by user_id
            return _ExecuteResult(items=[user_conv1, user_conv2])

    db = _FilteredConvDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=current_user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.get("/api/v1/chat/conversations")

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        # Should only see user's own conversations
        assert len(body["conversations"]) == 2
        assert body["total"] == 2
        # Verify all returned conversations have titles belonging to current user
        titles = [c["title"] for c in body["conversations"]]
        assert "My chat 1" in titles
        assert "My chat 2" in titles
        contextual = next(c for c in body["conversations"] if c["title"] == "My chat 1")
        general = next(c for c in body["conversations"] if c["title"] == "My chat 2")
        assert contextual["recipe_context"] == {
            "recipe_id": str(recipe_id),
            "recipe_title": "Tomato Soup",
            "is_current": True,
        }
        assert general["recipe_context"] is None
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


# -----------------------------------------------------------------------------
# Delete Conversation Tests
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_conversation_success() -> None:
    """Test successfully deleting a conversation."""
    user_id = uuid4()
    conversation_id = uuid4()
    conv = _MockConversation(id=conversation_id, user_id=user_id)

    class _DeleteDbSession:
        def __init__(self):
            self.deleted_objects = []
            self.commits = 0

        async def execute(self, stmt):
            # Return the conversation to be deleted
            return _ExecuteResult(single=conv)

        async def get(self, model, key):
            return None

        def add(self, obj):
            pass

        async def delete(self, obj):
            self.deleted_objects.append(obj)

        async def commit(self):
            self.commits += 1

    db = _DeleteDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.delete(f"/api/v1/chat/conversations/{conversation_id}")

        assert resp.status_code == status.HTTP_204_NO_CONTENT
        assert len(db.deleted_objects) == 1
        assert db.deleted_objects[0] == conv
        assert db.commits == 1
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_delete_conversation_not_found() -> None:
    """Test deleting a non-existent conversation returns 404."""
    user_id = uuid4()
    conversation_id = uuid4()

    class _NotFoundDbSession:
        async def execute(self, stmt):
            # Conversation not found
            return _ExecuteResult(single=None)

        async def scalar(self, stmt):
            return 0

        async def get(self, model, key):
            return None

        def add(self, obj):
            pass

        async def commit(self):
            pass

    db = _NotFoundDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.delete(f"/api/v1/chat/conversations/{conversation_id}")

        assert resp.status_code == status.HTTP_404_NOT_FOUND
        body = resp.json()
        assert "not found" in body["detail"].lower()
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_delete_conversation_wrong_user() -> None:
    """Test deleting another user's conversation returns 404."""
    user_id = uuid4()
    conversation_id = uuid4()

    # Conversation belongs to another user, not user_id
    class _WrongUserDbSession:
        async def execute(self, stmt):
            # Query filters by both conversation_id and user_id, so returns None
            return _ExecuteResult(single=None)

        async def scalar(self, stmt):
            return 0

        async def get(self, model, key):
            return None

        def add(self, obj):
            pass

        async def commit(self):
            pass

    db = _WrongUserDbSession()

    async def _override_get_db():
        yield db

    async def _override_current_user():
        return SimpleNamespace(id=user_id)

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _override_current_user

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            resp = await client.delete(f"/api/v1/chat/conversations/{conversation_id}")

        assert resp.status_code == status.HTTP_404_NOT_FOUND
        body = resp.json()
        assert "not found" in body["detail"].lower()
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
