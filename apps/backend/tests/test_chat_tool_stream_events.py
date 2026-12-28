"""Unit tests for tool lifecycle event handling in chat streaming."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.chat import (
    ToolResultPersistenceError,
    _add_rejected_proposal_fallback,
    _discard_unvalidated_recipe_proposals,
    _handle_agent_stream_event,
    _ToolCallStart,
)
from models.chat_tool_calls import ChatToolCall
from schemas.chat_content import AssistantMessage, MealProposalBlock, TextBlock
from services.chat_agent import ChatAgentDeps
from services.chat_agent.tool_recovery import failure_result


class _FakeSpan:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object] | None]] = []

    def add_event(
        self,
        name: str,
        attributes: dict[str, object] | None = None,
    ) -> None:
        self.events.append((name, attributes))


class _FakeDb:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.commits: int = 0

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


class _FakeDeps:
    def __init__(self, db: _FakeDb, *, lock: asyncio.Lock | None = None) -> None:
        self._db = db
        self._lock = lock or asyncio.Lock()

    @asynccontextmanager
    async def use_db(self) -> AsyncIterator[AsyncSession]:
        async with self._lock:
            yield cast(AsyncSession, self._db)

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock


class _LockAwareDb(_FakeDb):
    def __init__(self, holder_active: asyncio.Event) -> None:
        super().__init__()
        self._holder_active = holder_active
        self.commit_attempted_while_locked = False

    async def commit(self) -> None:
        if self._holder_active.is_set():
            self.commit_attempted_while_locked = True
        await super().commit()


class _FailedWriteDb(_FakeDb):
    async def commit(self) -> None:
        raise RuntimeError("private connection detail")


def test_model_cannot_emit_unvalidated_existing_recipe_card() -> None:
    proposal = MealProposalBlock(
        type="meal_proposal",
        proposal_id="proposal-1",
        date="2026-02-02",
        day_label="Monday",
        existing_recipe={"id": str(uuid4()), "title": "Unverified"},
    )
    message = AssistantMessage(blocks=[proposal])

    _discard_unvalidated_recipe_proposals(message, [])

    assert len(message.blocks) == 1
    assert isinstance(message.blocks[0], TextBlock)
    assert "alternative" in message.blocks[0].text


def test_model_special_proposals_remain_unchanged() -> None:
    proposal = MealProposalBlock(
        type="meal_proposal",
        proposal_id="proposal-2",
        date="2026-02-02",
        day_label="Monday",
        is_leftover=True,
    )
    message = AssistantMessage(blocks=[proposal])
    _discard_unvalidated_recipe_proposals(message, [])
    assert message.blocks == [proposal]


@pytest.mark.parametrize(
    ("tool_date", "same_recipe", "warns"),
    [
        ("2026-02-02", True, False),
        ("2026-02-03", True, True),
        ("2026-02-02", False, True),
    ],
)
def test_discarded_proposal_notice_requires_matching_tool_card(
    tool_date: str, same_recipe: bool, warns: bool
) -> None:
    recipe_id = str(uuid4())
    message = AssistantMessage(
        blocks=[
            MealProposalBlock(
                type="meal_proposal",
                proposal_id="proposal-1",
                date="2026-02-02",
                day_label="Monday",
                existing_recipe={"id": recipe_id.upper(), "title": "Recipe"},
            )
        ]
    )
    tool_blocks = [
        {
            "type": "meal_proposal",
            "date": tool_date,
            "existing_recipe": {"id": recipe_id if same_recipe else str(uuid4())},
        }
    ]
    _discard_unvalidated_recipe_proposals(message, tool_blocks)
    assert bool(message.blocks) is warns
    if warns:
        assert isinstance(message.blocks[0], TextBlock)
        assert "alternative" in message.blocks[0].text


@pytest.mark.parametrize("valid_id", [True, False])
def test_discarded_proposal_uses_canonical_uuid_matching(valid_id: bool) -> None:
    recipe_id = uuid4()
    message = AssistantMessage(
        blocks=[
            MealProposalBlock(
                type="meal_proposal",
                proposal_id="proposal-1",
                date="2026-02-02",
                day_label="Monday",
                existing_recipe={
                    "id": recipe_id.hex if valid_id else "malformed",
                    "title": "Recipe",
                },
            )
        ]
    )
    _discard_unvalidated_recipe_proposals(
        message,
        [
            {
                "type": "meal_proposal",
                "date": "2026-02-02",
                "existing_recipe": {"id": str(recipe_id)},
            }
        ],
    )
    assert bool(message.blocks) is not valid_id


@pytest.mark.parametrize(
    ("rejected", "has_card", "expected_fallback"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_rejected_proposal_fallback_only_for_empty_response(
    rejected: bool, has_card: bool, expected_fallback: bool
) -> None:
    message = AssistantMessage(blocks=[])
    tool_blocks = [{"type": "meal_proposal"}] if has_card else []
    _add_rejected_proposal_fallback(message, tool_blocks, rejected)
    assert bool(message.blocks) is expected_fallback
    if expected_fallback:
        assert isinstance(message.blocks[0], TextBlock)
        assert "alternative" in message.blocks[0].text


def test_unrelated_recipe_card_does_not_hide_rejection() -> None:
    message = AssistantMessage(blocks=[])
    _add_rejected_proposal_fallback(
        message, [{"type": "recipe_card", "title": "Other recipe"}], True
    )
    assert isinstance(message.blocks[0], TextBlock)
    assert "alternative" in message.blocks[0].text


@pytest.mark.asyncio
async def test_handle_agent_stream_event_emits_tool_started_and_result() -> None:
    from pydantic_ai.messages import (
        FunctionToolCallEvent,
        FunctionToolResultEvent,
        ToolCallPart,
        ToolReturnPart,
    )

    conversation_id = uuid4()
    message_id = uuid4()
    user_id = uuid4()

    db = _FakeDb()
    deps = _FakeDeps(db)
    tool_calls_by_id: dict[str, _ToolCallStart] = {}
    tool_call_order = [0]

    call_part = ToolCallPart(
        tool_name="get_daily_weather",
        args={"zip": "12345"},
        tool_call_id="call_1",
    )
    call_event = FunctionToolCallEvent(call_part)

    sse_started, output_started, blocks_started = await _handle_agent_stream_event(
        call_event,
        conversation_id=conversation_id,
        message_id=message_id,
        user_id=user_id,
        deps=cast(ChatAgentDeps, deps),
        tool_calls_by_id=tool_calls_by_id,
        tool_call_order=tool_call_order,
        request_id="req-1",
    )

    assert output_started is None
    assert blocks_started == []
    assert len(sse_started) > 0
    sse_started_str = "".join(sse_started)
    assert '"event":"tool.started"' in sse_started_str
    assert '"tool_call_id":"call_1"' in sse_started_str

    result_part = ToolReturnPart(
        tool_name="get_daily_weather",
        content={"temp": 72},
        tool_call_id="call_1",
    )
    result_event = FunctionToolResultEvent(result_part)

    sse_result, output_result, blocks_result = await _handle_agent_stream_event(
        result_event,
        conversation_id=conversation_id,
        message_id=message_id,
        user_id=user_id,
        deps=cast(ChatAgentDeps, deps),
        tool_calls_by_id=tool_calls_by_id,
        tool_call_order=tool_call_order,
        request_id="req-1",
    )

    assert output_result is None
    assert blocks_result == []
    assert len(sse_result) > 0
    sse_result_str = "".join(sse_result)
    assert '"event":"tool.result"' in sse_result_str
    assert '"tool_call_id":"call_1"' in sse_result_str
    assert '"status":"success"' in sse_result_str

    persisted = [obj for obj in db.added if isinstance(obj, ChatToolCall)]
    assert len(persisted) == 1
    assert persisted[0].message_id == message_id
    assert persisted[0].tool_name == "get_daily_weather"
    assert persisted[0].arguments == {"zip": "12345"}
    assert persisted[0].result == {"temp": 72}
    assert persisted[0].status == "success"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_handle_agent_stream_event_records_tool_lifecycle_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic_ai.messages import (
        FunctionToolCallEvent,
        FunctionToolResultEvent,
        ToolCallPart,
        ToolReturnPart,
    )

    conversation_id = uuid4()
    message_id = uuid4()
    user_id = uuid4()
    span = _FakeSpan()
    db = _FakeDb()
    deps = _FakeDeps(db)
    tool_calls_by_id: dict[str, _ToolCallStart] = {}
    tool_call_order = [0]

    monkeypatch.setattr("api.v1.chat.get_current_span", lambda: span)

    call_event = FunctionToolCallEvent(
        ToolCallPart(
            tool_name="get_daily_weather",
            args={"zip": "12345"},
            tool_call_id="call_1",
        )
    )
    await _handle_agent_stream_event(
        call_event,
        conversation_id=conversation_id,
        message_id=message_id,
        user_id=user_id,
        deps=cast(ChatAgentDeps, deps),
        tool_calls_by_id=tool_calls_by_id,
        tool_call_order=tool_call_order,
        request_id="req-1",
    )

    result_event = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="get_daily_weather",
            content={"temp": 72},
            tool_call_id="call_1",
        )
    )
    await _handle_agent_stream_event(
        result_event,
        conversation_id=conversation_id,
        message_id=message_id,
        user_id=user_id,
        deps=cast(ChatAgentDeps, deps),
        tool_calls_by_id=tool_calls_by_id,
        tool_call_order=tool_call_order,
        request_id="req-1",
    )

    assert [event_name for event_name, _attrs in span.events] == [
        "assistant_tool_started",
        "assistant_tool_completed",
    ]
    started_attrs = span.events[0][1] or {}
    completed_attrs = span.events[1][1] or {}
    assert started_attrs["product.telemetry.tool_names"] == "get_daily_weather"
    assert completed_attrs["product.telemetry.success"] is True
    assert "product.telemetry.latency_ms" in completed_attrs
    assert "tool_call_id" not in started_attrs
    assert "tool_call_id" not in completed_attrs


@pytest.mark.asyncio
async def test_given_exhausted_tool_when_result_arrives_then_persists_error_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic_ai.messages import FunctionToolResultEvent, ToolReturnPart

    # Arrange
    span = _FakeSpan()
    monkeypatch.setattr("api.v1.chat.get_current_span", lambda: span)
    db = _FakeDb()
    deps = _FakeDeps(db)
    tool_calls = {
        "failed-1": _ToolCallStart(
            tool_name="search_recipes",
            arguments={"query": "pasta"},
            started_at=datetime.now(UTC),
        )
    }
    result = failure_result("transient_database_error")
    event = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="search_recipes", content=result, tool_call_id="failed-1"
        )
    )

    # Act
    emitted, _, blocks = await _handle_agent_stream_event(
        event,
        conversation_id=uuid4(),
        message_id=uuid4(),
        user_id=uuid4(),
        deps=cast(ChatAgentDeps, deps),
        tool_calls_by_id=tool_calls,
        tool_call_order=[1],
        request_id="req-1",
    )

    # Assert
    assert blocks == []
    assert len(emitted) == 1
    assert '"status":"error"' in emitted[0]
    assert '"error_code":"transient_database_error"' in emitted[0]
    persisted = db.added[0]
    assert isinstance(persisted, ChatToolCall)
    assert persisted.status == "error"
    assert persisted.result == result
    metadata = persisted.call_metadata
    assert metadata is not None
    assert metadata["error_code"] == "transient_database_error"
    event_attributes = span.events[0][1]
    assert event_attributes is not None
    assert event_attributes["product.telemetry.success"] is False
    assert "private connection detail" not in emitted[0]


@pytest.mark.asyncio
async def test_given_failed_result_write_when_handled_then_does_not_emit_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pydantic_ai.messages import FunctionToolResultEvent, ToolReturnPart

    # Arrange
    db = _FailedWriteDb()
    event = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="search_recipes",
            content=failure_result("transient_database_error"),
            tool_call_id="failed-1",
        )
    )

    # Act and assert
    with pytest.raises(ToolResultPersistenceError):
        await _handle_agent_stream_event(
            event,
            conversation_id=uuid4(),
            message_id=uuid4(),
            user_id=uuid4(),
            deps=cast(ChatAgentDeps, _FakeDeps(db)),
            tool_calls_by_id={},
            tool_call_order=[0],
            request_id="req-1",
        )
    assert "Failed to persist failed assistant tool result" in caplog.text
    assert "private connection detail" not in caplog.text


@pytest.mark.asyncio
async def test_unavailable_proposal_is_reported_as_a_failed_tool() -> None:
    from pydantic_ai.messages import FunctionToolResultEvent, ToolReturnPart

    db = _FakeDb()
    event = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="propose_meal_for_day",
            content=failure_result(
                "recipe_unavailable",
                retryable=False,
                tool_name="propose_meal_for_day",
            ),
            tool_call_id="proposal-1",
        )
    )
    tool_calls = {
        "proposal-1": _ToolCallStart(
            tool_name="propose_meal_for_day",
            arguments={},
            started_at=datetime.now(UTC),
        )
    }

    emitted, _, blocks = await _handle_agent_stream_event(
        event,
        conversation_id=uuid4(),
        message_id=uuid4(),
        user_id=uuid4(),
        deps=cast(ChatAgentDeps, _FakeDeps(db)),
        tool_calls_by_id=tool_calls,
        tool_call_order=[1],
        request_id="req-1",
    )
    assert blocks == []
    assert '"status":"error"' in emitted[0]
    assert '"error_code":"recipe_unavailable"' in emitted[0]
    assert isinstance(db.added[0], ChatToolCall)
    assert db.added[0].status == "error"


@pytest.mark.asyncio
async def test_handle_agent_stream_event_waits_for_shared_db_lock() -> None:
    from pydantic_ai.messages import FunctionToolResultEvent, ToolReturnPart

    conversation_id = uuid4()
    message_id = uuid4()
    user_id = uuid4()

    shared_lock = asyncio.Lock()
    holder_active = asyncio.Event()
    db = _LockAwareDb(holder_active)
    deps = _FakeDeps(db, lock=shared_lock)
    tool_calls_by_id = {
        "call_1": _ToolCallStart(
            tool_name="search_recipes",
            arguments={"query": "chicken"},
            started_at=datetime.now(UTC),
            call_order=0,
        )
    }
    tool_call_order = [1]

    lock_held = asyncio.Event()
    release_lock = asyncio.Event()

    async def _hold_shared_db_lock() -> None:
        async with deps.use_db():
            holder_active.set()
            lock_held.set()
            await release_lock.wait()
            holder_active.clear()

    holder_task = asyncio.create_task(_hold_shared_db_lock())
    await lock_held.wait()

    result_event = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="search_recipes",
            content={"items": []},
            tool_call_id="call_1",
        )
    )

    handler_task = asyncio.create_task(
        _handle_agent_stream_event(
            result_event,
            conversation_id=conversation_id,
            message_id=message_id,
            user_id=user_id,
            deps=cast(ChatAgentDeps, deps),
            tool_calls_by_id=tool_calls_by_id,
            tool_call_order=tool_call_order,
            request_id="req-1",
        )
    )

    await asyncio.sleep(0)
    assert not handler_task.done()

    release_lock.set()
    await holder_task
    sse_events, result, emitted_blocks = await handler_task

    assert result is None
    assert emitted_blocks == []
    assert any('"event":"tool.result"' in event for event in sse_events)
    assert db.commit_attempted_while_locked is False
    assert db.commits == 1


def test_extract_tool_name_logs_warning_on_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from api.v1.chat import _extract_tool_name

    class _Part:
        pass

    with caplog.at_level("WARNING"):
        name = _extract_tool_name(_Part())

    assert name == "unknown"
    assert any("Tool name extraction failed" in msg for msg in caplog.messages)
