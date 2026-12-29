"""Tests for source-bound target-step recipe-total validation."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from services.step_annotations import (
    RejectedOutput,
    RejectionCode,
    Snapshot,
    StepState,
    ValidatedAnnotations,
    parse_snapshot,
    validate_step_annotations,
    validate_step_annotations_json,
)


_CONTRACT_DIR = (
    Path(__file__).resolve().parents[3] / "contracts" / "step-ingredient-annotations"
)
_EXAMPLES = json.loads(
    (_CONTRACT_DIR / "examples" / "v1.json").read_text(encoding="utf-8")
)
_OUTPUTS = json.loads(
    (_CONTRACT_DIR / "examples" / "v1-outputs.json").read_text(encoding="utf-8")
)
_CASES = {case["id"]: case for case in _EXAMPLES["cases"]}


def _snapshot(*texts: str, quantity: str | None = "1") -> Snapshot:
    return parse_snapshot(
        {
            "servings": None,
            "ingredients": [
                {
                    "ref": "i1",
                    "name": "sugar",
                    "quantity": quantity,
                    "unit": "cup",
                    "prep": None,
                    "optional": False,
                    "note": None,
                }
            ],
            "steps": [
                {"ref": f"s{index}", "text": text}
                for index, text in enumerate(texts, 1)
            ],
        }
    )


def _item(
    *,
    ingredient_ref: str = "i1",
    quantity: str = "1",
    unit: str | None = "cup",
    reference_type: str = "recipe_total_reference",
    role: str = "use",
    quote: str = "sugar",
) -> dict[str, Any]:
    return {
        "ingredient_ref": ingredient_ref,
        "quantity": quantity,
        "unit": unit,
        "reference_type": reference_type,
        "role": role,
        "provenance": {
            "basis": "total",
            "fraction": None,
            "basis_evidence": [],
            "source_amounts": [],
        },
        "evidence": [{"quote": quote}],
    }


def _output(
    step_ref: str = "s1",
    *items: dict[str, Any],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return {"step_ref": step_ref, "items": list(items), "warnings": warnings or []}


def _validated(outcome: object) -> ValidatedAnnotations:
    assert isinstance(outcome, ValidatedAnnotations), outcome
    return outcome


def test_fixture_outputs_validate_per_target_step() -> None:
    for entry in _OUTPUTS["valid"]:
        case = _CASES[entry["case"]]
        result = validate_step_annotations(
            parse_snapshot(case["snapshot"]),
            entry["output"],
            target_step_ref=entry["step_ref"],
        )
        assert isinstance(result, ValidatedAnnotations), entry["case"]
        assert result.target_step_ref == entry["step_ref"]


def _fixture_output(case_id: str, step_ref: str) -> dict[str, Any]:
    entry = next(
        entry
        for entry in _OUTPUTS["valid"]
        if entry["case"] == case_id and entry["step_ref"] == step_ref
    )
    return copy.deepcopy(entry["output"])


@pytest.mark.parametrize(
    ("case_id", "step_ref", "quantity"),
    [
        ("10", "s1", "1/4"),
        ("10", "s2", "3/4"),
        ("14", "s1", "1/2"),
        ("14", "s2", "1/2"),
        ("19", "s2", "1/2"),
        ("33", "s4", "1/2"),
    ],
)
def test_determined_amounts_use_source_bound_arithmetic(
    case_id: str, step_ref: str, quantity: str
) -> None:
    snapshot = parse_snapshot(_CASES[case_id]["snapshot"])
    result = _validated(
        validate_step_annotations(
            snapshot, _fixture_output(case_id, step_ref), target_step_ref=step_ref
        )
    )
    assert result.visible_rows[0].quantity == quantity
    assert result.visible_rows[0].reference_type.value == "step_amount"


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ("missing_occurrence", RejectionCode.EVIDENCE),
        ("invented_operand", RejectionCode.AMOUNT),
        ("wrong_remainder", RejectionCode.AMOUNT),
        ("future_source", RejectionCode.REFERENCE),
        ("wrong_label", RejectionCode.LABEL),
        ("overlapping_occurrence", RejectionCode.EVIDENCE),
    ],
)
def test_invalid_remainder_provenance_is_rejected(
    mutation: str, code: RejectionCode
) -> None:
    output = _fixture_output("14", "s2")
    item = output["items"][0]
    sources = item["provenance"]["source_amounts"]
    if mutation == "missing_occurrence":
        sources.append(copy.deepcopy(sources[0]))
    elif mutation == "invented_operand":
        sources[0]["quantity"] = "1/2"
    elif mutation == "wrong_remainder":
        item["quantity"] = "3/4"
    elif mutation == "future_source":
        sources[0]["step_ref"] = "s2"
    elif mutation == "overlapping_occurrence":
        sources[1]["quote"] = "1/4 cup"
    else:
        item["reference_type"] = "recipe_total_reference"
    result = validate_step_annotations(
        parse_snapshot(_CASES["14"]["snapshot"]), output, target_step_ref="s2"
    )
    assert isinstance(result, RejectedOutput)
    assert result.reasons[0].code is code


def test_remainder_retains_distinct_source_evidence_without_logging_quotes() -> None:
    snapshot = parse_snapshot(_CASES["14"]["snapshot"])
    result = _validated(
        validate_step_annotations(
            snapshot, _fixture_output("14", "s2"), target_step_ref="s2"
        )
    )
    provenance = result.steps[0].reminders[0].provenance
    assert provenance.basis == "remainder"
    assert len(provenance.source_amounts) == 2
    first, second = provenance.source_amounts
    assert first.evidence.step_ref == second.evidence.step_ref == "s1"
    assert first.evidence.span.start != second.evidence.span.start
    assert first.evidence.span.quote == second.evidence.span.quote == "1/4 cup sugar"
    assert "1/4 cup sugar" not in repr(result)
    assert "1/4 cup sugar" not in str(result.log_summary())


@pytest.mark.parametrize(
    ("phrase", "source_quantity"),
    [("1/4 cup sugar", "1/4"), ("one quarter cup sugar", "1/4")],
)
def test_omitted_same_step_amount_falls_back_to_total(
    phrase: str, source_quantity: str
) -> None:
    item = _item(quantity=source_quantity, reference_type="step_amount", quote=phrase)
    source = {
        "step_ref": "s1",
        "basis": "explicit",
        "quantity": source_quantity,
        "fraction": None,
        "quote": phrase,
    }
    item["provenance"].update(basis="explicit", source_amounts=[source])
    snapshot = _snapshot(f"Mix {phrase} with {phrase}.")
    result = _validated(
        validate_step_annotations(snapshot, _output("s1", item), target_step_ref="s1")
    )
    assert result.visible_rows[0].quantity == "1"
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"
    assert result.steps[0].reminders[0].fallback_reason == "source_incomplete"
    assert result.log_summary()["incomplete_source_fallbacks"] == 1

    item["quantity"] = "1/2"
    item["provenance"]["source_amounts"].append(copy.deepcopy(source))
    complete = _validated(
        validate_step_annotations(snapshot, _output("s1", item), target_step_ref="s1")
    )
    assert complete.visible_rows[0].quantity == "1/2"
    assert complete.visible_rows[0].reference_type.value == "step_amount"


def test_one_broad_quote_cannot_account_for_two_literal_amounts() -> None:
    text = "Mix 1/4 cup sugar with 1/4 cup sugar."
    item = _item(quantity="1/4", reference_type="step_amount", quote="sugar")
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1/4",
                "fraction": None,
                "quote": text,
            }
        ],
    )
    result = _validated(
        validate_step_annotations(
            _snapshot(text), _output("s1", item), target_step_ref="s1"
        )
    )
    assert result.visible_rows[0].quantity == "1"
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"


def test_incomplete_amount_without_listed_total_is_rejected() -> None:
    phrase = "1/4 cup sugar"
    item = _item(quantity="1/4", reference_type="step_amount", quote=phrase)
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1/4",
                "fraction": None,
                "quote": phrase,
            }
        ],
    )
    result = validate_step_annotations(
        _snapshot(f"Mix {phrase} with {phrase}.", quantity=None),
        _output("s1", item),
        target_step_ref="s1",
    )
    assert isinstance(result, RejectedOutput)
    assert result.reasons[0].kind == "source_incomplete"


def test_omitted_prior_use_falls_back_instead_of_accepting_wrong_remainder() -> None:
    first = "1/4 cup sugar"
    second = "1/2 cup sugar"
    snapshot = _snapshot(f"Add {first}.", f"Add {second}.", "Add remaining sugar.")
    item = _item(quantity="3/4", reference_type="step_amount", quote="remaining sugar")
    item["provenance"].update(
        basis="remainder",
        basis_evidence=[{"step_ref": "s3", "quote": "remaining sugar"}],
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1/4",
                "fraction": None,
                "quote": first,
            }
        ],
    )
    result = _validated(
        validate_step_annotations(snapshot, _output("s3", item), target_step_ref="s3")
    )
    assert result.visible_rows[0].quantity == "1"
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"
    assert result.steps[0].reminders[0].fallback_reason == "source_incomplete"

    item["quantity"] = "1/4"
    item["provenance"]["source_amounts"].append(
        {
            "step_ref": "s2",
            "basis": "explicit",
            "quantity": "1/2",
            "fraction": None,
            "quote": second,
        }
    )
    complete = _validated(
        validate_step_annotations(snapshot, _output("s3", item), target_step_ref="s3")
    )
    assert complete.visible_rows[0].quantity == "1/4"
    assert complete.visible_rows[0].reference_type.value == "step_amount"


@pytest.mark.parametrize(
    (
        "source_text",
        "source_quantity",
        "remainder",
        "expected_quantity",
        "expected_type",
    ),
    [
        ("Add 1 cup sugar and 2 cups flour.", "2", "1", "3", "recipe_total_reference"),
        ("Add 1 cup sugar and 2 cups flour.", "1", "2", "2", "step_amount"),
        (
            "Add one half cup sugar and 2 cups flour.",
            "0.5",
            "5/2",
            "5/2",
            "step_amount",
        ),
        (
            "Add 1 cup sugar and 1 cup sugar and 2 cups flour.",
            "1",
            "2",
            "3",
            "recipe_total_reference",
        ),
    ],
)
def test_remainder_binds_operand_to_ingredient_in_broad_quote(
    source_text: str,
    source_quantity: str,
    remainder: str,
    expected_quantity: str,
    expected_type: str,
) -> None:
    snapshot = parse_snapshot(
        {
            "servings": None,
            "ingredients": [
                {
                    "ref": ref,
                    "name": name,
                    "quantity": "3",
                    "unit": "cup",
                    "prep": None,
                    "optional": False,
                    "note": None,
                }
                for ref, name in [("i1", "sugar"), ("i2", "flour")]
            ],
            "steps": [
                {"ref": "s1", "text": source_text},
                {"ref": "s2", "text": "Add remaining sugar."},
            ],
        }
    )
    item = _item(
        quantity=remainder, reference_type="step_amount", quote="remaining sugar"
    )
    item["provenance"].update(
        basis="remainder",
        basis_evidence=[{"step_ref": "s2", "quote": "remaining sugar"}],
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": source_quantity,
                "fraction": None,
                "quote": source_text,
            }
        ],
    )
    result = _validated(
        validate_step_annotations(snapshot, _output("s2", item), target_step_ref="s2")
    )
    assert result.visible_rows[0].quantity == expected_quantity
    assert result.visible_rows[0].reference_type.value == expected_type
    if expected_type == "recipe_total_reference":
        assert result.steps[0].reminders[0].fallback_reason == "source_incomplete"


def test_wrong_operand_without_listed_total_is_rejected() -> None:
    source_text = "Add 1 cup sugar and 2 cups flour."
    item = _item(quantity="2", reference_type="step_amount", quote=source_text)
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "2",
                "fraction": None,
                "quote": source_text,
            }
        ],
    )
    result = validate_step_annotations(
        _snapshot(source_text, quantity=None), _output("s1", item), target_step_ref="s1"
    )
    assert isinstance(result, RejectedOutput)
    assert result.reasons[0].kind == "source_incomplete"


def test_reusing_prepared_ingredient_does_not_invent_an_additional_source() -> None:
    snapshot = _snapshot(
        "Prepare 1/4 cup sugar.", "Stir the prepared sugar.", "Add remaining sugar."
    )
    item = _item(quantity="3/4", reference_type="step_amount", quote="remaining sugar")
    item["provenance"].update(
        basis="remainder",
        basis_evidence=[{"step_ref": "s3", "quote": "remaining sugar"}],
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1/4",
                "fraction": None,
                "quote": "1/4 cup sugar",
            }
        ],
    )
    result = _validated(
        validate_step_annotations(snapshot, _output("s3", item), target_step_ref="s3")
    )
    assert result.visible_rows[0].quantity == "3/4"
    assert result.visible_rows[0].reference_type.value == "step_amount"


def test_equal_split_requires_source_supported_fraction() -> None:
    output = _fixture_output("19", "s2")
    output["items"][0]["provenance"]["fraction"] = "1/3"
    output["items"][0]["quantity"] = "1/3"
    result = validate_step_annotations(
        parse_snapshot(_CASES["19"]["snapshot"]), output, target_step_ref="s2"
    )
    assert isinstance(result, RejectedOutput)
    assert result.reasons[0].code is RejectionCode.AMOUNT


@pytest.mark.parametrize(
    ("phrase", "amount"),
    [
        ("1 1/2 cup sugar", "3/2"),
        ("1½ cup sugar", "3/2"),
        ("one and a half cup sugar", "3/2"),
        ("three quarters cup sugar", "3/4"),
    ],
)
def test_stated_mixed_and_written_fractions(phrase: str, amount: str) -> None:
    item = _item(quantity=amount, reference_type="step_amount", quote=phrase)
    item["provenance"] = {
        "basis": "explicit",
        "fraction": None,
        "basis_evidence": [],
        "source_amounts": [
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": amount,
                "fraction": None,
                "quote": phrase,
            }
        ],
    }
    result = _validated(
        validate_step_annotations(
            _snapshot(f"Add {phrase}.", quantity="2"),
            _output("s1", item),
            target_step_ref="s1",
        )
    )
    assert result.visible_rows[0].quantity == amount


def test_written_fraction_does_not_support_its_numerator_as_an_amount() -> None:
    phrase = "one quarter cup sugar"
    item = _item(quantity="1", reference_type="step_amount", quote=phrase)
    item["provenance"] = {
        "basis": "explicit",
        "fraction": None,
        "basis_evidence": [],
        "source_amounts": [
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1",
                "fraction": None,
                "quote": phrase,
            }
        ],
    }
    result = validate_step_annotations(
        _snapshot(f"Add {phrase}."),
        _output("s1", item),
        target_step_ref="s1",
    )
    assert isinstance(result, RejectedOutput)
    assert result.reasons[0].code is RejectionCode.AMOUNT


def test_stated_amount_with_different_source_unit_uses_total() -> None:
    phrase = "1 tablespoon sugar"
    item = _item(quantity="1", reference_type="step_amount", quote=phrase)
    item["provenance"] = {
        "basis": "explicit",
        "fraction": None,
        "basis_evidence": [],
        "source_amounts": [
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1",
                "fraction": None,
                "quote": phrase,
            }
        ],
    }
    result = _validated(
        validate_step_annotations(
            _snapshot(f"Add {phrase}."), _output("s1", item), target_step_ref="s1"
        )
    )
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"
    assert result.steps[0].reminders[0].fallback_reason == "source_incomplete"


@pytest.mark.parametrize(
    ("phrase", "amount"),
    [("1-1/2 cup sugar", "3/2"), ("1-½ cup sugar", "3/2")],
)
def test_hyphenated_mixed_numbers_are_not_truncated(phrase: str, amount: str) -> None:
    item = _item(quantity=amount, reference_type="step_amount", quote=phrase)
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": amount,
                "fraction": None,
                "quote": phrase,
            }
        ],
    )
    snapshot = _snapshot(f"Add {phrase}.", quantity="3")
    result = _validated(
        validate_step_annotations(snapshot, _output("s1", item), target_step_ref="s1")
    )
    assert result.visible_rows[0].quantity == amount
    item["quantity"] = item["provenance"]["source_amounts"][0]["quantity"] = "1"
    assert isinstance(
        validate_step_annotations(snapshot, _output("s1", item), target_step_ref="s1"),
        RejectedOutput,
    )


@pytest.mark.parametrize(
    "phrase", ["1-2 cup sugar", "1 to 2 cup sugar", "1 - 2 cup sugar", "1–2 cup sugar"]
)
def test_ambiguous_ranges_use_total_instead_of_one_endpoint(phrase: str) -> None:
    item = _item(quantity="1", reference_type="step_amount", quote=phrase)
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1",
                "fraction": None,
                "quote": phrase,
            }
        ],
    )
    result = _validated(
        validate_step_annotations(
            _snapshot(f"Add {phrase}.", quantity="3"),
            _output("s1", item),
            target_step_ref="s1",
        )
    )
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"


@pytest.mark.parametrize(
    ("phrase", "basis", "fraction", "amount"),
    [
        ("Add 1/2 cup sugar.", "fraction", "1/2", "1"),
        ("Mix 1 cup sugar and 2 cup flour.", "explicit", None, "2"),
        ("Mix sugar and 2 cup flour.", "explicit", None, "2"),
    ],
)
def test_contradictory_or_unbound_numbers_use_total(
    phrase: str, basis: str, fraction: str | None, amount: str
) -> None:
    item = _item(quantity=amount, reference_type="step_amount", quote="sugar")
    item["provenance"].update(basis=basis, fraction=fraction)
    if basis == "fraction":
        item["provenance"]["basis_evidence"] = [{"step_ref": "s1", "quote": phrase}]
        total = "2"
    else:
        item["provenance"]["source_amounts"] = [
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": amount,
                "fraction": None,
                "quote": phrase,
            }
        ]
        total = "3"
    result = _validated(
        validate_step_annotations(
            _snapshot(phrase, quantity=total),
            _output("s1", item),
            target_step_ref="s1",
        )
    )
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"


def test_remainder_cannot_contradict_target_literal() -> None:
    item = _item(quantity="3/4", reference_type="step_amount")
    item["provenance"].update(
        basis="remainder",
        basis_evidence=[{"step_ref": "s2", "quote": "sugar"}],
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1/4",
                "fraction": None,
                "quote": "1/4 cup sugar",
            }
        ],
    )
    result = _validated(
        validate_step_annotations(
            _snapshot("Add 1/4 cup sugar.", "Add 1/4 cup sugar again."),
            _output("s2", item),
            target_step_ref="s2",
        )
    )
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"


def test_fraction_of_remainder_does_not_use_full_total() -> None:
    phrase = "half the remaining sugar"
    item = _item(quantity="3/2", reference_type="step_amount", quote=phrase)
    item["provenance"].update(
        basis="fraction",
        fraction="1/2",
        basis_evidence=[{"step_ref": "s2", "quote": phrase}],
    )
    result = _validated(
        validate_step_annotations(
            _snapshot("Add 1 cup sugar.", f"Add {phrase}.", quantity="3"),
            _output("s2", item),
            target_step_ref="s2",
        )
    )
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"


@pytest.mark.parametrize(
    ("phrase", "unit"),
    [("1 tablespoon sugar", "tbsp"), ("400g sugar", "g"), ("1 cup sugar", "cups")],
)
def test_unsupported_source_unit_does_not_drop_other_items(
    phrase: str, unit: str
) -> None:
    snapshot = parse_snapshot(
        {
            "servings": None,
            "ingredients": [
                {
                    "ref": ref,
                    "name": name,
                    "quantity": "1",
                    "unit": unit,
                    "prep": None,
                    "optional": False,
                    "note": None,
                }
                for ref, name, unit in [("i1", "sugar", unit), ("i2", "salt", None)]
            ],
            "steps": [{"ref": "s1", "text": f"Add {phrase} and salt."}],
        }
    )
    amount = "400" if phrase.startswith("400") else "1"
    item = _item(quantity=amount, unit=unit, reference_type="step_amount", quote=phrase)
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": amount,
                "fraction": None,
                "quote": phrase,
            }
        ],
    )
    result = _validated(
        validate_step_annotations(
            snapshot,
            _output("s1", item, _item(ingredient_ref="i2", unit=None, quote="salt")),
            target_step_ref="s1",
        )
    )
    assert [row.reference_type.value for row in result.visible_rows] == [
        "recipe_total_reference",
        "recipe_total_reference",
    ]


def test_unsupported_source_without_total_is_rejected() -> None:
    phrase = "1 tablespoon sugar"
    item = _item(quantity="1", reference_type="step_amount", quote=phrase)
    item["provenance"].update(
        basis="explicit",
        source_amounts=[
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "1",
                "fraction": None,
                "quote": phrase,
            }
        ],
    )
    result = validate_step_annotations(
        _snapshot(f"Add {phrase}.", quantity=None),
        _output("s1", item),
        target_step_ref="s1",
    )
    assert isinstance(result, RejectedOutput)
    assert result.reasons[0].kind == "source_incomplete"


def test_obvious_prior_stated_conflict_falls_back_to_listed_total() -> None:
    phrase = "3/4 cup sugar"
    item = _item(quantity="3/4", reference_type="step_amount", quote=phrase)
    item["provenance"] = {
        "basis": "explicit",
        "fraction": None,
        "basis_evidence": [],
        "source_amounts": [
            {
                "step_ref": "s2",
                "basis": "explicit",
                "quantity": "3/4",
                "fraction": None,
                "quote": phrase,
            }
        ],
    }
    output = _output("s2", item)
    original = copy.deepcopy(output)
    result = _validated(
        validate_step_annotations(
            _snapshot("Add 1/2 cup sugar.", f"Add {phrase}."),
            output,
            target_step_ref="s2",
        )
    )
    assert result.visible_rows[0].quantity == "1"
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"
    assert result.steps[0].reminders[0].fallback_reason == "source_conflict"
    assert result.log_summary()["source_conflict_fallbacks"] == 1
    assert output == original


def test_stated_amount_above_listed_total_falls_back() -> None:
    phrase = "2 cup sugar"
    item = _item(quantity="2", reference_type="step_amount", quote=phrase)
    item["provenance"] = {
        "basis": "explicit",
        "fraction": None,
        "basis_evidence": [],
        "source_amounts": [
            {
                "step_ref": "s1",
                "basis": "explicit",
                "quantity": "2",
                "fraction": None,
                "quote": phrase,
            }
        ],
    }
    result = _validated(
        validate_step_annotations(
            _snapshot(f"Add {phrase}."), _output("s1", item), target_step_ref="s1"
        )
    )
    assert result.visible_rows[0].quantity == "1"
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"
    assert result.steps[0].reminders[0].fallback_reason == "source_conflict"


def test_visible_reference_uses_exact_source_amount_unit_and_label() -> None:
    snapshot = _snapshot("Add sugar.", quantity="1.00")
    result = _validated(
        validate_step_annotations(
            snapshot, _output("s1", _item(quantity="1")), target_step_ref="s1"
        )
    )
    assert result.steps[0].state is StepState.REFERENCED
    assert len(result.visible_rows) == 1
    assert result.visible_rows[0].quantity == "1.00"
    assert result.visible_rows[0].unit == "cup"
    assert result.visible_rows[0].reference_type.value == "recipe_total_reference"


def test_each_relevant_step_receives_the_same_full_recipe_total() -> None:
    snapshot = _snapshot("Chop sugar.", "Add sugar.")
    prep = _validated(
        validate_step_annotations(
            snapshot,
            _output("s1", _item(role="prepare", quote="sugar")),
            target_step_ref="s1",
        )
    )
    use = _validated(
        validate_step_annotations(
            snapshot,
            _output("s2", _item(quote="sugar")),
            target_step_ref="s2",
        )
    )
    assert [row.quantity for row in prep.visible_rows] == ["1"]
    assert [row.quantity for row in use.visible_rows] == ["1"]
    assert prep.visible_rows[0].ingredient_ref == use.visible_rows[0].ingredient_ref


@pytest.mark.parametrize(
    ("item", "expected_code"),
    [
        (_item(quantity="1/2"), RejectionCode.AMOUNT),
        (_item(quantity="2"), RejectionCode.AMOUNT),
        (_item(unit="tbsp"), RejectionCode.UNIT),
        (_item(ingredient_ref="i99"), RejectionCode.REFERENCE),
        (_item(quote="not present"), RejectionCode.EVIDENCE),
        (_item(reference_type="step_allocation"), RejectionCode.SCHEMA),
    ],
)
def test_unlisted_amounts_units_labels_refs_and_evidence_are_rejected(
    item: dict[str, Any], expected_code: RejectionCode
) -> None:
    outcome = validate_step_annotations(
        _snapshot("Add sugar."), _output("s1", item), target_step_ref="s1"
    )
    assert isinstance(outcome, RejectedOutput)
    assert outcome.reasons[0].code is expected_code


def test_wrong_target_identity_is_rejected() -> None:
    outcome = validate_step_annotations(
        _snapshot("Add sugar.", "Stir."),
        _output("s2", _item()),
        target_step_ref="s1",
    )
    assert isinstance(outcome, RejectedOutput)
    assert outcome.reasons[0].code is RejectionCode.TARGET_STEP


def test_duplicate_ingredient_items_are_rejected_instead_of_double_counted() -> None:
    item = _item()
    outcome = validate_step_annotations(
        _snapshot("Add sugar."),
        _output("s1", item, copy.deepcopy(item)),
        target_step_ref="s1",
    )
    assert isinstance(outcome, RejectedOutput)
    assert outcome.reasons[0].code is RejectionCode.DUPLICATE_ITEM


def test_missing_listed_amount_produces_no_numeric_row() -> None:
    snapshot = _snapshot("Add sugar.", quantity=None)
    result = _validated(
        validate_step_annotations(
            snapshot,
            _output("s1", warnings=["missing_quantity"]),
            target_step_ref="s1",
        )
    )
    assert result.steps[0].state is StepState.NONE
    assert result.visible_rows == ()


def test_ambiguous_identity_withholds_only_the_target_step() -> None:
    snapshot = _snapshot("Add the dry ingredients.")
    result = _validated(
        validate_step_annotations(
            snapshot,
            _output("s1", warnings=["ambiguous_identity"]),
            target_step_ref="s1",
        )
    )
    assert result.steps[0].state is StepState.WITHHELD
    assert result.visible_rows == ()


def test_irrelevant_ingredient_has_no_row() -> None:
    result = _validated(
        validate_step_annotations(
            _snapshot("Bake until set."),
            _output("s1"),
            target_step_ref="s1",
        )
    )
    assert result.steps[0].state is StepState.NONE
    assert result.visible_rows == ()


def test_evidence_offsets_count_unicode_code_points() -> None:
    snapshot = _snapshot("🥣 Add sugar.")
    result = _validated(
        validate_step_annotations(
            snapshot,
            _output("s1", _item()),
            target_step_ref="s1",
        )
    )
    span = result.steps[0].reminders[0].evidence[0]
    assert span.start == 6
    assert snapshot.steps[0].text[span.start :].startswith(span.quote)


@pytest.mark.parametrize(
    "raw",
    [
        '{"step_ref":"s1","step_ref":"s1","items":[],"warnings":[]}',
        '{"step_ref":"s1","items":[],"warnings":[],"extra":NaN}',
    ],
)
def test_raw_json_rejects_duplicate_keys_and_nonstandard_constants(raw: str) -> None:
    outcome = validate_step_annotations_json(
        _snapshot("Add sugar."), raw, target_step_ref="s1"
    )
    assert isinstance(outcome, RejectedOutput)
    assert outcome.reasons[0].code is RejectionCode.MALFORMED_JSON


def test_outcomes_do_not_echo_recipe_or_model_text() -> None:
    marker = "PRIVATE-RECIPE-MARKER"
    snapshot = _snapshot(f"{marker} sugar.")
    outcome = validate_step_annotations(
        snapshot,
        _output("s1", _item(quote="not present")),
        target_step_ref="s1",
    )
    assert isinstance(outcome, RejectedOutput)
    assert marker not in repr(outcome)
    assert marker not in repr(outcome.log_summary())
