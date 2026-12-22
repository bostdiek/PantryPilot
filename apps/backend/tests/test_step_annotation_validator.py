"""The step annotation validator against the frozen v1 contract fixtures."""

import copy
import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from services.step_annotations import (
    CONTRACT_VERSION,
    FailureRule,
    InvalidSnapshotError,
    RejectedOutput,
    RejectionCode,
    Snapshot,
    StepState,
    StepWarning,
    ValidatedAnnotations,
    ValidationOutcome,
    parse_snapshot,
    validate_step_annotations,
    validate_step_annotations_json,
)
from services.step_annotations.schema import OUTPUT_SCHEMA, SNAPSHOT_SCHEMA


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


def _load(name: str) -> Any:
    return json.loads((CONTRACT_DIR / name).read_text(encoding="utf-8"))


CASES = {c["id"]: c for c in _load("examples/v1.json")["cases"]}
OUTPUTS = _load("examples/v1-outputs.json")
SNAPSHOTS = {cid: parse_snapshot(c["snapshot"]) for cid, c in CASES.items()}
REJECTIONS = {
    "schema": RejectionCode.SCHEMA,
    "step_list": RejectionCode.STEP_LIST,
    "reference": RejectionCode.REFERENCE,
}
QUANTITY_LABELS = {
    "arithmetic",
    "over_allocation",
    "remainder_dependencies",
    "portion",
}


def _invalid(fixture_id: str) -> dict[str, Any]:
    return next(e for e in OUTPUTS["invalid"] if e["id"] == fixture_id)


def _valid(case_id: str) -> dict[str, Any]:
    return next(e for e in OUTPUTS["valid"] if e["case"] == case_id)


def _validated(outcome: ValidationOutcome) -> ValidatedAnnotations:
    assert isinstance(outcome, ValidatedAnnotations), outcome
    return outcome


def _sugar_snapshot(*texts: str, quantity: str | None = "1") -> Snapshot:
    ingredient = {
        "ref": "i1",
        "name": "sugar",
        "quantity": quantity,
        "unit": "cup",
        "prep": None,
        "optional": False,
        "note": None,
    }
    steps = [{"ref": f"s{n}", "text": t} for n, t in enumerate(texts, 1)]
    return parse_snapshot(
        {"servings": None, "ingredients": [ingredient], "steps": steps}
    )


def _item(
    pid: str,
    quote: str,
    quantity: str,
    basis: str,
    *,
    stated: bool = False,
    fraction: str | None = None,
    after: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "ingredient_ref": "i1",
        "portion_id": pid,
        "role": "use",
        "stated": stated,
        "quantity": quantity,
        "unit": "cup",
        "provenance": {
            "basis": basis,
            "fraction": fraction,
            "after_portions": after or [],
        },
        "evidence": [{"quote": quote}],
    }


def _step(ref: str, *items: dict[str, Any], state: str = "add") -> dict[str, Any]:
    return {"step_ref": ref, "state": state, "warnings": [], "items": list(items)}


@pytest.mark.parametrize("entry", OUTPUTS["valid"], ids=lambda e: e["case"])
def test_valid_output_resolves_to_the_expected_result(entry: dict[str, Any]) -> None:
    expected = CASES[entry["case"]]["expected"]
    result = _validated(
        validate_step_annotations(SNAPSHOTS[entry["case"]], entry["output"])
    )
    assert result.failures == ()
    assert result.contract_version == CONTRACT_VERSION
    assert list(result.warnings) == expected["case_warnings"]
    assert [
        {
            "step_ref": s.step_ref,
            "state": s.state,
            "warnings": list(s.warnings),
            "reminders": [
                {
                    "portion_id": r.portion_id,
                    "role": r.role,
                    "stated": r.stated,
                    "evidence": [
                        {"quote": e.quote, "start": e.start} for e in r.evidence
                    ],
                }
                for r in s.reminders
            ],
        }
        for s in result.steps
    ] == expected["steps"]
    assert sorted(
        (p.id, p.ingredient_ref, p.canonical_quantity, p.unit, p.source)
        for p in result.portions
    ) == sorted(
        (p["id"], p["ingredient_ref"], p["quantity"], p["unit"], p["source"])
        for p in expected["portions"]
    )
    assert [
        {
            "step_ref": r.step_ref,
            "ingredient_ref": r.ingredient_ref,
            "portion_id": r.portion_id,
            "quantity": r.quantity,
            "unit": r.unit,
            "qualifier": r.qualifier,
        }
        for r in result.visible_rows
    ] == expected["visible_rows"]


@pytest.mark.parametrize("entry", OUTPUTS["invalid"], ids=lambda e: e["id"])
def test_invalid_output_fails_only_where_labelled(entry: dict[str, Any]) -> None:
    violation = entry["violation"]
    outcome = validate_step_annotations(SNAPSHOTS[entry["case"]], entry["output"])
    if violation in REJECTIONS:
        assert isinstance(outcome, RejectedOutput), outcome
        assert {r.code for r in outcome.reasons} == {REJECTIONS[violation]}
        return
    result = _validated(outcome)
    assert {f.rule for f in result.failures} == {FailureRule(violation)}
    code = (
        StepWarning.QUANTITY_CONFLICT
        if violation in QUANTITY_LABELS
        else StepWarning.INVALID_INPUT
    )
    failed_steps = {f.step_ref for f in result.failures}
    for step in result.steps:
        withheld = step.step_ref in failed_steps
        assert (step.state is StepState.WITHHELD) == (
            withheld or step.model_state is StepState.WITHHELD
        )
        if withheld:
            assert code in step.warnings
    assert not failed_steps & {r.step_ref for r in result.visible_rows}


MARKER = "ZQX-SECRET-MARKER"


def _marked_snapshot() -> Snapshot:
    snapshot = copy.deepcopy(CASES["01"]["snapshot"])
    snapshot["ingredients"][0]["name"] = MARKER
    snapshot["ingredients"][0]["unit"] = MARKER
    snapshot["steps"][0]["text"] += f" {MARKER}"
    return parse_snapshot(snapshot)


def _assert_no_marker(outcome: ValidationOutcome) -> None:
    texts = [repr(outcome), json.dumps(outcome.log_summary())]
    if isinstance(outcome, RejectedOutput):
        texts += [str(r) for r in outcome.reasons]
    assert not any(MARKER in t for t in texts)


def test_outcomes_never_carry_recipe_or_model_text() -> None:
    snapshot = _marked_snapshot()
    output = copy.deepcopy(_valid("01")["output"])
    for step in output["steps"]:
        for item in step["items"]:
            if item["ingredient_ref"] == "i1":
                item["unit"] = MARKER
    output["steps"][0]["items"][0]["evidence"][0]["quote"] = f"{MARKER}!"
    result = _validated(validate_step_annotations(snapshot, output))
    assert result.failures
    _assert_no_marker(result)
    assert not any(s.text in json.dumps(result.log_summary()) for s in snapshot.steps)
    output["steps"][0]["items"][0]["evidence"][0]["quote"] = MARKER
    passing = _validated(validate_step_annotations(snapshot, output))
    assert any(
        e.quote == MARKER for r in passing.steps[0].reminders for e in r.evidence
    )
    assert any(row.unit == MARKER for row in passing.visible_rows)
    _assert_no_marker(passing)
    output["steps"][0][MARKER] = MARKER
    _assert_no_marker(validate_step_annotations(snapshot, output))
    output["steps"][0]["items"][0]["ingredient_ref"] = "i99"
    del output["steps"][0][MARKER]
    _assert_no_marker(validate_step_annotations(snapshot, output))


def test_snapshot_errors_never_carry_recipe_text() -> None:
    snapshot = copy.deepcopy(CASES["01"]["snapshot"])
    snapshot["ingredients"][0]["name"] = MARKER
    snapshot["steps"][0][MARKER] = MARKER
    with pytest.raises(InvalidSnapshotError) as error:
        parse_snapshot(snapshot)
    assert MARKER not in str(error.value)


@pytest.mark.parametrize(
    ("field", "value", "path"),
    [
        ("quantity", "1" * 5000, "$.steps[0].items[0].quantity"),
        # Parses, but its 10**4300 denominator can't be turned back into text.
        ("quantity", "0." + "0" * 4299 + "1", "$.steps[0].items[0].quantity"),
        ("fraction", "1/" + "1" * 5000, "$.steps[0].items[0].provenance.fraction"),
    ],
)
def test_amount_too_large_to_represent_is_a_schema_rejection(
    field: str, value: str, path: str
) -> None:
    output = copy.deepcopy(_valid("01")["output"])
    item = output["steps"][0]["items"][0]
    (item["provenance"] if field == "fraction" else item)[field] = value
    for outcome in (
        validate_step_annotations(SNAPSHOTS["01"], output),
        validate_step_annotations_json(SNAPSHOTS["01"], json.dumps(output)),
    ):
        assert isinstance(outcome, RejectedOutput)
        assert [(r.code, r.path) for r in outcome.reasons] == [
            (RejectionCode.SCHEMA, path)
        ]


@pytest.mark.parametrize("quantity", ["9" * 5000, "0." + "0" * 4299 + "1"])
def test_snapshot_amount_too_large_to_represent_is_invalid(quantity: str) -> None:
    snapshot = copy.deepcopy(CASES["01"]["snapshot"])
    snapshot["ingredients"][0]["quantity"] = quantity
    with pytest.raises(InvalidSnapshotError, match=r"\$\.ingredients\[0\]"):
        parse_snapshot(snapshot)


def test_extra_property_reports_only_the_parent_path() -> None:
    output = copy.deepcopy(_valid("01")["output"])
    output["steps"][0]["secret recipe note"] = 1
    outcome = validate_step_annotations(SNAPSHOTS["01"], output)
    assert isinstance(outcome, RejectedOutput)
    assert [(r.code, r.path) for r in outcome.reasons] == [
        (RejectionCode.SCHEMA, "$.steps[0]")
    ]
    assert "secret" not in repr(outcome)


def test_explicit_amount_leaves_an_exact_remainder() -> None:
    snapshot = _sugar_snapshot("Add 1/4 cup sugar.", "Add the rest.")
    output = {
        "warnings": [],
        "steps": [
            _step(
                "s1",
                _item("p1", "1/4 cup sugar", "1/4", "explicit", stated=True),
                state="already_present",
            ),
            _step("s2", _item("p2", "the rest", "0.75", "remainder", after=["p1"])),
        ],
    }
    result = _validated(validate_step_annotations(snapshot, output))
    assert result.failures == ()
    assert [(r.quantity, r.qualifier) for r in result.visible_rows] == [
        ("3/4", "remaining")
    ]
    assert result.portions[1].quantity == Fraction(3, 4)


def test_unknown_after_portion_fails_remainder_dependencies() -> None:
    snapshot = _sugar_snapshot("Add the rest.")
    output = {
        "warnings": [],
        "steps": [_step("s1", _item("p1", "the rest", "1", "remainder", after=["p9"]))],
    }
    result = _validated(validate_step_annotations(snapshot, output))
    assert [f.rule for f in result.failures] == [FailureRule.REMAINDER_DEPENDENCIES]
    assert result.visible_rows == ()


def test_combined_failures_append_both_codes_in_contract_order() -> None:
    snapshot = _sugar_snapshot("Add half the sugar.")
    bad = _item("p1", "not there", "1/3", "fraction", fraction="1/2")
    output = {"warnings": [], "steps": [_step("s1", bad)]}
    result = _validated(validate_step_annotations(snapshot, output))
    assert result.steps[0].warnings == (
        StepWarning.QUANTITY_CONFLICT,
        StepWarning.INVALID_INPUT,
    )
    assert result.steps[0].state is StepState.WITHHELD
    assert result.steps[0].model_state is StepState.ADD


def test_late_conflict_keeps_the_earlier_row_and_records_where_it_failed() -> None:
    snapshot = _sugar_snapshot("Add half the sugar.", "Add the sugar.")
    output = {
        "warnings": [],
        "steps": [
            _step(
                "s1", _item("p1", "half the sugar", "1/2", "fraction", fraction="1/2")
            ),
            _step("s2", _item("p1", "sugar", "1", "total")),
        ],
    }
    result = _validated(validate_step_annotations(snapshot, output))
    assert [r.step_ref for r in result.visible_rows] == ["s1"]
    assert [s.state for s in result.steps] == [StepState.ADD, StepState.WITHHELD]
    assert (result.portions[0].failure, result.portions[0].failed_at_step) == (
        FailureRule.PORTION,
        "s2",
    )


def test_ingredient_without_a_quantity_fails_arithmetic() -> None:
    snapshot = _sugar_snapshot("Add the sugar.", quantity=None)
    output = {
        "warnings": [],
        "steps": [_step("s1", _item("p1", "sugar", "1", "total"))],
    }
    result = _validated(validate_step_annotations(snapshot, output))
    assert [f.rule for f in result.failures] == [FailureRule.ARITHMETIC]


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        b"\xff\xfe\x00",
        "[" * 100_000 + "]" * 100_000,
    ],
    ids=["syntax", "bad-utf8", "deep-nesting"],
)
def test_undecodable_output_is_a_malformed_json_rejection(raw: str | bytes) -> None:
    outcome = validate_step_annotations_json(SNAPSHOTS["01"], raw)
    assert isinstance(outcome, RejectedOutput)
    assert [(r.code, r.path) for r in outcome.reasons] == [
        (RejectionCode.MALFORMED_JSON, "$")
    ]


@pytest.mark.parametrize("output", [[], "text", None, 3])
def test_non_object_output_is_a_schema_rejection(output: object) -> None:
    outcome = validate_step_annotations(SNAPSHOTS["01"], output)
    assert isinstance(outcome, RejectedOutput)
    assert [(r.code, r.path) for r in outcome.reasons] == [(RejectionCode.SCHEMA, "$")]


def test_json_entry_point_matches_the_decoded_entry_point() -> None:
    entry = _valid("07")
    raw = json.dumps(entry["output"])
    assert validate_step_annotations_json(
        SNAPSHOTS["07"], raw
    ) == validate_step_annotations(SNAPSHOTS["07"], entry["output"])


def test_snapshot_must_match_its_schema_and_number_refs_in_order() -> None:
    snapshot = copy.deepcopy(CASES["01"]["snapshot"])
    with pytest.raises(InvalidSnapshotError):
        parse_snapshot({**snapshot, "extra": True})
    snapshot["steps"][0]["ref"] = "s9"
    with pytest.raises(InvalidSnapshotError):
        parse_snapshot(snapshot)
    with pytest.raises(InvalidSnapshotError):
        parse_snapshot([])


@pytest.mark.parametrize(
    ("embedded", "name"),
    [
        (OUTPUT_SCHEMA, "output-quantity.v1.schema.json"),
        (SNAPSHOT_SCHEMA, "snapshot.v1.schema.json"),
    ],
)
def test_embedded_schemas_match_the_contract(
    embedded: dict[str, Any], name: str
) -> None:
    assert embedded == _load(f"schemas/{name}")
