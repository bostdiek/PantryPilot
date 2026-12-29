"""Contract tests for source-bound target-step amounts."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from services.step_annotations import ValidatedAnnotations, parse_snapshot
from services.step_annotations.schema import (
    OUTPUT_SCHEMA,
    SNAPSHOT_SCHEMA,
    schema_errors,
)
from services.step_annotations.validator import validate_step_annotations


_CONTRACT_SUBDIR = Path("contracts") / "step-ingredient-annotations"
CONTRACT_DIR = next(
    (
        parent / _CONTRACT_SUBDIR
        for parent in Path(__file__).resolve().parents
        if (parent / _CONTRACT_SUBDIR).is_dir()
    ),
    Path(_CONTRACT_SUBDIR),
)
if not CONTRACT_DIR.is_dir():  # pragma: no cover - only outside a full checkout
    pytest.skip(f"contract folder not found at {CONTRACT_DIR}", allow_module_level=True)


def _load(path: str) -> Any:
    return json.loads((CONTRACT_DIR / path).read_text(encoding="utf-8"))


def _strict_subset_violations(schema: dict[str, Any], path: str = "$") -> list[str]:
    errors = []
    if schema.get("type") == "object":
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is not False:
            errors.append(f"{path}: additionalProperties must be false")
        if set(schema.get("required", [])) != set(properties):
            errors.append(f"{path}: every property must be required")
        for name, child in properties.items():
            errors.extend(_strict_subset_violations(child, f"{path}.{name}"))
    if schema.get("type") == "array":
        errors.extend(_strict_subset_violations(schema.get("items", {}), f"{path}[]"))
    return errors


def _old_allocation_fields(value: Any) -> set[str]:
    forbidden = {"portion_id", "after_portions", "qualifier"}
    if isinstance(value, dict):
        return (set(value) & forbidden) | set().union(
            *(_old_allocation_fields(child) for child in value.values()), set()
        )
    if isinstance(value, list):
        return set().union(*(_old_allocation_fields(child) for child in value), set())
    return set()


def test_embedded_output_schema_matches_single_target_contract_file() -> None:
    contract_schema = _load("schemas/output-quantity.v1.schema.json")
    assert OUTPUT_SCHEMA == contract_schema
    assert _strict_subset_violations(OUTPUT_SCHEMA) == []
    assert _strict_subset_violations(SNAPSHOT_SCHEMA) == []
    assert "steps" not in OUTPUT_SCHEMA["properties"]
    assert OUTPUT_SCHEMA["required"] == ["step_ref", "items", "warnings"]
    item_schema = OUTPUT_SCHEMA["properties"]["items"]["items"]
    assert item_schema["properties"]["reference_type"]["enum"] == [
        "step_amount",
        "recipe_total_reference",
    ]


def test_allocation_fields_are_absent_from_active_contract_examples() -> None:
    examples = _load("examples/v1.json")
    outputs = _load("examples/v1-outputs.json")
    assert _old_allocation_fields(examples) == set()
    assert _old_allocation_fields(outputs) == set()
    assert examples["retired_heldout"]["status"] == "exposed_not_reusable"
    assert outputs["contract_version"] == examples["examples_version"]


def test_transformed_cases_are_drafts_not_qualification_references() -> None:
    examples = _load("examples/v1.json")
    cases = examples["cases"]
    assert len(cases) == 42
    assert [case["id"] for case in cases] == [
        f"{number:02d}" for number in range(1, 43)
    ]
    assert examples["review_summary"]["status"] == "draft-ai-authored"
    assert all(case["review"]["status"] == "draft-ai-authored" for case in cases)
    assert "not approve" in examples["review_summary"]["statement"]


def test_new_partial_drafts_have_valid_references_and_withheld_steps() -> None:
    examples = _load("examples/v1.json")["cases"][-6:]
    for case in examples:
        snapshot = parse_snapshot(case["snapshot"])
        expected_steps = case["expected"]["steps"]
        assert case["expected"]["visible_rows"]
        assert any(step["state"] == "withheld" for step in expected_steps)
        for expected in expected_steps:
            output = {
                "step_ref": expected["step_ref"],
                "items": [
                    {
                        **item,
                        "evidence": [
                            {"quote": span["quote"]} for span in item["evidence"]
                        ],
                    }
                    for item in expected["items"]
                ],
                "warnings": expected["warnings"],
            }
            result = validate_step_annotations(
                snapshot, output, target_step_ref=expected["step_ref"]
            )
            assert isinstance(result, ValidatedAnnotations), result
            assert result.steps[0].state.value == expected["state"]


@pytest.mark.parametrize(
    ("case_id", "expected_pairs"),
    [
        ("12", {("s1", "i1"), ("s2", "i1")}),
        ("13", {("s1", "i1")}),
        ("20", {("s1", "i1"), ("s2", "i1")}),
        ("24", {("s1", "i1")}),
        ("31", {("s1", "i1"), ("s1", "i2"), ("s2", "i1"), ("s3", "i2")}),
        ("35", {("s1", "i1"), ("s2", "i1"), ("s3", "i1")}),
    ],
)
def test_splits_and_conflicting_steps_still_reference_recipe_totals(
    case_id: str, expected_pairs: set[tuple[str, str]]
) -> None:
    case = next(
        case for case in _load("examples/v1.json")["cases"] if case["id"] == case_id
    )
    assert {
        (row["step_ref"], row["ingredient_ref"])
        for row in case["expected"]["visible_rows"]
    } == expected_pairs


@pytest.mark.parametrize(
    "case", _load("examples/v1.json")["cases"], ids=lambda case: case["id"]
)
def test_expected_rows_use_a_source_bound_amount_and_label(
    case: dict[str, Any],
) -> None:
    snapshot = case["snapshot"]
    ingredients = {item["ref"]: item for item in snapshot["ingredients"]}
    step_refs = [step["ref"] for step in snapshot["steps"]]
    canonical = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert hashlib.sha256(canonical.encode()).hexdigest() == case["snapshot_sha256"]

    expected = case["expected"]
    assert [step["step_ref"] for step in expected["steps"]] == step_refs
    for row in expected["visible_rows"]:
        ingredient = ingredients[row["ingredient_ref"]]
        if row["reference_type"] == "recipe_total_reference":
            assert row["quantity"] == ingredient["quantity"]
        else:
            assert row["reference_type"] == "step_amount"
        assert row["unit"] == ingredient["unit"]
    expected_keys = {
        (step["step_ref"], item["ingredient_ref"])
        for step in expected["steps"]
        if step["state"] != "withheld"
        for item in step["items"]
    }
    visible_keys = {
        (row["step_ref"], row["ingredient_ref"]) for row in expected["visible_rows"]
    }
    assert visible_keys == expected_keys


def test_fixture_responses_are_single_target_and_source_bound() -> None:
    examples = {case["id"]: case for case in _load("examples/v1.json")["cases"]}
    outputs = _load("examples/v1-outputs.json")
    assert outputs["valid"]

    for entry in outputs["valid"]:
        case = examples[entry["case"]]
        snapshot = parse_snapshot(case["snapshot"])
        target_ref = entry["step_ref"]
        target_source = next(step for step in snapshot.steps if step.ref == target_ref)
        assert target_source.text.strip()
        assert entry["output"]["step_ref"] == target_ref
        assert not schema_errors(entry["output"], OUTPUT_SCHEMA)
        result = validate_step_annotations(
            snapshot, entry["output"], target_step_ref=target_ref
        )
        assert isinstance(result, ValidatedAnnotations), result
        for row in result.visible_rows:
            ingredient = next(
                item for item in snapshot.ingredients if item.ref == row.ingredient_ref
            )
            if row.reference_type.value == "recipe_total_reference":
                assert row.quantity == ingredient.quantity_text
            assert row.unit == ingredient.unit


@pytest.mark.parametrize(
    ("case_id", "quantities"),
    [
        ("10", ["1/4", "3/4"]),
        ("14", ["1/2", "1/2"]),
        ("19", ["1/2", "1/2"]),
    ],
)
def test_determined_quantities_cover_explicit_remainder_and_equal_split(
    case_id: str, quantities: list[str]
) -> None:
    case = next(
        case for case in _load("examples/v1.json")["cases"] if case["id"] == case_id
    )
    rows = case["expected"]["visible_rows"]
    assert [row["quantity"] for row in rows] == quantities
    assert all(row["reference_type"] == "step_amount" for row in rows)


def test_evidence_offsets_count_unicode_code_points() -> None:
    case = next(
        case for case in _load("examples/v1.json")["cases"] if case["id"] == "36"
    )
    text = case["snapshot"]["steps"][0]["text"]
    evidence = case["expected"]["steps"][0]["items"][0]["evidence"][0]
    assert text[evidence["start"] :].startswith(evidence["quote"])
    assert len(text[: evidence["start"]].encode("utf-16-le")) // 2 == 12
