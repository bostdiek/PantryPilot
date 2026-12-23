"""Unit tests for the step annotation source snapshot and fingerprint."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from crud.step_annotation_source import (
    SourceIngredient,
    build_source_snapshot,
    fingerprint_source_snapshot,
    format_quantity,
)
from schemas.recipes import IngredientIn


_CONTRACT_SUBDIR = Path("contracts") / "step-ingredient-annotations"
CONTRACT_DIR = next(
    (
        parent / _CONTRACT_SUBDIR
        for parent in Path(__file__).resolve().parents
        if (parent / _CONTRACT_SUBDIR).is_dir()
    ),
    None,
)

FLOUR = SourceIngredient(
    name="flour",
    quantity_value=Decimal("2.000"),
    quantity_unit="cup",
    prep={"method": "sifted", "size_descriptor": None},
    is_optional=False,
    user_notes=None,
)
BUTTER = SourceIngredient(
    name="butter",
    quantity_value=Decimal("0.5"),
    quantity_unit="cup",
    prep={},
    is_optional=None,
    user_notes="softened",
)


def _snapshot(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "serving_min": 4,
        "serving_max": 6,
        "ingredients": [FLOUR, BUTTER],
        "instructions": ["Sift the flour.", "Cream the butter."],
    }
    values.update(overrides)
    return build_source_snapshot(**values)


def _fingerprint(**overrides: Any) -> str:
    return fingerprint_source_snapshot(_snapshot(**overrides))


def test_snapshot_follows_v1_shape() -> None:
    assert _snapshot() == {
        "servings": {"min": 4, "max": 6},
        "ingredients": [
            {
                "ref": "i1",
                "name": "flour",
                "quantity": "2",
                "unit": "cup",
                "prep": {"method": "sifted", "size_descriptor": None},
                "optional": False,
                "note": None,
            },
            {
                "ref": "i2",
                "name": "butter",
                "quantity": "0.5",
                "unit": "cup",
                "prep": None,
                "optional": False,
                "note": "softened",
            },
        ],
        "steps": [
            {"ref": "s1", "text": "Sift the flour."},
            {"ref": "s2", "text": "Cream the butter."},
        ],
    }


def test_fingerprint_is_stable_for_identical_content() -> None:
    rebuilt = [replace(FLOUR), replace(BUTTER)]
    assert _fingerprint() == _fingerprint(ingredients=rebuilt)
    assert len(_fingerprint()) == 64
    assert _fingerprint() == _fingerprint().lower()


@pytest.mark.parametrize(
    "overrides",
    [
        {"ingredients": [replace(FLOUR, quantity_value=Decimal("3")), BUTTER]},
        {"ingredients": [replace(FLOUR, quantity_unit="g"), BUTTER]},
        {"ingredients": [replace(FLOUR, name="bread flour"), BUTTER]},
        {"ingredients": [replace(FLOUR, prep={"method": "sieved"}), BUTTER]},
        {"ingredients": [replace(FLOUR, is_optional=True), BUTTER]},
        {"ingredients": [replace(FLOUR, user_notes="spooned"), BUTTER]},
        {"serving_max": 8},
        {"serving_min": None, "serving_max": None},
        {"ingredients": [BUTTER, FLOUR]},
        {"instructions": ["Cream the butter.", "Sift the flour."]},
        {"instructions": ["Sift the flour.", "Cream the butter well."]},
    ],
    ids=[
        "quantity",
        "unit",
        "name",
        "prep",
        "optional",
        "note",
        "servings",
        "no-servings",
        "ingredient-order",
        "step-order",
        "step-text",
    ],
)
def test_every_snapshot_field_changes_the_fingerprint(
    overrides: dict[str, Any],
) -> None:
    assert _fingerprint(**overrides) != _fingerprint()


def test_duplicate_rows_stay_distinct() -> None:
    duplicated = _snapshot(ingredients=[FLOUR, FLOUR, BUTTER])
    assert [item["ref"] for item in duplicated["ingredients"]] == ["i1", "i2", "i3"]
    assert fingerprint_source_snapshot(duplicated) != _fingerprint()


def test_legacy_size_unit_maps_to_size_descriptor() -> None:
    legacy = replace(FLOUR, prep={"method": None, "size_unit": "large"})
    snapshot = _snapshot(ingredients=[legacy])
    assert snapshot["ingredients"][0]["prep"] == {
        "method": None,
        "size_descriptor": "large",
    }


@pytest.mark.parametrize("legacy_size", [None, "large"])
def test_empty_size_descriptor_is_preserved(legacy_size: str | None) -> None:
    ingredient = replace(
        FLOUR,
        prep={"method": None, "size_descriptor": "", "size_unit": legacy_size},
    )
    snapshot = _snapshot(ingredients=[ingredient])
    assert snapshot["ingredients"][0]["prep"] == {
        "method": None,
        "size_descriptor": "",
    }

    without_descriptor = _snapshot(ingredients=[replace(ingredient, prep=None)])
    assert fingerprint_source_snapshot(snapshot) != fingerprint_source_snapshot(
        without_descriptor
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.750"), "0.75"),
        (Decimal("100"), "100"),
        (Decimal("1E+2"), "100"),
        (Decimal("-0.0"), "0"),
        (0.1, "0.1"),
        (0.333, "0.333"),
        (
            Decimal("0.1000000000000000055511151231"),
            "0.1000000000000000055511151231",
        ),
        (
            Decimal("0.3330000000000000182076576039"),
            "0.3330000000000000182076576039",
        ),
        (Decimal("12345678901234567890.5"), "12345678901234567890.5"),
        (2, "2"),
        (None, None),
    ],
)
def test_format_quantity_is_exact(value: Any, expected: str | None) -> None:
    assert format_quantity(value) == expected


@pytest.mark.parametrize("value", [float("inf"), float("nan"), Decimal("Infinity")])
def test_non_finite_quantities_are_rejected(value: Any) -> None:
    with pytest.raises(ValueError, match="finite"):
        format_quantity(value)


@pytest.mark.parametrize("value", ["inf", "nan"])
def test_ingredient_requests_reject_non_finite_quantities(value: str) -> None:
    with pytest.raises(ValidationError):
        IngredientIn.model_validate({"name": "salt", "quantity_value": value})


@pytest.mark.skipif(CONTRACT_DIR is None, reason="contract folder not available")
def test_builder_reproduces_every_v1_example_snapshot() -> None:
    assert CONTRACT_DIR is not None
    examples = json.loads((CONTRACT_DIR / "examples" / "v1.json").read_text())
    for case in examples["cases"]:
        expected = case["snapshot"]
        servings = expected["servings"] or {"min": None, "max": None}
        ingredients = [
            SourceIngredient(
                name=item["name"],
                quantity_value=(
                    None if item["quantity"] is None else Decimal(item["quantity"])
                ),
                quantity_unit=item["unit"],
                prep=item["prep"],
                is_optional=item["optional"],
                user_notes=item["note"],
            )
            for item in expected["ingredients"]
        ]
        built = build_source_snapshot(
            serving_min=servings["min"],
            serving_max=servings["max"],
            ingredients=ingredients,
            instructions=[step["text"] for step in expected["steps"]],
        )
        assert built == expected, case["id"]
        # The fingerprint is domain-separated from the examples' integrity hash.
        assert fingerprint_source_snapshot(built) != case["snapshot_sha256"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "12345678901234567890123456789.1",
            "12345678901234567890123456789.2",
        ),
        (
            "1.12345678901234567890123456781",
            "1.12345678901234567890123456782",
        ),
    ],
)
def test_long_quantities_keep_distinct_text(first: str, second: str) -> None:
    assert format_quantity(Decimal(first)) == first
    assert format_quantity(Decimal(second)) == second


def test_float_like_decimals_bind_exact_values_independent_of_scale() -> None:
    first = replace(FLOUR, quantity_value=Decimal("1000000000000000128"))
    same = replace(first, quantity_value=Decimal("1000000000000000128.00"))
    different = replace(first, quantity_value=Decimal("1000000000000000100"))

    assert _fingerprint(ingredients=[first]) == _fingerprint(ingredients=[same])
    assert _fingerprint(ingredients=[first]) != _fingerprint(ingredients=[different])
