"""Tests for the centralized AI model factory."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import httpx2
import pytest
from pydantic import ValidationError
from pydantic_ai import Agent, AgentRunResultEvent, models
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.models.wrapper import WrapperModel

from core.config import Settings
from schemas.chat_content import (
    AssistantMessage,
    MealProposalBlock,
    RecipeCardBlock,
    TextBlock,
)


# Block any real model requests in tests
models.ALLOW_MODEL_REQUESTS = False


class TestIsAzureProvider:
    """Tests for _is_azure_provider function."""

    @patch("services.ai.model_factory.get_settings")
    def test_returns_true_when_azure_openai(self, mock_settings: MagicMock) -> None:
        """Test returns True when LLM_PROVIDER is azure_openai."""
        mock_settings.return_value.LLM_PROVIDER = "azure_openai"

        from services.ai.model_factory import _is_azure_provider

        assert _is_azure_provider() is True

    @patch("services.ai.model_factory.get_settings")
    def test_returns_false_when_gemini(self, mock_settings: MagicMock) -> None:
        """Test returns False when LLM_PROVIDER is not azure_openai."""
        mock_settings.return_value.LLM_PROVIDER = "gemini"

        from services.ai.model_factory import _is_azure_provider

        assert _is_azure_provider() is False


class TestValidateAzureCredentials:
    """Tests for _validate_azure_credentials function."""

    @patch("services.ai.model_factory.get_settings")
    def test_returns_true_with_valid_credentials(
        self, mock_settings: MagicMock
    ) -> None:
        """Test returns True when Azure credentials are configured."""
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"

        from services.ai.model_factory import _validate_azure_credentials

        assert _validate_azure_credentials() is True

    @patch("services.ai.model_factory.get_settings")
    def test_returns_false_with_missing_endpoint(
        self, mock_settings: MagicMock
    ) -> None:
        """Test returns False when endpoint is missing."""
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = None
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"

        from services.ai.model_factory import _validate_azure_credentials

        assert _validate_azure_credentials() is False

    @patch("services.ai.model_factory.get_settings")
    def test_returns_false_with_missing_api_key(self, mock_settings: MagicMock) -> None:
        """Test returns False when API key is missing."""
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = None

        from services.ai.model_factory import _validate_azure_credentials

        assert _validate_azure_credentials() is False

    @patch("services.ai.model_factory.get_settings")
    def test_logs_warning_on_missing_credentials(
        self, mock_settings: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test logs warning when credentials are missing."""
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = None
        mock_settings.return_value.AZURE_OPENAI_API_KEY = None

        from services.ai.model_factory import _validate_azure_credentials

        _validate_azure_credentials()
        assert "credentials missing" in caplog.text.lower()


class TestValidateGeminiCredentials:
    """Tests for _validate_gemini_credentials function."""

    @patch("services.ai.model_factory.get_settings")
    def test_returns_true_with_api_key(self, mock_settings: MagicMock) -> None:
        """Test returns True when Gemini API key is configured."""
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import _validate_gemini_credentials

        assert _validate_gemini_credentials() is True

    @patch("services.ai.model_factory.get_settings")
    def test_returns_false_without_api_key(self, mock_settings: MagicMock) -> None:
        """Test returns False when Gemini API key is missing."""
        mock_settings.return_value.GEMINI_API_KEY = None

        from services.ai.model_factory import _validate_gemini_credentials

        assert _validate_gemini_credentials() is False

    @patch("services.ai.model_factory.get_settings")
    def test_logs_warning_on_missing_key(
        self, mock_settings: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test logs warning when API key is missing."""
        mock_settings.return_value.GEMINI_API_KEY = None

        from services.ai.model_factory import _validate_gemini_credentials

        _validate_gemini_credentials()
        assert "not configured" in caplog.text.lower()


class TestGetChatModel:
    """Tests for get_chat_model function."""

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_azure_model_when_configured(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Azure model when provider is azure_openai."""
        mock_is_azure.return_value = True
        mock_validate.return_value = True
        mock_settings.return_value.LLM_PROVIDER = "azure_openai"
        mock_settings.return_value.CHAT_MODEL = "gpt-4"
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"

        from services.ai.model_factory import get_chat_model

        model = get_chat_model()
        assert model is not None
        # Azure model is OpenAIModel type
        assert "OpenAI" in type(model).__name__

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_reasoning_model_uses_low_reasoning_effort(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test reasoning models use the low-effort cost and latency safeguard."""
        mock_is_azure.return_value = True
        mock_validate.return_value = True
        mock_settings.return_value.LLM_PROVIDER = "azure_openai"
        mock_settings.return_value.CHAT_MODEL = "gpt-5-mini"
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"
        mock_settings.return_value.AZURE_OPENAI_API_VERSION = "2024-01-01"

        from services.ai.model_factory import get_chat_model

        model = get_chat_model()

        assert model.settings == {"openai_reasoning_effort": "low"}

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_gemini_model_when_azure_not_configured(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Gemini model when Azure is not configured."""
        mock_is_azure.return_value = False
        mock_settings.return_value.LLM_PROVIDER = "gemini"
        mock_settings.return_value.CHAT_MODEL = "gemini-2.0-flash-exp"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_chat_model

        model = get_chat_model()
        assert model is not None
        # Gemini model is GoogleModel type
        assert "Google" in type(model).__name__
        assert model.settings is None

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_falls_back_to_gemini_on_invalid_azure_credentials(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test falls back to Gemini when Azure credentials are invalid."""
        mock_is_azure.return_value = True
        mock_validate.return_value = False
        mock_settings.return_value.LLM_PROVIDER = "azure_openai"
        mock_settings.return_value.CHAT_MODEL = "gemini-2.0-flash-exp"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_chat_model

        model = get_chat_model()
        assert model is not None
        # Falls back to Gemini model
        assert "Google" in type(model).__name__


class TestDirectOpenAIChat:
    def test_override_uses_responses_and_independent_effort(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services.ai.model_factory import get_chat_model, get_chat_model_details

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-openai-key",
            OPENAI_CHAT_REASONING_EFFORT="high",
            LLM_PROVIDER="gemini",
            GEMINI_API_KEY="test-gemini-key",
        )
        monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1")
        with patch("services.ai.model_factory.get_settings", return_value=settings):
            model = get_chat_model()

        assert isinstance(model, WrapperModel)
        assert isinstance(model.wrapped, OpenAIResponsesModel)
        assert model.model_name == "gpt-6-luna"
        assert model.system == "openai"
        assert str(model.client.base_url) == "https://api.openai.com/v1/"
        assert model.settings == {"openai_reasoning_effort": "high"}
        assert get_chat_model_details(settings) == ("openai", "gpt-6-luna", "high")

    def test_missing_openai_key_never_falls_back(self) -> None:
        from services.ai.model_factory import ChatConfigurationError, get_chat_model

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY=" ",
            GEMINI_API_KEY="test-gemini-key",
        )
        with (
            patch("services.ai.model_factory.get_settings", return_value=settings),
            patch("services.ai.model_factory._create_gemini_model") as gemini,
            pytest.raises(ChatConfigurationError, match="OPENAI_API_KEY"),
        ):
            get_chat_model()
        gemini.assert_not_called()

    def test_override_does_not_change_other_workloads(self) -> None:
        from services.ai.model_factory import (
            clear_embedding_client_cache,
            get_embedding_client,
            get_multimodal_model,
            get_text_model,
        )

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-openai-key",
            GEMINI_API_KEY="test-gemini-key",
        )
        clear_embedding_client_cache()
        try:
            with patch("services.ai.model_factory.get_settings", return_value=settings):
                assert get_text_model().model_name == settings.TEXT_MODEL
                assert get_multimodal_model().model_name == settings.MULTIMODAL_MODEL
                assert "google" in type(get_embedding_client()).__module__
        finally:
            clear_embedding_client_cache()

    def test_disabling_override_restores_configured_chat(self) -> None:
        from services.ai.model_factory import get_chat_model, get_chat_model_details

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE=None,
            GEMINI_API_KEY="test-gemini-key",
        )
        with patch("services.ai.model_factory.get_settings", return_value=settings):
            model = get_chat_model()
        assert model.model_name == settings.CHAT_MODEL
        assert get_chat_model_details(settings) == ("gemini", settings.CHAT_MODEL, None)

    @pytest.mark.parametrize("value", ["", "  "])
    def test_empty_override_env_disables_override(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("CHAT_PROVIDER_OVERRIDE", value)

        assert Settings(SECRET_KEY="test").CHAT_PROVIDER_OVERRIDE is None

    @pytest.mark.parametrize(
        ("value", "expected"), [("", "low"), ("bogus", "low"), (" HIGH ", "high")]
    )
    def test_reasoning_effort_env_does_not_block_startup_when_disabled(
        self, monkeypatch: pytest.MonkeyPatch, value: str, expected: str
    ) -> None:
        monkeypatch.delenv("CHAT_PROVIDER_OVERRIDE", raising=False)
        monkeypatch.setenv("OPENAI_CHAT_REASONING_EFFORT", value)

        assert Settings(SECRET_KEY="test").OPENAI_CHAT_REASONING_EFFORT == expected

    def test_blank_reasoning_effort_defaults_when_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CHAT_PROVIDER_OVERRIDE", "openai")
        monkeypatch.setenv("OPENAI_CHAT_REASONING_EFFORT", " ")

        assert Settings(SECRET_KEY="test").OPENAI_CHAT_REASONING_EFFORT == "low"

    def test_invalid_reasoning_effort_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="OPENAI_CHAT_REASONING_EFFORT"):
            Settings(
                SECRET_KEY="test",
                CHAT_PROVIDER_OVERRIDE="openai",
                OPENAI_CHAT_REASONING_EFFORT="invalid",  # type: ignore[arg-type]
            )

    @pytest.mark.asyncio
    async def test_responses_stream_tools_and_cross_provider_history(self) -> None:
        from services.ai.model_factory import get_chat_model

        requests: list[dict[str, object]] = []

        def response(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/v1/responses"
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                name, arguments, call_id = (
                    "search_recipes",
                    '{"query":"soup"}',
                    "call_1",
                )
            else:
                name, arguments, call_id = (
                    "final_result",
                    json.dumps(
                        {
                            "blocks": [
                                {"type": "text", "text": "Here is soup."},
                                {"type": "recipe_card", "title": "Soup"},
                                {
                                    "type": "meal_proposal",
                                    "proposal_id": "proposal-1",
                                    "date": "2026-12-19",
                                    "day_label": "Saturday",
                                },
                            ]
                        }
                    ),
                    "call_2",
                )
            item = {
                "id": f"fc_{len(requests)}",
                "type": "function_call",
                "call_id": call_id,
                "name": name,
                "arguments": arguments,
                "status": "completed",
            }
            response_data = {
                "id": f"resp_{len(requests)}",
                "object": "response",
                "created_at": 1730000000,
                "status": "completed",
                "model": "gpt-6-luna",
                "output": [item],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            }
            events = [
                {
                    "type": "response.created",
                    "response": {**response_data, "output": []},
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "arguments": "", "status": "in_progress"},
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 0,
                    "item_id": item["id"],
                    "delta": arguments,
                },
                {
                    "type": "response.function_call_arguments.done",
                    "output_index": 0,
                    "item_id": item["id"],
                    "arguments": arguments,
                },
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": response_data},
            ]
            stream = "".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                for event in events
            )
            return httpx2.Response(
                200, text=stream, headers={"content-type": "text/event-stream"}
            )

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-key",
        )
        history = [
            ModelRequest(parts=[UserPromptPart(content="I like soup")]),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        "search_recipes", {"query": "soup"}, tool_call_id="old-call"
                    )
                ],
                model_name="historical",
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        "search_recipes", {"recipes": ["Soup"]}, tool_call_id="old-call"
                    )
                ]
            ),
            ModelResponse(
                parts=[TextPart(content="Soup is a good choice.")],
                model_name="historical",
            ),
        ]
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(response)
        ) as client:
            with patch("services.ai.model_factory.get_settings", return_value=settings):
                model = get_chat_model(client)
            agent = Agent(model, output_type=AssistantMessage)

            @agent.tool_plain
            def search_recipes(query: str) -> dict[str, list[str]]:
                return {"recipes": [query]}

            events_seen: list[object] = []
            with patch.object(models, "ALLOW_MODEL_REQUESTS", True):
                async with agent.run_stream_events(
                    "Find another", message_history=history
                ) as stream:
                    async for event in stream:
                        events_seen.append(event)

        assert len(requests) == 2
        assert requests[0]["model"] == "gpt-6-luna"
        assert isinstance(requests[0]["reasoning"], dict)
        assert requests[0]["reasoning"]["effort"] == "low"
        assert requests[0]["stream"] is True
        assert "I like soup" in json.dumps(requests[0]["input"])
        assert "old-call" in json.dumps(requests[0]["input"])
        assert "call_1" in json.dumps(requests[1]["input"])
        assert any(isinstance(event, FunctionToolCallEvent) for event in events_seen)
        assert any(isinstance(event, FunctionToolResultEvent) for event in events_seen)
        final = next(
            event for event in events_seen if isinstance(event, AgentRunResultEvent)
        )
        block = final.result.output.blocks[0]
        assert isinstance(block, TextBlock)
        assert block.text == "Here is soup."
        assert isinstance(final.result.output.blocks[1], RecipeCardBlock)
        assert isinstance(final.result.output.blocks[2], MealProposalBlock)

    @pytest.mark.asyncio
    async def test_openai_request_failure_does_not_fall_back(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from api.v1.chat import _get_user_friendly_error_message
        from services.ai.model_factory import get_chat_model

        def reject(_request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(401, json={"error": {"message": "invalid key"}})

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-key",
            GEMINI_API_KEY="test-gemini-key",
        )
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(reject)) as client:
            with (
                patch("services.ai.model_factory.get_settings", return_value=settings),
                patch("services.ai.model_factory._create_gemini_model") as gemini,
                patch.object(models, "ALLOW_MODEL_REQUESTS", True),
            ):
                agent = Agent(get_chat_model(client))
                with pytest.raises(ModelHTTPError) as error:
                    await agent.run("Hello")
                gemini.assert_not_called()
        with caplog.at_level(logging.ERROR, logger="api.v1.chat"):
            message = _get_user_friendly_error_message(error.value, provider="openai")
        assert "API key" in message
        assert "invalid key" not in message
        assert "status=401" in caplog.text
        assert "invalid key" not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streamed", [False, True])
    @pytest.mark.parametrize("status", [401, 403])
    async def test_openai_auth_errors_are_redacted_from_exported_spans(
        self, status: int, streamed: bool
    ) -> None:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )
        from pydantic_ai.models.instrumented import InstrumentationSettings

        from services.ai.model_factory import get_chat_model

        fragment = "sk-proj-****wxyz"

        def reject(_request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                status,
                json={
                    "error": {
                        "message": f"Incorrect API key provided: {fragment}.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                },
            )

        exporter = InMemorySpanExporter()
        tracer_provider = TracerProvider()
        tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-key",
        )
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(reject)) as client:
            with (
                patch("services.ai.model_factory.get_settings", return_value=settings),
                patch.object(models, "ALLOW_MODEL_REQUESTS", True),
                patch.object(
                    Agent,
                    "_instrument_default",
                    InstrumentationSettings(tracer_provider=tracer_provider),
                ),
            ):
                agent = Agent(get_chat_model(client))
                with pytest.raises(ModelHTTPError) as error:
                    if streamed:
                        async with agent.run_stream("Hello") as result:
                            await result.get_output()
                    else:
                        await agent.run("Hello")

        assert error.value.status_code == status
        assert error.value.provider_error_code == "invalid_api_key"
        assert fragment not in str(error.value)
        spans = exporter.get_finished_spans()
        assert spans
        exported = "".join(span.to_json() for span in spans)
        assert "invalid_api_key" in exported or str(status) in exported
        assert fragment not in exported

    @pytest.mark.asyncio
    async def test_openai_context_limit_error_suggests_new_conversation(
        self,
    ) -> None:
        from api.v1.chat import _get_user_friendly_error_message
        from services.ai.model_factory import get_chat_model

        def too_long(_request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                400,
                json={
                    "error": {
                        "message": "Your input exceeds the context window.",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-key",
        )
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(too_long)
        ) as client:
            with (
                patch("services.ai.model_factory.get_settings", return_value=settings),
                patch.object(models, "ALLOW_MODEL_REQUESTS", True),
            ):
                with pytest.raises(ModelHTTPError) as error:
                    await Agent(get_chat_model(client)).run("Hello")

        message = _get_user_friendly_error_message(error.value, provider="openai")
        assert "start a new conversation" in message

    @pytest.mark.asyncio
    async def test_openai_non_auth_errors_keep_provider_message(self) -> None:
        from services.ai.model_factory import get_chat_model

        def fail(_request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                400, json={"error": {"message": "Unsupported reasoning effort."}}
            )

        settings = Settings(
            SECRET_KEY="test",
            CHAT_PROVIDER_OVERRIDE="openai",
            OPENAI_API_KEY="test-key",
        )
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(fail)) as client:
            with (
                patch("services.ai.model_factory.get_settings", return_value=settings),
                patch.object(models, "ALLOW_MODEL_REQUESTS", True),
            ):
                with pytest.raises(ModelHTTPError) as error:
                    await Agent(get_chat_model(client)).run("Hello")

        assert "Unsupported reasoning effort." in str(error.value)

    def test_openai_server_error_is_logged_with_provider_message(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from api.v1.chat import _get_user_friendly_error_message

        exc = ModelHTTPError(
            500, "gpt-6-luna", {"message": "upstream failure", "type": "server_error"}
        )
        with caplog.at_level(logging.ERROR, logger="api.v1.chat"):
            _get_user_friendly_error_message(exc, provider="openai")

        assert "status=500" in caplog.text
        assert "message=upstream failure" in caplog.text

    def test_default_provider_keeps_existing_rate_limit_message(self) -> None:
        from api.v1.chat import _get_user_friendly_error_message

        message = _get_user_friendly_error_message(
            ModelHTTPError(429, "gemini-3-flash-preview", "rate limit exceeded"),
            provider="gemini",
        )

        assert message == (
            "You've sent too many requests. Please wait a minute before trying again."
        )


class TestGetMultimodalModel:
    """Tests for get_multimodal_model function."""

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_azure_model_when_configured(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Azure model for multimodal tasks."""
        mock_is_azure.return_value = True
        mock_validate.return_value = True
        mock_settings.return_value.MULTIMODAL_MODEL = "gpt-4-vision"
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"

        from services.ai.model_factory import get_multimodal_model

        model = get_multimodal_model()
        assert model is not None

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_gemini_model_when_not_azure(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Gemini model for multimodal tasks."""
        mock_is_azure.return_value = False
        mock_settings.return_value.MULTIMODAL_MODEL = "gemini-2.0-flash-exp"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_multimodal_model

        model = get_multimodal_model()
        assert model is not None


class TestGetTextModel:
    """Tests for get_text_model function."""

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_azure_model_when_configured(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Azure model for text tasks."""
        mock_is_azure.return_value = True
        mock_validate.return_value = True
        mock_settings.return_value.TEXT_MODEL = "gpt-35-turbo"
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"

        from services.ai.model_factory import get_text_model

        model = get_text_model()
        assert model is not None

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_gemini_model_when_not_azure(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Gemini model for text tasks."""
        mock_is_azure.return_value = False
        mock_settings.return_value.TEXT_MODEL = "gemini-1.5-flash-8b"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_text_model

        model = get_text_model()
        assert model is not None


class TestGetEmbeddingClient:
    """Tests for get_embedding_client function."""

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_azure_client_when_configured(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Azure OpenAI client for embeddings."""
        from services.ai.model_factory import clear_embedding_client_cache

        clear_embedding_client_cache()  # Clear cache before test

        mock_is_azure.return_value = True
        mock_validate.return_value = True
        mock_settings.return_value.EMBEDDING_MODEL = "text-embedding-3-small"
        mock_settings.return_value.AZURE_OPENAI_ENDPOINT = (
            "https://test.openai.azure.com"
        )
        mock_settings.return_value.AZURE_OPENAI_API_KEY = "test-key"
        mock_settings.return_value.AZURE_OPENAI_API_VERSION = "2024-02-15-preview"

        from services.ai.model_factory import get_embedding_client

        client = get_embedding_client()
        assert client is not None
        assert "AsyncAzureOpenAI" in str(type(client))

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_returns_gemini_client_when_not_azure(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test returns Gemini client for embeddings."""
        from services.ai.model_factory import clear_embedding_client_cache

        clear_embedding_client_cache()  # Clear cache before test

        mock_is_azure.return_value = False
        mock_settings.return_value.EMBEDDING_MODEL = "text-embedding-004"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_embedding_client

        client = get_embedding_client()
        assert client is not None
        assert "Client" in str(type(client))

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_caches_client_on_multiple_calls(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test client is cached and reused."""
        from services.ai.model_factory import clear_embedding_client_cache

        clear_embedding_client_cache()  # Clear cache before test

        mock_is_azure.return_value = False
        mock_settings.return_value.EMBEDDING_MODEL = "text-embedding-004"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_embedding_client

        client1 = get_embedding_client()
        client2 = get_embedding_client()
        assert client1 is client2  # Same instance due to caching


class TestGetCurrentEmbeddingModelName:
    """Tests for get_current_embedding_model_name function."""

    @patch("services.ai.model_factory.get_settings")
    def test_returns_embedding_model_name(self, mock_settings: MagicMock) -> None:
        """Test returns configured embedding model name."""
        mock_settings.return_value.EMBEDDING_MODEL = "text-embedding-004"

        from services.ai.model_factory import get_current_embedding_model_name

        assert get_current_embedding_model_name() == "text-embedding-004"


class TestClearEmbeddingClientCache:
    """Tests for clear_embedding_client_cache function."""

    @patch("services.ai.model_factory._validate_azure_credentials")
    @patch("services.ai.model_factory._is_azure_provider")
    @patch("services.ai.model_factory.get_settings")
    def test_clears_cached_client(
        self,
        mock_settings: MagicMock,
        mock_is_azure: MagicMock,
        mock_validate: MagicMock,
    ) -> None:
        """Test cache is cleared and new client is created."""
        from services.ai.model_factory import clear_embedding_client_cache

        clear_embedding_client_cache()

        mock_is_azure.return_value = False
        mock_settings.return_value.EMBEDDING_MODEL = "text-embedding-004"
        mock_settings.return_value.GEMINI_API_KEY = "test-gemini-key"

        from services.ai.model_factory import get_embedding_client

        client1 = get_embedding_client()
        clear_embedding_client_cache()
        client2 = get_embedding_client()

        # Different instances after cache clear
        assert client1 is not client2
