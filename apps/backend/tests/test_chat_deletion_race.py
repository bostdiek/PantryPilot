"""PostgreSQL regression tests for delayed chat creation and deletion."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.v1.chat import (
    _get_or_create_conversation,
    _lock_owned_recipe,
    _persist_contextual_conversation,
    delete_conversation,
)
from models.base import Base
from models.chat_conversations import ChatConversation, DeletedChatConversation
from models.recipes_names import Recipe
from models.users import User


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("PANTRYPILOT_TEST_POSTGRES_URL"),
    reason="PANTRYPILOT_TEST_POSTGRES_URL is required for PostgreSQL race tests",
)
async def test_deletion_serializes_with_creation_and_prevents_recreation() -> None:
    url = os.environ["PANTRYPILOT_TEST_POSTGRES_URL"]
    schema = f"chat_race_{uuid4().hex}"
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
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        user_id = uuid4()
        other_user_id = uuid4()
        async with sessions() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        username="chat-race-user",
                        email="chat-race@example.com",
                        hashed_password="test",
                    ),
                    User(
                        id=other_user_id,
                        username="chat-race-other",
                        email="chat-race-other@example.com",
                        hashed_password="test",
                    ),
                ]
            )
            await session.commit()
        user = cast(User, SimpleNamespace(id=user_id, is_admin=False))
        other_user = cast(User, SimpleNamespace(id=other_user_id, is_admin=False))

        missing_id = uuid4()
        async with sessions() as session:
            with pytest.raises(HTTPException) as missing:
                await delete_conversation(missing_id, user, session)
            assert missing.value.status_code == 404
        async with sessions() as session:
            with pytest.raises(HTTPException) as deleted:
                await _get_or_create_conversation(
                    session, conversation_id=missing_id, current_user=user
                )
            assert deleted.value.status_code == 404
        async with sessions() as session:
            other_conversation = await _get_or_create_conversation(
                session, conversation_id=missing_id, current_user=other_user
            )
            assert other_conversation.user_id == other_user_id

        acquired = asyncio.Event()
        release = asyncio.Event()

        class PausedSession(AsyncSession):
            async def get(self, entity: Any, ident: Any, **kwargs: Any) -> Any:
                if entity is DeletedChatConversation:
                    acquired.set()
                    await release.wait()
                return await super().get(entity, ident, **kwargs)

        paused_sessions = async_sessionmaker(
            engine, class_=PausedSession, expire_on_commit=False
        )
        conversation_id = uuid4()
        async with paused_sessions() as creator, sessions() as deleter:
            creation = asyncio.create_task(
                _get_or_create_conversation(
                    creator, conversation_id=conversation_id, current_user=user
                )
            )
            await asyncio.wait_for(acquired.wait(), timeout=5)
            deletion = asyncio.create_task(
                delete_conversation(conversation_id, user, deleter)
            )
            await asyncio.sleep(0.1)
            assert not deletion.done()
            release.set()
            await asyncio.wait_for(creation, timeout=5)
            await asyncio.wait_for(deletion, timeout=5)

        async with sessions() as session:
            assert await session.get(ChatConversation, conversation_id) is None
            assert await session.get(
                DeletedChatConversation, (user_id, conversation_id)
            )
            with pytest.raises(HTTPException) as late:
                await _get_or_create_conversation(
                    session, conversation_id=conversation_id, current_user=user
                )
            assert late.value.status_code == 404

        recipe_id = uuid4()
        recipe_conversation_id = uuid4()
        async with sessions() as session:
            session.add(Recipe(id=recipe_id, user_id=user_id, name="Test recipe"))
            await session.flush()
            session.add(
                ChatConversation(
                    id=recipe_conversation_id,
                    user_id=user_id,
                    recipe_id=recipe_id,
                    is_current_for_recipe=False,
                )
            )
            await session.commit()

        async with sessions() as creator, sessions() as deleter:
            recipe = await _lock_owned_recipe(
                creator, recipe_id=recipe_id, user_id=user_id
            )
            assert recipe is not None
            deletion = asyncio.create_task(
                delete_conversation(recipe_conversation_id, user, deleter)
            )
            await asyncio.sleep(0.1)
            assert not deletion.done()
            await asyncio.wait_for(
                _persist_contextual_conversation(
                    creator, recipe=recipe, user_id=user_id
                ),
                timeout=5,
            )
            await asyncio.wait_for(deletion, timeout=5)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()
