"""Tests for isolated per-target-step annotation generation."""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest
from google import genai
from google.genai import errors as genai_errors, types
from openai import AsyncOpenAI
from openai.types.responses import Response, ResponseOutputMessage
from pydantic import ValidationError

from core.config import Settings
from services.step_annotations import RejectedOutput, StepState, ValidatedAnnotations
from services.step_annotations.generation import (
    STEP_ANNOTATION_MODEL_CONFIG_VERSION,
    STEP_ANNOTATION_PROMPT_VERSION,
    STEP_ANNOTATION_RESOLVER_VERSION,
    STEP_ANNOTATION_SCHEMA_PROJECTION_VERSION,
    STEP_ANNOTATION_SCHEMA_VERSION,
    BatchGenerationStatus,
    GenerationStatus,
    StepAnnotationConfigurationError,
    StepAnnotationGenerationCancelled,
    StepAnnotationGenerator,
    create_step_annotation_client,
    project_output_schema_for_provider,
)
from services.step_annotations.models import (
    CONTRACT_VERSION,
    VALIDATOR_VERSION,
    RejectionCode,
)


SNAPSHOT: dict[str, Any] = {
    "servings": None,
    "ingredients": [
        {
            "ref": "i1",
            "name": "sugar",
            "quantity": "1.00",
            "unit": "cup",
            "prep": None,
            "optional": False,
            "note": None,
        }
    ],
    "steps": [{"ref": "s1", "text": "Stir in the sugar."}],
}
VALID_OUTPUT: dict[str, Any] = {
    "step_ref": "s1",
    "items": [
        {
            "ingredient_ref": "i1",
            "quantity": "1",
            "unit": "cup",
            "reference_type": "recipe_total_reference",
            "role": "use",
            "provenance": {
                "basis": "total",
                "fraction": None,
                "basis_evidence": [],
                "source_amounts": [],
            },
            "evidence": [{"quote": "sugar"}],
        }
    ],
    "warnings": [],
}
FINGERPRINT = "source-fingerprint"


def _snapshot(*texts: str) -> dict[str, Any]:
    return {
        **SNAPSHOT,
        "steps": [
            {"ref": f"s{index}", "text": text} for index, text in enumerate(texts, 1)
        ],
    }


def _output(step_ref: str, quote: str | None = None) -> dict[str, Any]:
    if quote is None:
        return {"step_ref": step_ref, "items": [], "warnings": []}
    item = {
        "ingredient_ref": "i1",
        "quantity": "1",
        "unit": "cup",
        "reference_type": "recipe_total_reference",
        "role": "use",
        "provenance": {
            "basis": "total",
            "fraction": None,
            "basis_evidence": [],
            "source_amounts": [],
        },
        "evidence": [{"quote": quote}],
    }
    return {"step_ref": step_ref, "items": [item], "warnings": []}


def _settings(provider: Literal["openai", "gemini"] = "openai") -> Settings:
    return Settings(
        SECRET_KEY="test",
        STEP_ANNOTATION_PROVIDER=provider,
        OPENAI_API_KEY="test-key" if provider == "openai" else None,
        GEMINI_API_KEY="test-key" if provider == "gemini" else None,
    )


def _openai_client(*responses: MagicMock) -> MagicMock:
    client = MagicMock(spec=AsyncOpenAI)
    client.responses.create = AsyncMock(side_effect=list(responses))
    return client


def _openai_response(
    output: object,
    *,
    status: str = "completed",
    usage: object | None = None,
    model: str = "gpt-6-luna-2026-12-01",
) -> MagicMock:
    response = MagicMock(spec=Response)
    response.status = status
    response.model = model
    response.usage = (
        SimpleNamespace(input_tokens=42, output_tokens=18) if usage is None else usage
    )
    response.output = []
    response.output_text = output if isinstance(output, str) else json.dumps(output)
    return response


def _gemini_client(response: SimpleNamespace) -> MagicMock:
    client = MagicMock(spec=genai.Client)
    client.aio.models.generate_content = AsyncMock(return_value=response)
    return client


def _gemini_response(
    text: str | None,
    *,
    finish_reason: types.FinishReason = types.FinishReason.STOP,
    block_reason: object | None = None,
    thoughts_token_count: int | None = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        model_version="gemini-4-neon-2026-12",
        usage_metadata=SimpleNamespace(
            prompt_token_count=37,
            candidates_token_count=21,
            thoughts_token_count=thoughts_token_count,
        ),
        prompt_feedback=SimpleNamespace(block_reason=block_reason),
        candidates=[SimpleNamespace(finish_reason=finish_reason)],
    )


def _refusal_response() -> MagicMock:
    refusal = MagicMock(spec=ResponseOutputMessage)
    refusal.type = "message"
    refusal.content = [SimpleNamespace(type="refusal", refusal="private provider text")]
    response = _openai_response("")
    response.output = [refusal]
    return response


def test_annotation_provider_defaults_are_separate_from_chat_settings() -> None:
    settings = Settings(
        SECRET_KEY="test",
        CHAT_MODEL="unrelated-chat-model",
        OPENAI_CHAT_MODEL="unrelated-chat-override",
    )

    assert settings.STEP_ANNOTATION_PROVIDER == "openai"
    assert settings.STEP_ANNOTATION_OPENAI_MODEL == "gpt-6-luna"
    assert settings.STEP_ANNOTATION_OPENAI_REASONING_EFFORT == "medium"
    assert settings.STEP_ANNOTATION_GEMINI_MODEL == "gemini-4-neon"
    assert settings.STEP_ANNOTATION_GEMINI_THINKING_LEVEL == "medium"
    assert settings.STEP_ANNOTATION_TIMEOUT_SECONDS == 30
    assert settings.STEP_ANNOTATION_MAX_OUTPUT_TOKENS == 4096


@pytest.mark.parametrize(
    "values",
    [
        {"STEP_ANNOTATION_PROVIDER": "azure_openai"},
        {"STEP_ANNOTATION_OPENAI_REASONING_EFFORT": "bogus"},
        {"STEP_ANNOTATION_GEMINI_THINKING_LEVEL": "bogus"},
        {"STEP_ANNOTATION_TIMEOUT_SECONDS": 0},
        {"STEP_ANNOTATION_MAX_OUTPUT_TOKENS": 0},
    ],
)
def test_invalid_annotation_configuration_is_rejected(
    values: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        Settings(SECRET_KEY="test", **values)  # type: ignore[arg-type]


def test_missing_openai_credentials_do_not_fall_back_to_gemini() -> None:
    settings = Settings(
        SECRET_KEY="test",
        STEP_ANNOTATION_PROVIDER="openai",
        OPENAI_API_KEY=" ",
        GEMINI_API_KEY="configured-but-not-selected",
    )

    with (
        patch("services.step_annotations.generation.genai.Client") as gemini_client,
        pytest.raises(StepAnnotationConfigurationError, match="OPENAI_API_KEY"),
    ):
        create_step_annotation_client(settings)

    gemini_client.assert_not_called()


def test_openai_client_uses_annotation_timeout_and_shared_secret() -> None:
    settings = Settings(
        SECRET_KEY="test",
        STEP_ANNOTATION_PROVIDER="openai",
        OPENAI_API_KEY="openai-test-key",
        STEP_ANNOTATION_TIMEOUT_SECONDS=45,
    )

    with patch("services.step_annotations.generation.AsyncOpenAI") as openai_client:
        create_step_annotation_client(settings)

    openai_client.assert_called_once_with(
        api_key="openai-test-key", timeout=45, max_retries=0
    )


def test_gemini_client_uses_annotation_timeout_without_fallback() -> None:
    settings = Settings(
        SECRET_KEY="test",
        STEP_ANNOTATION_PROVIDER="gemini",
        GEMINI_API_KEY="gemini-test-key",
        OPENAI_API_KEY="configured-but-not-selected",
        STEP_ANNOTATION_TIMEOUT_SECONDS=45,
    )

    with patch("services.step_annotations.generation.genai.Client") as gemini_client:
        create_step_annotation_client(settings)

    options = gemini_client.call_args.kwargs["http_options"]
    assert options.timeout == 45_000
    assert gemini_client.call_args.kwargs["api_key"] == "gemini-test-key"


@pytest.mark.asyncio
async def test_openai_uses_full_snapshot_stable_prefix_and_target_only_output() -> None:
    snapshot = _snapshot("Stir in the sugar.", "Fold in the sugar.")
    client = _openai_client(
        _openai_response(_output("s1", "sugar")),
        _openai_response(_output("s2", "sugar")),
    )
    generator = StepAnnotationGenerator(_settings(), client)

    result = await generator.generate(snapshot, source_fingerprint=FINGERPRINT)

    assert result.status is BatchGenerationStatus.COMPLETE
    assert [step.target_step_ref for step in result.steps] == ["s1", "s2"]
    assert [row.step_ref for row in result.visible_rows] == ["s1", "s2"]
    assert all(
        step.metadata is not None
        and step.metadata.target_step_ref == step.target_step_ref
        for step in result.steps
    )
    requests = [call.kwargs for call in client.responses.create.call_args_list]
    expected_snapshot = json.dumps(
        snapshot, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    user_inputs = [request["input"][1]["content"] for request in requests]
    assert user_inputs == [
        f"{expected_snapshot}\nTarget step ref: s1",
        f"{expected_snapshot}\nTarget step ref: s2",
    ]
    assert all(
        request["input"][0]["content"] == requests[0]["input"][0]["content"]
        for request in requests
    )
    assert all(
        request["text"]["format"]["schema"] == requests[0]["text"]["format"]["schema"]
        for request in requests
    )
    schema = requests[0]["text"]["format"]["schema"]
    assert schema["required"] == ["step_ref", "items", "warnings"]
    assert schema["additionalProperties"] is False
    assert all(request["store"] is False for request in requests)
    assert all(request["text"]["format"]["strict"] is True for request in requests)
    assert all("tools" not in request for request in requests)


@pytest.mark.asyncio
async def test_per_step_attempt_metadata_matches_worker_mapping_fixture() -> None:
    client = _openai_client(_openai_response(VALID_OUTPUT))
    result = await StepAnnotationGenerator(_settings(), client).generate(
        SNAPSHOT, source_fingerprint=FINGERPRINT
    )
    step_result = result.steps[0]
    assert step_result.status is GenerationStatus.VALIDATED
    assert isinstance(step_result.annotations, ValidatedAnnotations)
    assert len(step_result.annotations.visible_rows) == 1
    metadata = step_result.metadata
    assert metadata is not None
    assert metadata.provider == "openai"
    assert metadata.requested_model == "gpt-6-luna"
    assert metadata.provider_model == "gpt-6-luna-2026-12-01"
    assert metadata.reasoning_setting == "reasoning.effort=medium"
    assert metadata.contract_version == CONTRACT_VERSION
    assert metadata.validator_version == VALIDATOR_VERSION
    assert metadata.prompt_version == STEP_ANNOTATION_PROMPT_VERSION
    assert metadata.schema_version == STEP_ANNOTATION_SCHEMA_VERSION
    assert (
        metadata.schema_projection_version == STEP_ANNOTATION_SCHEMA_PROJECTION_VERSION
    )
    assert metadata.resolver_version == STEP_ANNOTATION_RESOLVER_VERSION
    assert metadata.model_config_version == STEP_ANNOTATION_MODEL_CONFIG_VERSION
    assert metadata.target_step_ref == "s1"
    assert metadata.input_tokens == 42
    assert metadata.output_tokens == 18
    assert metadata.source_fingerprint == FINGERPRINT
    assert isinstance(metadata.latency_ms, int)
    assert metadata.latency_ms >= 0
    assert metadata.error_classification is None

    attempt_metadata = asdict(metadata)
    attempt_metadata["outcome"] = step_result.status.value
    contract_fixture = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "step_annotation_attempt_metadata.v1.json"
        ).read_text()
    )
    assert set(attempt_metadata) == set(contract_fixture["generation_fields"])


@pytest.mark.asyncio
async def test_missing_openai_usage_remains_null_per_dispatch() -> None:
    response = _openai_response(VALID_OUTPUT)
    response.usage = None
    result = await StepAnnotationGenerator(
        _settings(), _openai_client(response)
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)
    metadata = result.steps[0].metadata
    assert metadata is not None
    assert metadata.input_tokens is None
    assert metadata.output_tokens is None


@pytest.mark.asyncio
async def test_gemini_request_uses_same_target_contract_and_medium_thinking() -> None:
    client = _gemini_client(_gemini_response(json.dumps(VALID_OUTPUT)))
    result = await StepAnnotationGenerator(_settings("gemini"), client).generate(
        SNAPSHOT, source_fingerprint=FINGERPRINT
    )

    assert result.status is BatchGenerationStatus.COMPLETE
    step_result = result.steps[0]
    assert step_result.status is GenerationStatus.VALIDATED
    metadata = step_result.metadata
    assert metadata is not None
    assert metadata.provider == "gemini"
    assert metadata.provider_model == "gemini-4-neon-2026-12"
    assert metadata.target_step_ref == "s1"
    assert metadata.input_tokens == 37
    assert metadata.output_tokens == 21

    request = client.aio.models.generate_content.call_args.kwargs
    assert request["model"] == "gemini-4-neon"
    assert request["contents"].endswith("\nTarget step ref: s1")
    assert request["contents"].startswith('{"ingredients":')
    config = request["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema["required"] == ["step_ref", "items", "warnings"]
    assert config.thinking_config.thinking_level is types.ThinkingLevel.MEDIUM
    assert config.max_output_tokens == 4096
    assert config.tools is None


@pytest.mark.asyncio
async def test_gemini_output_usage_includes_reported_thinking_tokens() -> None:
    response = _gemini_response(json.dumps(VALID_OUTPUT), thoughts_token_count=13)
    result = await StepAnnotationGenerator(
        _settings("gemini"), _gemini_client(response)
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)

    metadata = result.steps[0].metadata
    assert metadata is not None
    assert metadata.input_tokens == 37
    assert metadata.output_tokens == 34


@pytest.mark.asyncio
async def test_gemini_output_usage_is_unknown_when_thinking_count_is_missing() -> None:
    result = await StepAnnotationGenerator(
        _settings("gemini"),
        _gemini_client(
            _gemini_response(json.dumps(VALID_OUTPUT), thoughts_token_count=None)
        ),
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)

    metadata = result.steps[0].metadata
    assert metadata is not None
    assert metadata.input_tokens == 37
    assert metadata.output_tokens is None


@pytest.mark.asyncio
async def test_gemini_missing_usage_remains_unknown() -> None:
    response = _gemini_response(json.dumps(VALID_OUTPUT))
    response.usage_metadata = None
    result = await StepAnnotationGenerator(
        _settings("gemini"), _gemini_client(response)
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)

    metadata = result.steps[0].metadata
    assert metadata is not None
    assert metadata.input_tokens is None
    assert metadata.output_tokens is None


@pytest.mark.asyncio
async def test_results_keep_source_order_and_sort_rows_by_ingredient_order() -> None:
    snapshot: dict[str, Any] = {
        "servings": None,
        "ingredients": [
            {**SNAPSHOT["ingredients"][0], "ref": "i1", "name": "sugar"},
            {
                **SNAPSHOT["ingredients"][0],
                "ref": "i2",
                "name": "salt",
                "quantity": "2",
                "unit": "tsp",
            },
        ],
        "steps": [{"ref": "s1", "text": "Add sugar and salt."}],
    }
    salt = {
        "ingredient_ref": "i2",
        "quantity": "2",
        "unit": "tsp",
        "reference_type": "recipe_total_reference",
        "role": "use",
        "provenance": {
            "basis": "total",
            "fraction": None,
            "basis_evidence": [],
            "source_amounts": [],
        },
        "evidence": [{"quote": "salt"}],
    }
    sugar: dict[str, Any] = {
        "ingredient_ref": "i1",
        "quantity": "1",
        "unit": "cup",
        "reference_type": "recipe_total_reference",
        "role": "use",
        "provenance": {
            "basis": "total",
            "fraction": None,
            "basis_evidence": [],
            "source_amounts": [],
        },
        "evidence": [{"quote": "sugar"}],
    }
    output = {"step_ref": "s1", "items": [salt, sugar], "warnings": []}
    result = await StepAnnotationGenerator(
        _settings(), _openai_client(_openai_response(output))
    ).generate(snapshot, source_fingerprint=FINGERPRINT)
    assert [row.ingredient_ref for row in result.visible_rows] == ["i1", "i2"]


@pytest.mark.asyncio
async def test_failed_step_does_not_erase_valid_sibling_results() -> None:
    snapshot = _snapshot(
        "Stir in the sugar.",
        "Private recipe step.",
        "Fold in the sugar.",
    )
    result = await StepAnnotationGenerator(
        _settings(),
        _openai_client(
            _openai_response(_output("s1", "sugar")),
            _refusal_response(),
            _openai_response(_output("s3", "sugar")),
        ),
    ).generate(snapshot, source_fingerprint=FINGERPRINT)

    assert result.status is BatchGenerationStatus.PARTIAL
    assert [step.status for step in result.steps] == [
        GenerationStatus.VALIDATED,
        GenerationStatus.REFUSED,
        GenerationStatus.VALIDATED,
    ]
    assert [row.step_ref for row in result.visible_rows] == ["s1", "s3"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "classification"),
    [
        (httpx.ConnectError, "transient_network_error"),
        (httpx.UnsupportedProtocol, "provider_api_error"),
    ],
)
async def test_gemini_transport_error_preserves_successful_siblings(
    error_type: type[httpx.TransportError], classification: str
) -> None:
    snapshot = _snapshot(
        "Stir in the sugar.",
        "Private recipe step.",
        "Fold in the sugar.",
    )
    client = _gemini_client(_gemini_response(json.dumps(_output("s1", "sugar"))))
    client.aio.models.generate_content.side_effect = [
        _gemini_response(json.dumps(_output("s1", "sugar"))),
        error_type(
            "private transport details",
            request=httpx.Request("POST", "https://generativelanguage.googleapis.com"),
        ),
        _gemini_response(json.dumps(_output("s3", "sugar"))),
    ]

    result = await StepAnnotationGenerator(_settings("gemini"), client).generate(
        snapshot, source_fingerprint=FINGERPRINT
    )

    assert result.status is BatchGenerationStatus.PARTIAL
    assert [step.status for step in result.steps] == [
        GenerationStatus.VALIDATED,
        GenerationStatus.PROVIDER_ERROR,
        GenerationStatus.VALIDATED,
    ]
    assert [row.step_ref for row in result.visible_rows] == ["s1", "s3"]
    failed_metadata = result.steps[1].metadata
    assert failed_metadata is not None
    assert failed_metadata.error_classification == classification
    assert "private transport details" not in repr(result)


@pytest.mark.asyncio
async def test_gemini_unreadable_response_preserves_successful_siblings() -> None:
    client = _gemini_client(_gemini_response(json.dumps(_output("s1", "sugar"))))
    client.aio.models.generate_content.side_effect = [
        _gemini_response(json.dumps(_output("s1", "sugar"))),
        genai_errors.UnknownApiResponseError("private response"),
        _gemini_response(json.dumps(_output("s3", "sugar"))),
    ]
    result = await StepAnnotationGenerator(_settings("gemini"), client).generate(
        _snapshot("Stir sugar.", "Add sugar.", "Fold in sugar."),
        source_fingerprint=FINGERPRINT,
    )
    assert [step.status for step in result.steps] == [
        GenerationStatus.VALIDATED,
        GenerationStatus.PROVIDER_ERROR,
        GenerationStatus.VALIDATED,
    ]
    assert [row.step_ref for row in result.visible_rows] == ["s1", "s3"]
    assert result.steps[1].metadata is not None
    assert result.steps[1].metadata.error_classification == "provider_api_error"
    assert "private response" not in repr(result)


@pytest.mark.asyncio
async def test_invalid_target_response_is_an_explicit_failed_step() -> None:
    response = _openai_response({"step_ref": "s2", "items": [], "warnings": []})
    result = await StepAnnotationGenerator(
        _settings(), _openai_client(response)
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)
    step_result = result.steps[0]
    assert result.status is BatchGenerationStatus.FAILED
    assert step_result.status is GenerationStatus.VALIDATION_REJECTED
    assert isinstance(step_result.annotations, RejectedOutput)
    assert step_result.annotations.reasons[0].code is RejectionCode.TARGET_STEP
    assert result.visible_rows == ()


@pytest.mark.asyncio
async def test_valid_withheld_target_is_distinct_from_empty_step() -> None:
    withheld = {"step_ref": "s1", "items": [], "warnings": ["ambiguous_identity"]}
    result = await StepAnnotationGenerator(
        _settings(), _openai_client(_openai_response(withheld))
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)

    assert result.status is BatchGenerationStatus.COMPLETE
    step_result = result.steps[0]
    assert step_result.status is GenerationStatus.VALIDATED_WITH_WITHHELD_STEPS
    assert isinstance(step_result.annotations, ValidatedAnnotations)
    assert step_result.annotations.steps[0].state is StepState.WITHHELD
    assert step_result.annotations.visible_rows == ()


@pytest.mark.asyncio
async def test_provider_refusal_is_distinct_and_provider_text_is_not_returned() -> None:
    result = await StepAnnotationGenerator(
        _settings(), _openai_client(_refusal_response())
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)
    step_result = result.steps[0]
    assert result.status is BatchGenerationStatus.FAILED
    assert step_result.status is GenerationStatus.REFUSED
    assert step_result.annotations is None
    assert step_result.metadata is not None
    assert step_result.metadata.error_classification == "provider_refusal"
    assert "private provider text" not in repr(result)


@pytest.mark.asyncio
async def test_incomplete_openai_and_gemini_responses_are_distinct() -> None:
    openai_result = await StepAnnotationGenerator(
        _settings(),
        _openai_client(_openai_response("", status="incomplete")),
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)
    gemini_result = await StepAnnotationGenerator(
        _settings("gemini"),
        _gemini_client(
            _gemini_response(
                None,
                finish_reason=types.FinishReason.MAX_TOKENS,
            )
        ),
    ).generate(SNAPSHOT, source_fingerprint=FINGERPRINT)
    assert openai_result.steps[0].status is GenerationStatus.INCOMPLETE
    assert gemini_result.steps[0].status is GenerationStatus.INCOMPLETE


@pytest.mark.asyncio
async def test_provider_api_error_is_classified_without_success_fallback() -> None:
    client = _openai_client(_openai_response(""))
    client.responses.create.side_effect = openai.APIStatusError(
        "temporary provider error",
        response=httpx.Response(  # type: ignore[arg-type]
            503,
            request=httpx.Request("POST", "https://api.openai.com/v1/responses"),
        ),
        body=None,
    )
    result = await StepAnnotationGenerator(_settings(), client).generate(
        SNAPSHOT, source_fingerprint=FINGERPRINT
    )
    step_result = result.steps[0]
    assert result.status is BatchGenerationStatus.FAILED
    assert step_result.status is GenerationStatus.PROVIDER_ERROR
    assert step_result.annotations is None
    assert step_result.metadata is not None
    assert step_result.metadata.error_classification == "transient_service_error"


@pytest.mark.asyncio
async def test_timeout_is_classified_without_cross_provider_fallback() -> None:
    client = _openai_client(_openai_response(""))
    client.responses.create.side_effect = TimeoutError()
    settings = Settings(
        SECRET_KEY="test",
        STEP_ANNOTATION_PROVIDER="openai",
        OPENAI_API_KEY="test-key",
        GEMINI_API_KEY="configured-but-not-selected",
    )
    with patch("services.step_annotations.generation.genai.Client") as gemini:
        result = await StepAnnotationGenerator(settings, client).generate(
            SNAPSHOT, source_fingerprint=FINGERPRINT
        )

    step_result = result.steps[0]
    assert step_result.status is GenerationStatus.PROVIDER_ERROR
    assert step_result.metadata is not None
    assert step_result.metadata.error_classification == "transient_network_error"
    gemini.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_preserves_siblings_and_classifies_attempt() -> None:
    snapshot = _snapshot(
        "Stir in the sugar.",
        "Fold in the sugar.",
        "Taste the sugar.",
    )
    client = _openai_client()
    client.responses.create.side_effect = [
        _openai_response(_output("s1", "sugar")),
        asyncio.CancelledError(),
    ]
    with pytest.raises(StepAnnotationGenerationCancelled) as caught:
        await StepAnnotationGenerator(_settings(), client).generate(
            snapshot, source_fingerprint=FINGERPRINT
        )

    partial = caught.value.result
    assert partial.status is BatchGenerationStatus.CANCELLED
    assert [step.status for step in partial.steps] == [
        GenerationStatus.VALIDATED,
        GenerationStatus.CANCELLED,
        GenerationStatus.NOT_ATTEMPTED,
    ]
    assert [row.step_ref for row in partial.visible_rows] == ["s1"]
    assert partial.steps[1].metadata is not None
    assert partial.steps[1].metadata.error_classification == "cancelled"
    assert client.responses.create.await_count == 2


@pytest.mark.asyncio
async def test_empty_steps_are_skipped_without_a_provider_request() -> None:
    snapshot = _snapshot("", "Stir in the sugar.")
    result = await StepAnnotationGenerator(
        _settings(), _openai_client(_openai_response(_output("s2", "sugar")))
    ).generate(snapshot, source_fingerprint=FINGERPRINT)
    assert result.status is BatchGenerationStatus.COMPLETE
    assert [step.status for step in result.steps] == [
        GenerationStatus.SKIPPED_EMPTY,
        GenerationStatus.VALIDATED,
    ]
    assert result.steps[0].metadata is None


@pytest.mark.asyncio
async def test_all_empty_steps_do_not_dispatch_or_return_success_shaped_rows() -> None:
    client = _openai_client()
    result = await StepAnnotationGenerator(_settings(), client).generate(
        _snapshot("", "  "), source_fingerprint=FINGERPRINT
    )
    assert result.status is BatchGenerationStatus.NO_TARGET_STEPS
    assert all(step.status is GenerationStatus.SKIPPED_EMPTY for step in result.steps)
    assert result.visible_rows == ()
    client.responses.create.assert_not_awaited()


def test_provider_schema_projection_keeps_shape_and_does_not_mutate_contract() -> None:
    from services.step_annotations.schema import OUTPUT_SCHEMA

    original = json.dumps(OUTPUT_SCHEMA, sort_keys=True)
    projected = project_output_schema_for_provider()

    def keys(value: object) -> set[str]:
        if isinstance(value, dict):
            return set(value) | set().union(*(keys(item) for item in value.values()))
        if isinstance(value, list):
            return set().union(*(keys(item) for item in value))
        return set()

    assert not keys(projected) & {
        "$schema",
        "$id",
        "title",
        "pattern",
        "minLength",
        "minItems",
    }
    assert projected["required"] == ["step_ref", "items", "warnings"]
    assert projected["additionalProperties"] is False
    assert json.dumps(OUTPUT_SCHEMA, sort_keys=True) == original
