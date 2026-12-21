from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


if TYPE_CHECKING:  # pragma: no cover
    from .ai_training_samples import AITrainingSample
    from .chat_messages import ChatMessage
    from .chat_pending_actions import ChatPendingAction
    from .chat_tool_calls import ChatToolCall
    from .recipes_names import Recipe
    from .users import User


class ChatConversation(Base):
    __tablename__ = "chat_conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    recipe_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("recipe_names.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    is_current_for_recipe: Mapped[bool] = mapped_column(
        sa.Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )

    title: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Optional user-visible conversation title",
    )
    title_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the title was last AI-generated (NULL = needs title)",
    )

    summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Durable summary of the conversation (can be refreshed over time)",
    )
    summary_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the summary was last updated",
    )
    summary_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=True,
        comment="Message id the summary was derived from (best-effort)",
    )

    # Intentionally not declared as an ORM-level ForeignKey() to `chat_messages.id`.
    # The DB constraint is added in the Alembic migration after both tables exist
    # to avoid circular DDL dependencies.
    summary_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=sa.text("'{}'::jsonb"),
        comment="Summary provenance/strategy metadata",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
        comment="Last time a message/tool event occurred in the conversation",
    )

    user: Mapped[User] = relationship("User", back_populates="chat_conversations")
    recipe: Mapped[Recipe | None] = relationship(
        "Recipe",
        back_populates="chat_conversations",
    )
    messages: Mapped[list[ChatMessage]] = relationship(
        "ChatMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )

    pending_actions: Mapped[list[ChatPendingAction]] = relationship(
        "ChatPendingAction",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    tool_calls: Mapped[list[ChatToolCall]] = relationship(
        "ChatToolCall",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )
    training_samples: Mapped[list[AITrainingSample]] = relationship(
        "AITrainingSample",
        back_populates="conversation",
        cascade="all, delete-orphan",
    )


class DeletedChatConversation(Base):
    """Block delayed recreations until issued creation authorizations expire."""

    __tablename__ = "deleted_chat_conversations"

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True
    )
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


sa.Index(
    "ix_chat_conversations_user_recipe",
    ChatConversation.user_id,
    ChatConversation.recipe_id,
)
sa.Index(
    "uq_chat_conversations_current_recipe",
    ChatConversation.user_id,
    ChatConversation.recipe_id,
    unique=True,
    postgresql_where=sa.and_(
        ChatConversation.recipe_id.is_not(None),
        ChatConversation.is_current_for_recipe,
    ),
    sqlite_where=sa.and_(
        ChatConversation.recipe_id.is_not(None),
        ChatConversation.is_current_for_recipe,
    ),
)
