"""Chat assistant streaming endpoints."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from pydantic_ai import Agent as PydanticAgent, AgentRunResultEvent, UsageLimits
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.config import get_settings
from core.error_handler import get_correlation_id
from core.observability import (
    ProductTelemetryEventName,
    build_product_telemetry_attributes,
    get_current_span,
    get_tracer,
    record_product_telemetry_event,
)
from core.ratelimit import check_chat_creation_rate_limit, check_rate_limit
from core.security import (
    CHAT_CREATION_AUTHORIZATION_EXPIRATION,
    generate_chat_creation_authorization,
    verify_chat_creation_authorization,
)
from crud.user_preferences import UserPreferencesCRUD
from dependencies.auth import check_resource_access, get_current_user
from dependencies.db import get_db
from models.chat_conversations import ChatConversation, DeletedChatConversation
from models.chat_messages import ChatMessage
from models.chat_pending_actions import ChatPendingAction
from models.chat_tool_calls import ChatToolCall
from models.recipe_ingredients import RecipeIngredient
from models.recipes_names import Recipe
from models.users import User
from schemas.chat_content import AssistantMessage, MealProposalBlock, TextBlock
from schemas.chat_streaming import (
    ChatSseEvent,
    ChatStreamRequest,
    ConversationListResponse,
    ConversationSummary,
    MessageHistoryResponse,
    MessageSummary,
    RecipeConversationContext,
)
from schemas.chat_tools import ToolCancelRequest, ToolCancelResponse, ToolResultEnvelope
from services.ai.model_factory import ChatConfigurationError, get_chat_model_details
from services.chat_agent import (
    CHAT_SYSTEM_PROMPT,
    ChatAgentDeps,
    LiveRecipeContext,
    build_datetime_instructions,
    build_user_context_instructions,
    get_chat_agent,
    normalize_agent_output,
)
from services.chat_agent.tool_recovery import failure_result, is_failure_result
from services.chat_agent.training_capture import capture_training_sample
from services.memory_update import MemoryUpdateService


# -----------------------------------------------------------------------------
# Training Data Capture Helpers
# -----------------------------------------------------------------------------


def _extract_tool_definitions(agent: PydanticAgent[Any, Any]) -> list[dict[str, Any]]:
    """Extract tool definitions from a pydantic-ai Agent in OpenAI format.

    Returns a list of tool definitions compatible with OpenAI function calling
    and transformers' ``apply_chat_template(tools=...)``.
    This ensures the training data always reflects the *current* set of tools
    registered on the agent, so model and training stay in sync.
    """
    tools: list[dict[str, Any]] = []
    # pydantic-ai stores tools on _function_toolset.tools
    toolset = getattr(agent, "_function_toolset", None)
    if toolset is None:
        return tools
    for _name, tool in toolset.tools.items():
        td = tool.tool_def
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": td.name,
                    "description": td.description or "",
                    "parameters": td.parameters_json_schema,
                },
            }
        )
    return tools


@dataclass
class TrainingDataContext:
    """Context needed for building training data from an agent run."""

    agent_result: object
    tool_calls_by_id: dict[str, _ToolCallStart]
    raw_output: object


def _process_model_request_for_training(
    msg: ModelRequest,
    seen_user_msgs: set[str],
) -> list[dict[str, Any]]:
    """Process ModelRequest parts into training message format."""
    messages: list[dict[str, Any]] = []
    for part in msg.parts:
        if isinstance(part, SystemPromptPart):
            # Already extracted from the first ModelRequest in
            # _build_training_prompt_data — skip here to avoid duplicating
            # the system message on every subsequent turn.
            continue
        elif isinstance(part, UserPromptPart):
            # Deduplicate user messages (history + current)
            content_str = (
                part.content if isinstance(part.content, str) else str(part.content)
            )
            if content_str not in seen_user_msgs:
                seen_user_msgs.add(content_str)
                messages.append({"role": "user", "content": content_str})
        elif isinstance(part, ToolReturnPart):
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": part.tool_call_id,
                    "content": part.model_response_str(),
                }
            )
    return messages


def _process_model_response_for_training(msg: ModelResponse) -> dict[str, Any] | None:
    """Process ModelResponse into a single training assistant message."""
    text_parts: list[str] = []
    tool_calls_list: list[dict[str, Any]] = []

    for resp_part in msg.parts:
        if isinstance(resp_part, TextPart) and resp_part.content:
            text_parts.append(resp_part.content)
        elif isinstance(resp_part, ToolCallPart):
            tool_calls_list.append(
                {
                    "id": resp_part.tool_call_id,
                    "type": "function",
                    "function": {
                        "name": resp_part.tool_name,
                        "arguments": json.dumps(resp_part.args_as_dict()),
                    },
                }
            )

    if not text_parts and not tool_calls_list:
        return None

    assistant_msg: dict[str, Any] = {"role": "assistant"}
    if text_parts:
        assistant_msg["content"] = " ".join(text_parts)
    if tool_calls_list:
        assistant_msg["tool_calls"] = tool_calls_list
    return assistant_msg


def _build_training_prompt_data(
    agent_result: object,
    agent: PydanticAgent[Any, Any] | None = None,
    deps: ChatAgentDeps | None = None,
) -> dict[str, Any]:
    """Build training data that mirrors what pydantic-ai sends to the LLM API.

    Captures the exact information the model receives at inference time:

    * **System instructions** — reconstructed from the known static
      ``CHAT_SYSTEM_PROMPT`` constant plus the dynamic datetime and
      user-context sections built from ``deps``.  The chat agent uses
      ``instructions=`` (not ``system_prompt=``) so system content is never
      stored in ``ModelRequest.parts``; instead we reconstruct it here from
      the same helpers the agent callbacks delegate to.
    * **Conversation messages** — user prompts, assistant responses (with
      ``tool_calls``), and tool return values from ``all_messages()``.
    * **Tool definitions** — extracted from the live agent so the training
      data always reflects the exact function schemas the model was
      expected to use.

    Args:
        agent_result: The result from agent.run() with all_messages() method
        agent: Optional pydantic-ai Agent to extract tool schemas from
        deps: Optional ChatAgentDeps used to reconstruct dynamic system sections

    Returns:
        Dict with ``messages`` (list of ChatML message dicts) and ``tools``
        (list of OpenAI-format function definitions).
    """
    history_data: list[dict[str, Any]] = []

    # Reconstruct the full system prompt that was sent to the model.
    # The chat agent uses instructions= (not system_prompt=) so pydantic-ai
    # never stores system content in ModelRequest.parts.  We rebuild it from
    # the known static constant plus the same dynamic helpers the agent
    # callbacks delegate to.
    system_parts = [CHAT_SYSTEM_PROMPT]
    if deps is not None:
        system_parts.append(build_datetime_instructions(deps))
        system_parts.append(build_user_context_instructions(deps))
    history_data.append({"role": "system", "content": "".join(system_parts)})

    all_msgs = (
        agent_result.all_messages() if hasattr(agent_result, "all_messages") else []
    )

    # Track seen user messages to avoid duplicates from history
    seen_user_msgs: set[str] = set()

    for msg in all_msgs:
        if isinstance(msg, ModelRequest):
            request_msgs = _process_model_request_for_training(msg, seen_user_msgs)
            history_data.extend(request_msgs)
        elif isinstance(msg, ModelResponse):
            assistant_msg = _process_model_response_for_training(msg)
            if assistant_msg:
                history_data.append(assistant_msg)

    # Extract tool definitions from the live agent so the training data
    # always matches whichever tools are currently registered.
    tool_defs = _extract_tool_definitions(agent) if agent is not None else []

    return {"messages": history_data, "tools": tool_defs}


def _serialize_raw_output_for_training(raw_output: object) -> str:
    """Safely serialize raw LLM output for training data.

    Handles various output types with fallback serialization on failure.

    Args:
        raw_output: The raw output from the agent

    Returns:
        JSON string representation of the output
    """
    try:
        if hasattr(raw_output, "model_dump"):
            return json.dumps(raw_output.model_dump())
        elif isinstance(raw_output, dict):
            return json.dumps(raw_output)
        else:
            return str(raw_output)
    except (TypeError, ValueError) as exc:
        logger.warning("Failed to serialize raw output for training: %s", exc)
        # Fallback: convert to string representation
        return str(raw_output)


def _get_tokens_from_usage(usage: object) -> tuple[int | None, int | None]:
    """Extract prompt and completion tokens from a usage object or dict."""
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens")
        if prompt is None:
            prompt = usage.get("input_tokens")

        completion = usage.get("completion_tokens")
        if completion is None:
            completion = usage.get("output_tokens")
    else:
        prompt = getattr(usage, "prompt_tokens", None)
        if prompt is None:
            prompt = getattr(usage, "input_tokens", None)

        completion = getattr(usage, "completion_tokens", None)
        if completion is None:
            completion = getattr(usage, "output_tokens", None)
    return (prompt, completion)


def _sum_usage_from_messages(agent_result: object) -> tuple[int, int]:
    """Sum token usage from all ModelResponse messages."""
    from pydantic_ai.messages import ModelResponse

    all_msgs = (
        agent_result.all_messages() if hasattr(agent_result, "all_messages") else []
    )
    total_input = 0
    total_output = 0
    for msg in all_msgs:
        if isinstance(msg, ModelResponse) and hasattr(msg, "usage") and msg.usage:
            input_t, output_t = _get_tokens_from_usage(msg.usage)
            if input_t is not None:
                total_input += input_t
            if output_t is not None:
                total_output += output_t
    return (total_input, total_output)


def _extract_usage_metrics(
    agent_result: object | None,
) -> tuple[int | None, int | None, int | None]:
    """Extract token usage metrics from agent result.

    For streaming runs (especially Azure OpenAI), tries multiple approaches:
    1. Check agent_result.usage directly
    2. Sum usage from all ModelResponse messages in all_messages()
    3. Return None if unavailable
    """
    if agent_result is None:
        return (None, None, None)

    def _total_tokens(
        prompt_tokens: int | None, completion_tokens: int | None
    ) -> int | None:
        if prompt_tokens is not None and completion_tokens is not None:
            return prompt_tokens + completion_tokens
        if prompt_tokens is not None:
            return prompt_tokens
        if completion_tokens is not None:
            return completion_tokens
        return None

    # Try direct usage access first
    usage = getattr(agent_result, "usage", None)
    if usage is not None:
        prompt_tokens, completion_tokens = _get_tokens_from_usage(usage)
        if prompt_tokens is not None or completion_tokens is not None:
            return (
                prompt_tokens,
                completion_tokens,
                _total_tokens(prompt_tokens, completion_tokens),
            )

    # Fallback: sum usage from all ModelResponse messages (streaming)
    try:
        total_input, total_output = _sum_usage_from_messages(agent_result)
        if total_input > 0 or total_output > 0:
            return (
                total_input if total_input > 0 else None,
                total_output if total_output > 0 else None,
                _total_tokens(
                    total_input if total_input > 0 else None,
                    total_output if total_output > 0 else None,
                ),
            )
    except Exception as exc:
        logger.debug(f"Failed to extract usage from all_messages: {exc}")

    return (None, None, None)


def _extract_model_metadata(agent_result: object | None) -> tuple[str, str | None]:
    """Resolve model name/version for training samples."""
    if agent_result is not None:
        model_name = getattr(agent_result, "model_name", None)
        model_version = getattr(agent_result, "model_version", None)
        if model_name:
            return (str(model_name), str(model_version) if model_version else None)

    settings = get_settings()
    provider, model_name, _ = get_chat_model_details(settings)
    return (f"{provider}:{model_name}", None)


router = APIRouter(prefix="/chat", tags=["chat"])

logger = logging.getLogger(__name__)
DELETED_CHAT_RETENTION = timedelta(
    seconds=CHAT_CREATION_AUTHORIZATION_EXPIRATION
) + timedelta(hours=1)
MISSING_CHAT_DELETE_LIMIT = 100
MISSING_CHAT_DELETE_WINDOW = timedelta(hours=1)

# Initialize tracer for custom spans
_tracer = get_tracer(__name__)

# Maximum content length for SSE events before truncation
# Balances between useful preview and staying well under MAX_SSE_EVENT_BYTES
MAX_CONTENT_PREVIEW_CHARS: int = 500

# If the client's clock is wildly wrong, it can cause the agent to propose meals
# for the wrong week/year (e.g., "tomorrow" resolving to an old date).
# We treat large skews as invalid client context and fall back to server time.
MAX_CLIENT_SERVER_DATETIME_SKEW: timedelta = timedelta(hours=36)


def _resolve_current_datetime(
    client_datetime_str: str | None,
    *,
    server_now: datetime,
) -> datetime:
    """Resolve the datetime context to inject into the chat agent.

    The frontend sends an ISO timestamp for better timezone awareness, but the
    server must not trust it blindly because client clocks can be incorrect.
    When the client value is missing, invalid, or far from server time, we
    fall back to server_now.
    """
    if server_now.tzinfo is None:
        raise ValueError("server_now must be timezone-aware")

    if not client_datetime_str:
        return server_now

    try:
        parsed = datetime.fromisoformat(client_datetime_str.replace("Z", "+00:00"))
    except ValueError:
        return server_now

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)

    parsed_utc = parsed.astimezone(UTC)
    if abs(parsed_utc - server_now.astimezone(UTC)) > MAX_CLIENT_SERVER_DATETIME_SKEW:
        logger.warning(
            "Ignoring client current_datetime due to large skew: client=%s server=%s",
            parsed_utc.isoformat(),
            server_now.astimezone(UTC).isoformat(),
        )
        return server_now

    return parsed_utc


def _log_openai_http_error(exc: ModelHTTPError) -> None:
    """Log safe diagnostics for a direct OpenAI HTTP error."""
    provider_message = None
    # Authentication errors can echo part of the rejected API key.
    if exc.status_code not in (401, 403):
        body = exc.body if isinstance(exc.body, dict) else {}
        error = body.get("error", body)
        if isinstance(error, dict) and error.get("message"):
            provider_message = str(error["message"])[:300]
    logger.error(
        "Direct OpenAI chat request failed: status=%s model=%s "
        "error_type=%s error_code=%s message=%s",
        exc.status_code,
        exc.model_name,
        exc.provider_error_type,
        exc.provider_error_code,
        provider_message,
    )


def _get_user_friendly_error_message(
    exc: Exception,
    provider: str | None = None,
) -> str:
    """Convert technical exceptions to user-friendly error messages.

    Handles common AI API errors like rate limits and overloaded models
    with actionable guidance for users.
    """
    if isinstance(exc, ChatConfigurationError):
        logger.error("Chat configuration error: %s", exc)
        return (
            "Chat is temporarily unavailable due to a configuration issue. "
            "Please try again later."
        )
    provider_errors = {
        400: (
            "The AI provider rejected the request. Check the model and reasoning "
            "effort configuration, then try again."
        ),
        401: (
            "The AI provider rejected the request. Check the backend's API key, "
            "model access, and billing configuration."
        ),
        403: (
            "The AI provider rejected the request. Check the backend's API key, "
            "model access, and billing configuration."
        ),
        404: (
            "The AI model was not found. "
            "Check the backend's model configuration and access."
        ),
        429: (
            "The AI provider's rate limit or quota was reached. Try again later "
            "or check provider billing and limits."
        ),
    }
    if provider == "openai" and isinstance(exc, ModelHTTPError):
        _log_openai_http_error(exc)
        if exc.status_code == 400 and exc.provider_error_code == (
            "context_length_exceeded"
        ):
            return (
                "This conversation is too long for the AI to process. "
                "Please start a new conversation."
            )
        if exc.status_code in provider_errors:
            return provider_errors[exc.status_code]
    exc_str = str(exc).lower()

    # Gemini API overload / service unavailable
    if "503" in exc_str or "overloaded" in exc_str or "unavailable" in exc_str:
        return (
            "The AI service is currently experiencing high demand. "
            "Please wait a moment and try again."
        )

    # Rate limiting
    if "429" in exc_str or "rate limit" in exc_str or "quota" in exc_str:
        return (
            "You've sent too many requests. Please wait a minute before trying again."
        )

    # Timeout errors
    if "timeout" in exc_str or "timed out" in exc_str:
        return (
            "The request took too long to complete. "
            "Please try a simpler question or try again later."
        )

    # Model behavior errors (validation failures, etc.)
    if "unexpectedmodelbehavior" in exc_str or "output validation" in exc_str:
        return (
            "The AI had trouble generating a response. "
            "Please try rephrasing your question."
        )

    # Network/connection errors
    if "connection" in exc_str or "network" in exc_str:
        return (
            "There was a network issue connecting to the AI service. "
            "Please check your connection and try again."
        )

    # Fall back to a generic message for unknown errors
    logger.error("Unhandled chat error type: %s", type(exc).__name__)
    return "Something went wrong. Please try again."


async def _mark_message_as_failed(db: AsyncSession, message_id: UUID) -> None:
    """Mark a streaming message as failed during error cleanup.

    This prevents dangling placeholder messages when an error occurs mid-stream.
    Errors during cleanup are logged but not raised to avoid masking the original error.
    """
    try:
        # If an earlier DB operation failed, the session may be in an aborted
        # transaction state. Roll back so cleanup queries can run.
        await db.rollback()
        db_result = await db.execute(
            select(ChatMessage).where(ChatMessage.id == message_id)
        )
        orphaned_message = db_result.scalar_one_or_none()
        if orphaned_message and orphaned_message.message_metadata.get("streaming"):
            orphaned_message.message_metadata = {"streaming": False, "error": True}
            await db.commit()
    except Exception as exc:
        logger.error(
            "Failed to mark message as failed during error cleanup: %s",
            type(exc).__name__,
        )


# -----------------------------------------------------------------------------
# Conversation History Endpoints
# -----------------------------------------------------------------------------


def _conversation_summary(
    conversation: ChatConversation,
    recipe: Recipe | None = None,
) -> ConversationSummary:
    """Build the public summary without exposing recipe content."""
    recipe_id = getattr(conversation, "recipe_id", None)
    if recipe is None:
        recipe = getattr(conversation, "recipe", None)
    recipe_context = (
        RecipeConversationContext(
            recipe_id=recipe_id,
            recipe_title=recipe.name,
            is_current=getattr(conversation, "is_current_for_recipe", False),
        )
        if recipe_id is not None and recipe is not None
        else None
    )
    return ConversationSummary(
        id=conversation.id,
        title=conversation.title,
        created_at=conversation.created_at.isoformat(),
        last_activity_at=conversation.last_activity_at.isoformat(),
        recipe_context=recipe_context,
    )


async def _lock_owned_recipe(
    db: AsyncSession,
    *,
    recipe_id: UUID,
    user_id: UUID,
) -> Recipe | None:
    """Lock an authorized recipe as the lifecycle serialization boundary."""
    result = await db.execute(
        select(Recipe)
        .where(
            Recipe.id == recipe_id,
            Recipe.user_id == user_id,
        )
        .with_for_update()
    )
    return result.scalars().one_or_none()


async def _clear_current_recipe_conversation(
    db: AsyncSession,
    *,
    recipe_id: UUID,
    user_id: UUID,
) -> None:
    await db.execute(
        update(ChatConversation)
        .where(
            ChatConversation.user_id == user_id,
            ChatConversation.recipe_id == recipe_id,
            ChatConversation.is_current_for_recipe.is_(True),
        )
        .values(is_current_for_recipe=False)
    )


async def _persist_contextual_conversation(
    db: AsyncSession,
    *,
    recipe: Recipe,
    user_id: UUID,
) -> ChatConversation:
    conversation = ChatConversation(
        user_id=user_id,
        recipe_id=recipe.id,
        is_current_for_recipe=True,
        title=_generate_conversation_title(),
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return conversation


@router.get(
    "/conversations",
    response_model=ConversationListResponse,
    summary="List user conversations",
    description="Returns a paginated list of conversations for the authenticated user.",
)
async def list_conversations(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = 20,
    offset: int = 0,
) -> ConversationListResponse:
    """List all conversations for the current user with pagination."""
    # Validate and clamp pagination parameters
    limit = max(1, min(limit, 100))
    offset = max(0, offset)

    conversation_visibility = (
        ChatConversation.user_id == current_user.id,
        or_(
            ChatConversation.recipe_id.is_(None),
            ChatConversation.recipe.has(Recipe.user_id == current_user.id),
        ),
    )
    # Count only general conversations and contextual conversations whose
    # linked recipe is still owned by the caller.
    count_query = select(func.count(ChatConversation.id)).where(
        *conversation_visibility
    )
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Fetch conversations with pagination, ordered by most recent activity
    query = (
        select(ChatConversation)
        .where(*conversation_visibility)
        .options(selectinload(ChatConversation.recipe))
        .order_by(ChatConversation.last_activity_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(query)
    conversations = result.scalars().all()

    summaries = [_conversation_summary(conv) for conv in conversations]

    return ConversationListResponse(
        conversations=summaries,
        total=total,
        has_more=(offset + len(conversations)) < total,
    )


@router.post(
    "/recipes/{recipe_id}/conversations/resume",
    response_model=ConversationSummary,
    status_code=status.HTTP_200_OK,
    summary="Resume the current recipe conversation",
)
async def resume_recipe_conversation(
    recipe_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConversationSummary:
    """Return the current recipe thread, creating it when none exists."""
    recipe = await _lock_owned_recipe(
        db,
        recipe_id=recipe_id,
        user_id=current_user.id,
    )
    if recipe is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Recipe not found",
        )

    result = await db.execute(
        select(ChatConversation).where(
            ChatConversation.user_id == current_user.id,
            ChatConversation.recipe_id == recipe_id,
            ChatConversation.is_current_for_recipe.is_(True),
        )
    )
    conversation = result.scalars().one_or_none()
    if conversation is None:
        conversation = await _persist_contextual_conversation(
            db,
            recipe=recipe,
            user_id=current_user.id,
        )
    return _conversation_summary(conversation, recipe)


@router.post(
    "/recipes/{recipe_id}/conversations",
    response_model=ConversationSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new recipe conversation",
)
async def create_recipe_conversation(
    recipe_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConversationSummary:
    """Create and select a distinct current thread for a recipe."""
    recipe = await _lock_owned_recipe(
        db,
        recipe_id=recipe_id,
        user_id=current_user.id,
    )
    if recipe is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Recipe not found",
        )

    await _clear_current_recipe_conversation(
        db,
        recipe_id=recipe_id,
        user_id=current_user.id,
    )
    conversation = await _persist_contextual_conversation(
        db,
        recipe=recipe,
        user_id=current_user.id,
    )
    return _conversation_summary(conversation, recipe)


@router.post(
    "/conversations/{conversation_id}/select",
    response_model=ConversationSummary,
    status_code=status.HTTP_200_OK,
    summary="Select a recipe conversation",
)
async def select_recipe_conversation(
    conversation_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConversationSummary:
    """Make an authorized contextual conversation current for its recipe."""
    initial_result = await db.execute(
        select(ChatConversation).where(
            ChatConversation.id == conversation_id,
            ChatConversation.user_id == current_user.id,
            ChatConversation.recipe_id.is_not(None),
        )
    )
    initial_conversation = initial_result.scalars().one_or_none()
    if initial_conversation is None or initial_conversation.recipe_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    recipe = await _lock_owned_recipe(
        db,
        recipe_id=initial_conversation.recipe_id,
        user_id=current_user.id,
    )
    if recipe is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    selected_result = await db.execute(
        select(ChatConversation).where(
            ChatConversation.id == conversation_id,
            ChatConversation.user_id == current_user.id,
            ChatConversation.recipe_id == recipe.id,
        )
    )
    conversation = selected_result.scalars().one_or_none()
    if conversation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    if not conversation.is_current_for_recipe:
        await _clear_current_recipe_conversation(
            db,
            recipe_id=recipe.id,
            user_id=current_user.id,
        )
        conversation.is_current_for_recipe = True
        await db.commit()
        await db.refresh(conversation)
    return _conversation_summary(conversation, recipe)


async def _enforce_missing_chat_delete_limit(db: AsyncSession, user_id: UUID) -> None:
    recent = await db.scalar(
        select(func.count())
        .select_from(DeletedChatConversation)
        .where(
            DeletedChatConversation.user_id == user_id,
            DeletedChatConversation.deleted_at
            >= datetime.now(UTC) - MISSING_CHAT_DELETE_WINDOW,
        )
    )
    if recent is None:
        raise RuntimeError("Could not count recent conversation deletions")
    if recent >= MISSING_CHAT_DELETE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=("Too many missing conversation deletions. Please try again later."),
            headers={
                "Retry-After": str(int(MISSING_CHAT_DELETE_WINDOW.total_seconds()))
            },
        )


@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a conversation",
    description=(
        "Delete a conversation and all its messages. "
        "Requires the conversation to belong to the authenticated user."
    ),
    dependencies=[Depends(check_rate_limit)],
)
async def delete_conversation(
    conversation_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Delete a conversation and all its messages via cascade delete."""
    await _lock_chat_owner(db, current_user.id)
    # Verify conversation exists and belongs to user
    query = select(ChatConversation).where(
        ChatConversation.id == conversation_id,
        ChatConversation.user_id == current_user.id,
    )
    result = await db.execute(query)
    conversation = result.scalars().one_or_none()

    deleted = await db.get(DeletedChatConversation, (current_user.id, conversation_id))
    if deleted is None:
        if conversation is None:
            await _enforce_missing_chat_delete_limit(db, current_user.id)
        db.add(
            DeletedChatConversation(
                user_id=current_user.id,
                conversation_id=conversation_id,
                expires_at=datetime.now(UTC) + DELETED_CHAT_RETENTION,
            )
        )
    if conversation is None:
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    recipe_id = getattr(conversation, "recipe_id", None)
    was_current = getattr(conversation, "is_current_for_recipe", False)
    if recipe_id is not None:
        recipe = await _lock_owned_recipe(
            db,
            recipe_id=recipe_id,
            user_id=current_user.id,
        )
        if recipe is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found",
            )

        locked_result = await db.execute(
            select(ChatConversation).where(
                ChatConversation.id == conversation_id,
                ChatConversation.user_id == current_user.id,
                ChatConversation.recipe_id == recipe_id,
            )
        )
        conversation = locked_result.scalars().one_or_none()
        if conversation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found",
            )
        was_current = conversation.is_current_for_recipe

    replacement = None
    if recipe_id is not None and was_current:
        conversation.is_current_for_recipe = False
        await db.flush()
        replacement_result = await db.execute(
            select(ChatConversation)
            .where(
                ChatConversation.user_id == current_user.id,
                ChatConversation.recipe_id == recipe_id,
                ChatConversation.id != conversation_id,
            )
            .order_by(
                ChatConversation.last_activity_at.desc(),
                ChatConversation.created_at.desc(),
                ChatConversation.id.desc(),
            )
            .limit(1)
        )
        replacement = replacement_result.scalars().one_or_none()

    # Delete the conversation (messages will cascade delete automatically).
    await db.delete(conversation)
    if replacement is not None:
        # The prior current row was removed from the unique predicate by the
        # explicit flush above, so this promotion is safe in the final flush.
        replacement.is_current_for_recipe = True
    await db.commit()


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=MessageHistoryResponse,
    summary="Get message history",
    description="Returns paginated message history for a conversation.",
)
async def get_message_history(
    conversation_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = 50,
    before_id: UUID | None = None,
) -> MessageHistoryResponse:
    """Fetch message history for a conversation with optional cursor pagination."""
    # Validate and clamp limit parameter
    limit = max(1, min(limit, 200))

    # Verify conversation exists and belongs to user
    conv_query = select(ChatConversation).where(
        ChatConversation.id == conversation_id,
        ChatConversation.user_id == current_user.id,
        or_(
            ChatConversation.recipe_id.is_(None),
            ChatConversation.recipe.has(Recipe.user_id == current_user.id),
        ),
    )
    conv_result = await db.execute(conv_query)
    conversation = conv_result.scalars().one_or_none()
    if conversation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    # Build message query with cursor-based pagination
    query = select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id,
        ChatMessage.user_id == current_user.id,
    )

    # If before_id is provided, validate it belongs to this conversation and user
    if before_id is not None:
        cursor_query = select(ChatMessage.created_at).where(
            ChatMessage.id == before_id,
            ChatMessage.conversation_id == conversation_id,
            ChatMessage.user_id == current_user.id,
        )
        cursor_result = await db.execute(cursor_query)
        cursor_time = cursor_result.scalar()
        if cursor_time is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid before_id: message not found in this conversation",
            )
        query = query.where(ChatMessage.created_at < cursor_time)

    # Order by created_at descending to get the NEWEST messages, then reverse
    # for chronological display. This ensures that on initial load (no cursor),
    # the client always receives the most recent messages rather than the oldest.
    query = query.order_by(ChatMessage.created_at.desc()).limit(limit + 1)

    result = await db.execute(query)
    messages = list(result.scalars().all())

    # Determine if there are more (older) messages before the current page
    has_more = len(messages) > limit
    if has_more:
        messages = messages[:limit]

    # Reverse so the response is in ascending (oldest-first) chronological order
    messages = list(reversed(messages))

    summaries = [
        MessageSummary(
            id=msg.id,
            role=msg.role,
            content_blocks=msg.content_blocks,
            created_at=msg.created_at.isoformat(),
        )
        for msg in messages
    ]

    return MessageHistoryResponse(
        messages=summaries,
        has_more=has_more,
    )


# -----------------------------------------------------------------------------
# Helper Dataclasses and Functions
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _ToolCallStart:
    tool_name: str
    arguments: dict[str, object]
    started_at: datetime
    call_order: int = 0


class ToolResultPersistenceError(RuntimeError):
    """A failed tool result could not be recorded for later replay."""


# Maximum messages to include in history for multi-turn context.
# Kept low to avoid blowing past Gemini's practical token budget —
# each tool-call cycle can add thousands of tokens.
MAX_HISTORY_MESSAGES = 20


def _extract_text_from_blocks(content_blocks: list[dict[str, Any]]) -> str:
    """Extract text content from content_blocks JSONB field."""
    texts: list[str] = []
    for block in content_blocks:
        if block.get("type") == "text":
            text = block.get("text", "")
            if text:
                texts.append(text)
    return "\n".join(texts)


# ── token-budget helpers for conversation history ──────────────────
# When replaying older tool calls we only need enough detail for the
# model to maintain coherent context, *not* the full 15-recipe JSON
# blob that was returned originally.

_MAX_TOOL_RESULT_CHARS = 1_500  # ~375 tokens
_MAX_TOOL_ARGS_CHARS = 500  # ~125 tokens


def _truncate_json(data: Any, max_chars: int) -> Any:
    """Return *data* as-is if its JSON repr fits in *max_chars*.

    Otherwise return a compact summary string so the model still sees
    *something* useful without blowing up the context window.
    """
    import json as _json

    try:
        rendered = _json.dumps(data, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        rendered = str(data)

    if len(rendered) <= max_chars:
        return data

    # For dicts with a "recipes" list, produce a count summary
    if isinstance(data, dict) and "recipes" in data:
        recipe_list = data["recipes"]
        titles = [
            r.get("title", r.get("name", "?"))
            for r in recipe_list
            if isinstance(r, dict)
        ][:10]
        return {
            "total": data.get("total", len(recipe_list)),
            "titles": titles,
            "_truncated": True,
        }

    # Generic fallback: keep the first max_chars of text
    return rendered[:max_chars] + "…[truncated]"


def _convert_db_messages_to_pydantic_ai(  # noqa: C901
    messages: list[ChatMessage],
) -> list[ModelMessage]:
    """Convert database ChatMessage records to PydanticAI ModelMessage format.

    Args:
        messages: List of ChatMessage records from the database.

    Returns:
        List of ModelMessage for PydanticAI message_history.
    """
    result: list[ModelMessage] = []

    for msg in messages:
        metadata = getattr(msg, "message_metadata", {}) or {}
        if msg.role == "assistant" and (
            metadata.get("error") or metadata.get("streaming")
        ):
            continue
        if msg.role == "user":
            text_content = _extract_text_from_blocks(msg.content_blocks)
            if not text_content:
                continue
            result.append(
                ModelRequest(
                    parts=[
                        UserPromptPart(
                            content=text_content,
                            timestamp=msg.created_at,
                        )
                    ],
                )
            )
        elif msg.role == "assistant":
            parts: list[TextPart | ToolCallPart] = []
            text_content = _extract_text_from_blocks(msg.content_blocks)
            if text_content:
                parts.append(TextPart(content=text_content))

            tool_calls: list[ChatToolCall] = sorted(
                getattr(msg, "tool_calls", []),
                key=lambda tool_call: tool_call.started_at,
            )
            for tool_call in tool_calls:
                tool_call_id = tool_call.call_metadata.get(
                    "tool_call_id",
                    str(tool_call.id),
                )
                parts.append(
                    ToolCallPart(
                        tool_name=tool_call.tool_name,
                        args=_truncate_json(tool_call.arguments, _MAX_TOOL_ARGS_CHARS),
                        tool_call_id=tool_call_id,
                    )
                )

            if parts:
                result.append(
                    ModelResponse(
                        parts=parts,
                        model_name="historical",
                        timestamp=msg.created_at,
                    )
                )

            if tool_calls:
                return_parts = [
                    ToolReturnPart(
                        tool_name=tool_call.tool_name,
                        content=_truncate_json(
                            tool_call.result
                            or (
                                failure_result("tool_unavailable", retryable=False)
                                if tool_call.status == "error"
                                else {}
                            ),
                            _MAX_TOOL_RESULT_CHARS,
                        ),
                        tool_call_id=tool_call.call_metadata.get(
                            "tool_call_id", str(tool_call.id)
                        ),
                        timestamp=tool_call.finished_at or tool_call.started_at,
                    )
                    for tool_call in tool_calls
                ]
                if return_parts:
                    result.append(ModelRequest(parts=return_parts))

    return result


async def _load_conversation_history(
    db: AsyncSession,
    *,
    conversation_id: UUID,
    user_id: UUID,
    limit: int = MAX_HISTORY_MESSAGES,
) -> list[ModelMessage]:
    """Load previous messages from a conversation for multi-turn context."""
    query = (
        select(ChatMessage)
        .options(selectinload(ChatMessage.tool_calls))
        .where(
            ChatMessage.conversation_id == conversation_id,
            ChatMessage.user_id == user_id,
        )
        .order_by(ChatMessage.created_at.asc())
        .limit(limit)
    )
    result = await db.execute(query)
    messages = list(result.scalars().all())
    return _convert_db_messages_to_pydantic_ai(messages)


async def _update_conversation_activity(
    db: AsyncSession,
    *,
    conversation_id: UUID,
) -> None:
    """Update conversation's last_activity_at timestamp."""
    result = await db.execute(
        select(ChatConversation).where(ChatConversation.id == conversation_id)
    )
    conversation = result.scalars().one_or_none()
    if conversation:
        conversation.last_activity_at = datetime.now(UTC)


async def _get_pending_action(
    db: AsyncSession,
    *,
    proposal_id: UUID,
    user_id: UUID,
) -> ChatPendingAction | None:
    result = await db.execute(
        select(ChatPendingAction).where(
            ChatPendingAction.id == proposal_id,
            ChatPendingAction.user_id == user_id,
        )
    )
    return result.scalars().one_or_none()


def _generate_conversation_title() -> str:
    """Generate a user-friendly conversation title from current timestamp."""
    now = datetime.now(UTC)
    return now.strftime("Chat started %b %d, %Y at %I:%M %p")


async def _lock_chat_owner(db: AsyncSession, user_id: UUID) -> None:
    """Serialize creation and deletion, including requests for absent IDs."""
    await db.execute(
        select(User.id).where(User.id == user_id).with_for_update(key_share=True)
    )


@router.post(
    "/conversations/{conversation_id}/creation-authorization",
    dependencies=[Depends(check_chat_creation_rate_limit)],
    description=(
        "Obtain a short-lived authorization before streaming the first message "
        "of a client-created conversation."
    ),
)
async def authorize_conversation_creation(
    conversation_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str]:
    """Authorize a short-lived creation request before the stream is dispatched."""
    await _lock_chat_owner(db, current_user.id)
    if await db.get(DeletedChatConversation, (current_user.id, conversation_id)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )
    existing = await db.execute(
        select(ChatConversation).where(ChatConversation.id == conversation_id)
    )
    conversation = existing.scalars().one_or_none()
    if conversation is not None:
        conversation = check_resource_access(
            conversation,
            current_user,
            allow_admin_override=False,
            not_found_message="Conversation not found",
        )
        if conversation.recipe_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Recipe conversations cannot be created through this endpoint.",
            )
    authorization = generate_chat_creation_authorization(
        current_user.id, conversation_id
    )
    await db.commit()
    return {"creation_authorization": authorization}


async def _get_or_create_conversation(
    db: AsyncSession,
    *,
    conversation_id: UUID,
    current_user: User,
    title: str | None = None,
    creation_authorization: str | None = None,
) -> ChatConversation:
    await _lock_chat_owner(db, current_user.id)
    if await db.get(DeletedChatConversation, (current_user.id, conversation_id)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )
    result = await db.execute(
        select(ChatConversation).where(ChatConversation.id == conversation_id)
    )
    conversation = result.scalars().one_or_none()
    if conversation is not None:
        return check_resource_access(
            conversation,
            current_user,
            allow_admin_override=False,
            not_found_message="Conversation not found",
        )

    if not creation_authorization:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Unable to start this conversation. If you're using an older app "
                "version, reload the page and try again."
            ),
        )
    if not verify_chat_creation_authorization(
        creation_authorization, current_user.id, conversation_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Conversation creation authorization is invalid or expired.",
        )
    conversation = ChatConversation(
        id=conversation_id,
        user_id=current_user.id,
        title=title or _generate_conversation_title(),
    )
    db.add(conversation)
    await db.commit()
    return conversation


def _format_live_recipe_ingredient(recipe_ingredient: Any) -> str:
    """Format authoritative ingredient data for the live agent context."""
    parts = [
        str(value)
        for value in (
            recipe_ingredient.quantity_value,
            recipe_ingredient.quantity_unit,
            recipe_ingredient.ingredient.ingredient_name,
        )
        if value is not None and str(value).strip()
    ]
    ingredient = " ".join(parts)
    prep = recipe_ingredient.prep or {}
    if prep:
        ingredient = f"{ingredient} ({json.dumps(prep, sort_keys=True)})"
    if recipe_ingredient.is_optional:
        ingredient = f"{ingredient} (optional)"
    if recipe_ingredient.user_notes:
        ingredient = f"{ingredient} — {recipe_ingredient.user_notes}"
    return ingredient


async def _load_live_recipe_context(
    db: AsyncSession,
    *,
    recipe_id: UUID,
    current_user: User,
) -> LiveRecipeContext:
    """Load and authorize authoritative recipe data for a contextual stream."""
    result = await db.execute(
        select(Recipe)
        .where(Recipe.id == recipe_id)
        .options(
            selectinload(Recipe.recipeingredients).selectinload(
                RecipeIngredient.ingredient
            )
        )
    )
    recipe = check_resource_access(
        result.scalars().one_or_none(),
        current_user,
        allow_admin_override=False,
        not_found_message="Recipe not found",
    )
    return LiveRecipeContext(
        recipe_id=recipe.id,
        title=recipe.name,
        description=recipe.description,
        prep_time_minutes=recipe.prep_time_minutes,
        cook_time_minutes=recipe.cook_time_minutes,
        total_time_minutes=recipe.total_time_minutes,
        serving_min=recipe.serving_min,
        serving_max=recipe.serving_max,
        notes=recipe.user_notes,
        ingredients=tuple(
            _format_live_recipe_ingredient(recipe_ingredient)
            for recipe_ingredient in recipe.recipeingredients
        ),
        instructions=tuple(recipe.instructions or ()),
    )


async def _create_assistant_message(
    db: AsyncSession,
    *,
    message_id: UUID,
    conversation_id: UUID,
    user_id: UUID,
) -> ChatMessage:
    """Create a placeholder assistant message before streaming starts.

    This ensures the chat_messages record exists before any tool calls
    are persisted, satisfying the foreign key constraint on chat_tool_calls.
    The content_blocks will be updated with the final response when streaming
    completes.
    """
    message = ChatMessage(
        id=message_id,
        conversation_id=conversation_id,
        user_id=user_id,
        role="assistant",
        content_blocks=[],  # Will be populated when streaming completes
        metadata={"streaming": True},
    )
    db.add(message)
    await db.commit()
    return message


def _extract_tool_name(part: object) -> str:
    tool_name = getattr(part, "tool_name", None) or getattr(part, "name", None)
    if not tool_name:
        logger.warning(
            "Tool name extraction failed for tool part type=%s",
            type(part).__name__,
        )
        return "unknown"
    return str(tool_name)


def _extract_tool_arguments(part: object) -> dict[str, object]:
    arguments = getattr(part, "args", None) or getattr(part, "arguments", None)
    if isinstance(arguments, dict):
        return {str(key): value for key, value in arguments.items()}
    return {}


def _truncate_large_fields_for_sse(
    result: dict[str, object] | None,
) -> dict[str, object] | None:
    """Remove or truncate large fields from tool results for SSE events.

    Tool results are persisted to the database in full, but SSE events have
    a 16KB size limit. This function creates a safe copy for SSE transmission
    by removing large content fields that would exceed the limit.

    The agent already has access to the full content during execution - this
    truncation only affects what gets sent to the frontend for display.
    """
    if result is None:
        return None

    # Create a shallow copy to avoid modifying the original.
    # This is safe because we only replace top-level values, not mutate nested objects.
    sse_safe_result = dict(result)

    # Remove large content fields that are commonly returned by tools
    # The AI already has this content in context; it doesn't need it in the SSE stream
    if "content" in sse_safe_result:
        content = sse_safe_result["content"]
        if isinstance(content, str) and len(content) > MAX_CONTENT_PREVIEW_CHARS:
            # Replace with a truncated summary
            sse_safe_result["content"] = (
                content[:MAX_CONTENT_PREVIEW_CHARS] + "... (truncated for display)"
            )

    # Handle search_recipes results - only stream query info, not the full results
    # The AI already has the results; the frontend doesn't need them in the SSE stream
    if "recipes" in sse_safe_result:
        recipes = sse_safe_result["recipes"]
        total_results = sse_safe_result.get("total_results")
        if isinstance(total_results, int):
            total = total_results
        elif isinstance(recipes, list):
            total = len(recipes)
        else:
            total = 0
        sse_safe_result["recipes"] = f"({total} recipes found)"

    return sse_safe_result


def _proposal_recipe_uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _discard_unvalidated_recipe_proposals(
    message: AssistantMessage, tool_blocks: list[dict[str, Any]]
) -> None:
    validated = {
        (block.get("date"), recipe_id)
        for block in tool_blocks
        if block.get("type") == "meal_proposal"
        and isinstance((recipe := block.get("existing_recipe")), dict)
        and (recipe_id := _proposal_recipe_uuid(recipe.get("id"))) is not None
    }
    discarded = [
        block
        for block in message.blocks
        if isinstance(block, MealProposalBlock) and block.existing_recipe is not None
    ]
    message.blocks = [block for block in message.blocks if block not in discarded]
    if any(
        (block.date, _proposal_recipe_uuid(block.existing_recipe.id)) not in validated
        for block in discarded
        if block.existing_recipe is not None
    ):
        logger.info("meal_proposal_validation_rejected reason=unvalidated_output")
        message.blocks.append(
            TextBlock(
                type="text",
                text="I couldn't validate that recipe. Ask me to find an alternative.",
            )
        )


def _add_rejected_proposal_fallback(
    message: AssistantMessage, tool_blocks: list[dict[str, Any]], rejected: bool
) -> None:
    if not rejected or any(
        block.get("type") == "meal_proposal" for block in tool_blocks
    ):
        return
    if any(
        not isinstance(block, TextBlock)
        or (block.text.strip() and block.text != "Unable to parse agent response.")
        for block in message.blocks
    ):
        return
    message.blocks = [
        TextBlock(
            type="text",
            text="I couldn't propose that meal. Ask me to find an alternative.",
        )
    ]


def _extract_interactive_blocks_from_tool_result(
    result: dict[str, object] | None,
) -> list[dict[str, Any]]:
    """Extract interactive content blocks from tool results.

    Interactive blocks (recipe cards, meal proposals) require user acceptance
    and are automatically included in the final response. This extracts them
    from tool results for SSE streaming and database persistence.

    Args:
        result: The tool result dictionary, or None

    Returns:
        List of content block dicts (e.g., recipe_card, meal_proposal)
    """
    if not isinstance(result, dict):
        return []

    blocks: list[dict[str, Any]] = []

    # Extract recipe_card from suggest_recipe tool
    if "recipe_card" in result:
        recipe_card = result["recipe_card"]
        if isinstance(recipe_card, dict) and recipe_card.get("type") == "recipe_card":
            blocks.append(recipe_card)

    # Extract meal_proposal from propose_meal_for_day tool
    if "meal_proposal" in result:
        meal_proposal = result["meal_proposal"]
        if (
            isinstance(meal_proposal, dict)
            and meal_proposal.get("type") == "meal_proposal"
        ):
            blocks.append(meal_proposal)

    return blocks


def _record_tool_lifecycle_event_on_current_span(
    *,
    event: ProductTelemetryEventName,
    request_id: str,
    conversation_id: UUID,
    tool_name: str,
    success: bool | None = None,
    latency_ms: int | None = None,
    error_type: str | None = None,
) -> None:
    """Attach supplemental tool lifecycle metadata to the active assistant span."""
    attrs = build_product_telemetry_attributes(
        event=event,
        feature_name="assistant",
        request_id=request_id,
        conversation_id=str(conversation_id),
        success=success,
        latency_ms=latency_ms,
        error_type=error_type,
        tool_count=1,
        tool_names=[tool_name],
        streamed=True,
    )
    get_current_span().add_event(event.value, attributes=attrs)


async def _handle_agent_stream_event(  # noqa: C901
    event: object,
    *,
    conversation_id: UUID,
    message_id: UUID,
    user_id: UUID,
    deps: ChatAgentDeps,
    tool_calls_by_id: dict[str, _ToolCallStart],
    tool_call_order: list[int],
    request_id: str,
) -> tuple[list[str], object | None, list[dict[str, Any]]]:
    """Handle a single agent stream event and return SSE events to emit.

    Returns:
        A tuple of (list of SSE event strings, optional final result, emitted blocks).
        The list may contain multiple events (e.g., tool.result + blocks.append).
        Emitted blocks are content blocks from tool results (e.g., recipe_card).
    """
    if isinstance(event, FunctionToolCallEvent):
        tool_name = _extract_tool_name(event.part)
        arguments = _extract_tool_arguments(event.part)
        current_order = tool_call_order[0]
        tool_call_order[0] += 1
        tool_calls_by_id[event.tool_call_id] = _ToolCallStart(
            tool_name=tool_name,
            arguments=arguments,
            started_at=datetime.now(UTC),
            call_order=current_order,
        )
        _record_tool_lifecycle_event_on_current_span(
            event=ProductTelemetryEventName.ASSISTANT_TOOL_STARTED,
            request_id=request_id,
            conversation_id=conversation_id,
            tool_name=tool_name,
        )
        return (
            [
                ChatSseEvent(
                    event="tool.started",
                    conversation_id=conversation_id,
                    message_id=message_id,
                    data={
                        "tool_call_id": event.tool_call_id,
                        "tool_name": tool_name,
                        "arguments": arguments,
                    },
                ).to_sse()
            ],
            None,
            [],
        )

    if isinstance(event, FunctionToolResultEvent):
        tool_start = tool_calls_by_id.get(event.tool_call_id)
        tool_name = tool_start.tool_name if tool_start else "unknown"
        arguments = tool_start.arguments if tool_start else {}
        started_at = tool_start.started_at if tool_start else datetime.now(UTC)
        finished_at = datetime.now(UTC)
        duration_ms = (finished_at - started_at).total_seconds() * 1000

        result_content = event.part.content
        if isinstance(result_content, dict):
            persisted_result: dict[str, object] | None = result_content
        elif result_content is None:
            persisted_result = None
        elif isinstance(result_content, BaseModel):
            # Handle Pydantic models (e.g., MealPlanHistoryResponse)
            # by converting to dict
            try:
                persisted_result = result_content.model_dump(mode="json")
            except (TypeError, ValueError) as e:
                logger.warning(
                    "Failed to serialize BaseModel %s: %s",
                    type(result_content).__name__,
                    e,
                )
                persisted_result = {"error": "serialization_failed"}
        else:
            logger.warning(
                "Tool result content had unexpected type %s; coercing to string",
                type(result_content).__name__,
            )
            persisted_result = {"content": str(result_content)}

        failure = persisted_result if is_failure_result(persisted_result) else None
        failed = failure is not None
        error_code = str(failure["error_code"]) if failure else None
        _record_tool_lifecycle_event_on_current_span(
            event=ProductTelemetryEventName.ASSISTANT_TOOL_COMPLETED,
            request_id=request_id,
            conversation_id=conversation_id,
            tool_name=tool_name,
            success=not failed,
            latency_ms=int(duration_ms),
            error_type=error_code,
        )

        async with deps.use_db() as db:
            db.add(
                ChatToolCall(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    user_id=user_id,
                    tool_name=tool_name,
                    arguments=arguments,
                    result=persisted_result,
                    status="error" if failed else "success",
                    error=str(failure["message"]) if failure else None,
                    started_at=started_at,
                    finished_at=finished_at,
                    call_metadata={
                        "tool_call_id": event.tool_call_id,
                        "source": "pydantic_ai",
                        **({"error_code": error_code} if failed else {}),
                    },
                )
            )
            try:
                await db.commit()
            except Exception as exc:
                if failed:
                    logger.error(
                        "Failed to persist failed assistant tool result: %s",
                        type(exc).__name__,
                    )
                    raise ToolResultPersistenceError(
                        "Unable to save assistant tool result"
                    ) from None
                raise

        # Build list of SSE events to emit
        sse_events: list[str] = []

        # Emit tool.result event with truncated content to avoid SSE payload size limits
        # The full result is already persisted to the database above
        sse_safe_result = _truncate_large_fields_for_sse(persisted_result)
        sse_events.append(
            ChatSseEvent(
                event="tool.result",
                conversation_id=conversation_id,
                message_id=message_id,
                data={
                    "tool_call_id": event.tool_call_id,
                    "tool_name": tool_name,
                    "status": "error" if failed else "success",
                    "result": sse_safe_result,
                    **({"error_code": error_code} if failed else {}),
                },
            ).to_sse()
        )

        # Extract and emit interactive blocks from tool results.
        # These blocks require user acceptance (recipe cards, meal proposals) and
        # are automatically included in the final response - the agent does not
        # need to manually add them to its output blocks.
        emitted_blocks = (
            []
            if failed
            else _extract_interactive_blocks_from_tool_result(persisted_result)
        )

        for block in emitted_blocks:
            sse_events.append(
                ChatSseEvent(
                    event="blocks.append",
                    conversation_id=conversation_id,
                    message_id=message_id,
                    data={"blocks": [block]},
                ).to_sse()
            )

        return (sse_events, None, emitted_blocks)

    if isinstance(event, AgentRunResultEvent):
        result = event.result
        # Return the full result object so callers can access new_messages()
        return ([], result, [])

    return ([], None, [])


@router.post(
    "/actions/{proposal_id}/accept",
    response_model=ToolResultEnvelope,
    dependencies=[Depends(check_rate_limit)],
)
async def accept_chat_action(
    proposal_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ToolResultEnvelope:
    """Accept (and execute) a previously proposed DB-mutating action.

    This endpoint enforces explicit user confirmation by requiring the action
    to exist in `chat_pending_actions` and to be owned by the authenticated
    user.
    """

    action = await _get_pending_action(
        db,
        proposal_id=proposal_id,
        user_id=current_user.id,
    )
    if action is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Action not found",
        )

    if action.status != "proposed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Action is not in proposed state (status={action.status})",
        )

    now = datetime.now(UTC)
    action.accepted_at = now

    # MVP: DB-mutating tool execution is intentionally not implemented yet.
    # We still record acceptance and persist an auditable tool call record.
    error_message = "Tool execution is not implemented yet."
    action.status = "failed"
    action.executed_at = now
    action.updated_at = now
    action.error = error_message

    tool_call = ChatToolCall(
        conversation_id=action.conversation_id,
        message_id=action.message_id,
        user_id=action.user_id,
        tool_name=action.tool_name,
        arguments=action.arguments,
        status="error",
        error=error_message,
        started_at=now,
        finished_at=now,
        call_metadata={"proposal_id": str(action.id)},
    )
    db.add(tool_call)
    await db.commit()

    return ToolResultEnvelope(
        proposal_id=action.id,
        tool_name=action.tool_name,
        status="error",
        error=error_message,
    )


@router.post(
    "/actions/{proposal_id}/cancel",
    response_model=ToolCancelResponse,
    dependencies=[Depends(check_rate_limit)],
)
async def cancel_chat_action(
    proposal_id: UUID,
    payload: ToolCancelRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ToolCancelResponse:
    """Cancel a proposed DB-mutating action.

    Cancellations are retained (status + optional reason) for transparency and
    future analytics.
    """

    action = await _get_pending_action(
        db,
        proposal_id=proposal_id,
        user_id=current_user.id,
    )
    if action is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Action not found",
        )

    if action.status != "proposed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Action is not in proposed state (status={action.status})",
        )

    now = datetime.now(UTC)
    action.status = "canceled"
    action.cancel_reason = payload.reason
    action.canceled_at = now
    action.updated_at = now
    await db.commit()

    return ToolCancelResponse(
        proposal_id=action.id,
        status="canceled",
        cancel_reason=action.cancel_reason,
    )


@router.post(
    "/conversations/{conversation_id}/messages/stream",
    response_class=StreamingResponse,
    dependencies=[Depends(check_rate_limit)],
    description=(
        "Stream a reply. New conversations require a creation authorization; "
        "existing conversations do not."
    ),
)
async def stream_chat_message(  # noqa: C901
    conversation_id: UUID,
    payload: ChatStreamRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> StreamingResponse:
    """Stream assistant responses using the canonical SSE envelope."""
    message_id = uuid4()

    # Enforce scoping. If the conversation doesn't exist yet, create it so the
    # client can choose the UUID and begin streaming immediately.
    conversation = await _get_or_create_conversation(
        db,
        conversation_id=conversation_id,
        current_user=current_user,
        title=payload.title,
        creation_authorization=payload.creation_authorization,
    )

    recipe_context = None
    if conversation.recipe_id is not None:
        recipe_context = await _load_live_recipe_context(
            db,
            recipe_id=conversation.recipe_id,
            current_user=current_user,
        )

    # Save the user's message to the conversation
    user_message = ChatMessage(
        conversation_id=conversation_id,
        user_id=current_user.id,
        role="user",
        content_blocks=[{"type": "text", "text": payload.content}],
        metadata={},
    )
    db.add(user_message)

    # Update conversation activity timestamp
    await _update_conversation_activity(db, conversation_id=conversation_id)
    await db.commit()

    # Create assistant message placeholder before streaming. This ensures the
    # chat_messages record exists before any tool calls are persisted, which
    # satisfies the foreign key constraint on chat_tool_calls.
    await _create_assistant_message(
        db,
        message_id=message_id,
        conversation_id=conversation_id,
        user_id=current_user.id,
    )

    # Load conversation history for multi-turn context
    message_history = await _load_conversation_history(
        db,
        conversation_id=conversation_id,
        user_id=current_user.id,
    )

    async def event_stream() -> AsyncGenerator[str, None]:  # noqa: C901
        request_id = get_correlation_id()
        run_started_at = time.monotonic()
        provider: str | None = None
        model_name: str | None = None
        reasoning_effort: str | None = None
        tool_calls_by_id: dict[str, _ToolCallStart] = {}
        # Counter for tool call ordering (use list for mutability in nested scope)
        tool_call_order: list[int] = [0]
        # Track memory update calls to detect excessive updates
        memory_update_count = 0
        raw_output: object | None = None
        agent_result: object | None = None  # Avoid NameError if stream ends early
        # Track blocks emitted from tool results (e.g., recipe cards)
        tool_emitted_blocks: list[dict[str, Any]] = []
        failed_tool_results = 0
        successful_tool_results = 0
        proposal_rejected = False
        yield ChatSseEvent(
            event="status",
            conversation_id=conversation_id,
            message_id=message_id,
            data={"status": "thinking"},
        ).to_sse()
        try:
            settings = get_settings()
            provider, model_name, reasoning_effort = get_chat_model_details(settings)
            with _tracer.start_as_current_span("assistant_message") as message_span:
                record_product_telemetry_event(
                    message_span,
                    event=ProductTelemetryEventName.ASSISTANT_MESSAGE_STARTED,
                    feature_name="assistant",
                    request_id=request_id,
                    conversation_id=str(conversation_id),
                    provider=provider,
                    model_name=model_name,
                    reasoning_effort=reasoning_effort,
                    streamed=True,
                )
                message_span.set_attribute("message_id", str(message_id))
                agent = get_chat_agent()

                # Extract timezone context from client
                client_ctx = payload.client_context or {}
                user_timezone = client_ctx.get("user_timezone", "UTC")
                client_datetime_str = client_ctx.get("current_datetime")

                # Validate client-provided timestamp with 36-hour max skew tolerance,
                # fall back to server time when invalid or too skewed
                current_dt = _resolve_current_datetime(
                    client_datetime_str, server_now=datetime.now(UTC)
                )

                # Load user preferences for personalization
                user_prefs_crud = UserPreferencesCRUD()
                user_prefs = await user_prefs_crud.get_by_user_id(db, current_user.id)

                # Load memory document content
                memory_service = MemoryUpdateService(db)
                memory_doc = await memory_service.get_memory_document(current_user.id)
                memory_content = memory_doc.content if memory_doc else None

                deps = ChatAgentDeps(
                    db=db,
                    user=current_user,
                    current_datetime=current_dt,
                    user_timezone=user_timezone,
                    user_preferences=user_prefs,
                    memory_content=memory_content,
                    recipe_context=recipe_context,
                )
                async with agent.run_stream_events(
                    payload.content,
                    deps=deps,
                    message_history=message_history,
                    usage_limits=UsageLimits(request_limit=30, tool_calls_limit=60),
                ) as agent_events:
                    async for agent_event in agent_events:
                        (
                            sse_events,
                            result,
                            emitted_blocks,
                        ) = await _handle_agent_stream_event(
                            agent_event,
                            conversation_id=conversation_id,
                            message_id=message_id,
                            user_id=current_user.id,
                            deps=deps,
                            tool_calls_by_id=tool_calls_by_id,
                            tool_call_order=tool_call_order,
                            request_id=request_id,
                        )

                        # Track memory updates and warn if excessive
                        if isinstance(agent_event, FunctionToolCallEvent):
                            tool_name = _extract_tool_name(agent_event.part)
                            if tool_name == "update_user_memory":
                                memory_update_count += 1
                                if memory_update_count > 2:
                                    logger.warning(
                                        f"Excessive memory updates detected "
                                        f"(count={memory_update_count}) in "
                                        f"conversation "
                                        f"{conversation_id} - possible agent loop"
                                    )

                        for sse_line in sse_events:
                            yield sse_line
                        if isinstance(agent_event, FunctionToolResultEvent):
                            if is_failure_result(agent_event.part.content):
                                failed_tool_results += 1
                                if agent_event.part.content["error_code"] in {
                                    "recipe_unavailable",
                                    "invalid_meal_proposal",
                                }:
                                    proposal_rejected = True
                            else:
                                successful_tool_results += 1
                        if emitted_blocks:
                            tool_emitted_blocks.extend(emitted_blocks)
                        if result is not None:
                            agent_result = result

                # Extract output for normalization
                if hasattr(agent_result, "output"):
                    raw_output = agent_result.output
                elif hasattr(agent_result, "data"):
                    raw_output = agent_result.data
                else:
                    raw_output = agent_result

                message = normalize_agent_output(raw_output)
                _discard_unvalidated_recipe_proposals(message, tool_emitted_blocks)
                _add_rejected_proposal_fallback(
                    message, tool_emitted_blocks, proposal_rejected
                )
                if deps.failed_tools and not any(
                    isinstance(block, TextBlock)
                    and block.text.strip()
                    and block.text != "Unable to parse agent response."
                    for block in message.blocks
                ):
                    message.blocks = [
                        TextBlock(
                            type="text",
                            text="Some lookups are unavailable right now. "
                            "Please try again shortly.",
                        )
                    ]
                for block in message.blocks:
                    if isinstance(block, TextBlock):
                        yield ChatSseEvent(
                            event="message.delta",
                            conversation_id=conversation_id,
                            message_id=message_id,
                            data={"delta": block.text},
                        ).to_sse()
                    else:
                        yield ChatSseEvent(
                            event="blocks.append",
                            conversation_id=conversation_id,
                            message_id=message_id,
                            data={"blocks": [block.model_dump()]},
                        ).to_sse()

                # Update assistant message with LLM + tool-emitted blocks.
                db_result = await db.execute(
                    select(ChatMessage).where(ChatMessage.id == message_id)
                )
                assistant_message = db_result.scalar_one()
                all_blocks = [block.model_dump() for block in message.blocks]
                all_blocks.extend(tool_emitted_blocks)
                assistant_message.content_blocks = all_blocks
                assistant_message.message_metadata = {"streaming": False}

                # Update conversation activity timestamp
                await _update_conversation_activity(db, conversation_id=conversation_id)

                # Capture training sample before commit so flush() joins the
                # same transaction — avoids nested-transaction conflicts with
                # asyncpg
                try:
                    # Build tool calls data from completed tool calls
                    tool_calls_data = None
                    if tool_calls_by_id:
                        tool_calls_data = {
                            call_id: {
                                "tool_name": tc.tool_name,
                                "arguments": tc.arguments,
                            }
                            for call_id, tc in tool_calls_by_id.items()
                        }

                    # Build training data using helper functions.
                    # Pass the agent so tool definitions are captured alongside
                    # the conversation — keeps training data in sync with code.
                    history_data = _build_training_prompt_data(
                        agent_result, agent, deps
                    )
                    raw_output_for_training = _serialize_raw_output_for_training(
                        raw_output
                    )

                    prompt_tokens, completion_tokens, total_tokens = (
                        _extract_usage_metrics(agent_result)
                    )
                    training_model_name, model_version = _extract_model_metadata(
                        agent_result
                    )
                    latency_ms = int((time.monotonic() - run_started_at) * 1000)

                    # Add LLM usage metadata to the main assistant span so traces
                    # surface actionable token/model details in App Insights.
                    message_span.set_attribute("gen_ai.request.model", model_name)
                    message_span.set_attribute("gen_ai.request.streaming", True)
                    if model_version is not None:
                        message_span.set_attribute(
                            "gen_ai.response.model_version", model_version
                        )
                    if prompt_tokens is not None:
                        message_span.set_attribute(
                            "gen_ai.usage.input_tokens", prompt_tokens
                        )
                    if completion_tokens is not None:
                        message_span.set_attribute(
                            "gen_ai.usage.output_tokens", completion_tokens
                        )
                    if total_tokens is not None:
                        message_span.set_attribute(
                            "gen_ai.usage.total_tokens", total_tokens
                        )

                    usage_event_attributes: dict[str, str | int] = {
                        "gen_ai.request.model": model_name,
                    }
                    if model_version is not None:
                        usage_event_attributes["gen_ai.response.model_version"] = (
                            model_version
                        )
                    if prompt_tokens is not None:
                        usage_event_attributes["gen_ai.usage.input_tokens"] = (
                            prompt_tokens
                        )
                    if completion_tokens is not None:
                        usage_event_attributes["gen_ai.usage.output_tokens"] = (
                            completion_tokens
                        )
                    if total_tokens is not None:
                        usage_event_attributes["gen_ai.usage.total_tokens"] = (
                            total_tokens
                        )
                    message_span.add_event(
                        "assistant_usage", attributes=usage_event_attributes
                    )

                    await capture_training_sample(
                        db,
                        conversation_id=conversation_id,
                        message_id=message_id,
                        user_id=current_user.id,
                        raw_prompt=json.dumps(history_data),
                        raw_response=raw_output_for_training,
                        tool_calls=tool_calls_data,
                        model_name=training_model_name,
                        model_version=model_version,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        latency_ms=latency_ms,
                        user=current_user,  # Pass user for synthetic detection
                    )
                except Exception as capture_exc:
                    logger.warning("Failed to capture training sample: %s", capture_exc)

                await db.commit()
                latency_ms = int((time.monotonic() - run_started_at) * 1000)
                tool_names = sorted({tc.tool_name for tc in tool_calls_by_id.values()})
                outcome = (
                    "partially_completed"
                    if failed_tool_results and successful_tool_results
                    else "exhausted"
                    if failed_tool_results
                    else "recovered"
                    if deps.recovered_tools
                    else "success"
                )
                message_span.add_event(
                    "assistant_tool_outcome",
                    attributes={
                        "tool.outcome": outcome,
                        "tool.failed_count": failed_tool_results,
                        "tool.success_count": successful_tool_results,
                    },
                )

                message_span.set_attribute(
                    "assistant.output_block_count", len(all_blocks)
                )
                message_span.set_attribute(
                    "assistant.tool_emitted_block_count", len(tool_emitted_blocks)
                )

                record_product_telemetry_event(
                    message_span,
                    event=ProductTelemetryEventName.ASSISTANT_MESSAGE_COMPLETED,
                    feature_name="assistant",
                    request_id=request_id,
                    conversation_id=str(conversation_id),
                    provider=provider,
                    model_name=model_name,
                    reasoning_effort=reasoning_effort,
                    success=True,
                    latency_ms=latency_ms,
                    tool_count=len(tool_calls_by_id),
                    tool_names=tool_names,
                    streamed=True,
                )

                yield ChatSseEvent(
                    event="message.complete",
                    conversation_id=conversation_id,
                    message_id=message_id,
                    data={},
                ).to_sse()
        except Exception as exc:
            try:
                # Ensure the session isn't stuck in a failed transaction before
                # attempting cleanup writes/reads.
                await db.rollback()
            except Exception:
                logger.exception("Failed to rollback session after streaming error")
            try:
                latency_ms = int((time.monotonic() - run_started_at) * 1000)
                with _tracer.start_as_current_span("assistant_message_error") as span:
                    span.add_event(
                        "assistant_tool_outcome",
                        attributes={"tool.outcome": "terminal"},
                    )
                    record_product_telemetry_event(
                        span,
                        event=ProductTelemetryEventName.ASSISTANT_MESSAGE_FAILED,
                        feature_name="assistant",
                        request_id=request_id,
                        conversation_id=str(conversation_id),
                        provider=provider,
                        model_name=model_name,
                        reasoning_effort=reasoning_effort,
                        success=False,
                        latency_ms=latency_ms,
                        error_type=type(exc).__name__,
                        tool_count=len(tool_calls_by_id),
                        tool_names=sorted(
                            {tc.tool_name for tc in tool_calls_by_id.values()}
                        ),
                        streamed=True,
                    )
                    span.record_exception(exc)
            except Exception:
                logger.exception("Failed to emit assistant telemetry error attributes")
            # Mark orphaned placeholder message as failed to prevent dangling records
            await _mark_message_as_failed(db, message_id)

            # Provide user-friendly error messages for common API issues
            error_message = _get_user_friendly_error_message(exc, provider=provider)
            yield ChatSseEvent(
                event="error",
                conversation_id=conversation_id,
                message_id=message_id,
                data={
                    "error_code": "assistant_error",
                    "detail": error_message,
                    "message": error_message,
                },
            ).to_sse()
        finally:
            yield ChatSseEvent(
                event="done",
                conversation_id=conversation_id,
                message_id=message_id,
                data={},
            ).to_sse()

    return StreamingResponse(event_stream(), media_type="text/event-stream")
