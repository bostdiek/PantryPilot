"""Tests for offline, privacy-safe per-step qualification reports."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from crud.step_annotation_source import fingerprint_source_snapshot
from services.step_annotations.generation import (
    STEP_ANNOTATION_MODEL_CONFIG_VERSION,
    STEP_ANNOTATION_PROMPT_VERSION,
    STEP_ANNOTATION_RESOLVER_VERSION,
    STEP_ANNOTATION_SCHEMA_PROJECTION_VERSION,
    STEP_ANNOTATION_SCHEMA_VERSION,
    BatchGenerationStatus,
    GenerationMetadata,
    GenerationResult,
    GenerationStatus,
    GenerationStepResult,
)
from services.step_annotations.models import (
    CONTRACT_VERSION,
    VALIDATOR_VERSION,
    AmountProvenance,
    EvidenceSpan,
    ReferenceType,
    Reminder,
    ResolvedStep,
    Role,
    StepState,
    ValidatedAnnotations,
    VisibleRow,
    parse_snapshot,
)
from services.step_annotations.qualification import (
    build_qualification_report,
    generation_attempt_record,
    main,
)
from services.step_annotations.validator import validate_step_annotations


def _reference_case(
    case_id: str, *, partial: bool = False, heldout: bool = False
) -> dict[str, Any]:
    text = "Add the ingredient to the saucepan." if heldout else "Add the ingredient."
    steps = [{"ref": "s1", "text": text}]
    expected_steps = [
        {
            "step_ref": "s1",
            "state": "referenced",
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
                    "evidence": [{"quote": "ingredient", "start": 8}],
                }
            ],
            "warnings": [],
        }
    ]
    if partial:
        steps.append({"ref": "s2", "text": "Use the uncertain mixture."})
        expected_steps.append(
            {
                "step_ref": "s2",
                "state": "withheld",
                "items": [],
                "warnings": ["ambiguous_identity"],
            }
        )
    snapshot = {
        "servings": None,
        "ingredients": [
            {
                "ref": "i1",
                "name": "ingredient",
                "quantity": "1.00",
                "unit": "cup",
                "prep": None,
                "optional": False,
                "note": None,
            }
        ],
        "steps": steps,
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            snapshot,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    return {
        "id": case_id,
        "snapshot": snapshot,
        "snapshot_sha256": fingerprint,
        "expected": {
            "steps": expected_steps,
            "visible_rows": [
                {
                    "step_ref": "s1",
                    "ingredient_ref": "i1",
                    "quantity": "1.00",
                    "unit": "cup",
                    "reference_type": "recipe_total_reference",
                }
            ],
        },
        "review": {"status": "owner-reviewed"},
    }


def _reference_data(
    case_ids: list[str], *, partial_ids: set[str] | None = None, dataset: str
) -> dict[str, Any]:
    partial_ids = partial_ids or set()
    is_heldout = dataset == "heldout"
    return {
        "contract": "pantrypilot.step-ingredient-annotations",
        "examples_version": "1.0.0",
        "set": dataset,
        "scope": "owner-approved fixture scope" if is_heldout else None,
        "frozen_before_model_outputs": is_heldout,
        "heldout": {"status": "registered"} if not is_heldout else None,
        "review_summary": {
            "status": "owner-reviewed",
            "statement": "Reviewed source-bound step references.",
        },
        "cases": [
            _reference_case(case_id, partial=case_id in partial_ids, heldout=is_heldout)
            for case_id in case_ids
        ],
    }


def _metadata(case: dict[str, Any], step_ref: str) -> dict[str, Any]:
    return {
        "provider": "openai",
        "requested_model": "gpt-6-luna",
        "provider_model": "gpt-6-luna-2026-12-01",
        "reasoning_setting": "reasoning.effort=medium",
        "contract_version": CONTRACT_VERSION,
        "validator_version": VALIDATOR_VERSION,
        "prompt_version": STEP_ANNOTATION_PROMPT_VERSION,
        "schema_version": STEP_ANNOTATION_SCHEMA_VERSION,
        "schema_projection_version": STEP_ANNOTATION_SCHEMA_PROJECTION_VERSION,
        "resolver_version": STEP_ANNOTATION_RESOLVER_VERSION,
        "model_config_version": STEP_ANNOTATION_MODEL_CONFIG_VERSION,
        "target_step_ref": step_ref,
        "source_fingerprint": fingerprint_source_snapshot(case["snapshot"]),
        "input_tokens": 10,
        "output_tokens": 5,
        "latency_ms": 100,
        "error_classification": None,
    }


def _dispatch(case: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    step_ref = step["step_ref"]
    status = (
        "validated_with_withheld_steps" if step["state"] == "withheld" else "validated"
    )
    rows = [
        row for row in case["expected"]["visible_rows"] if row["step_ref"] == step_ref
    ]
    evidence_checks = [
        {
            "step_ref": step_ref,
            "ingredient_ref": item["ingredient_ref"],
            "matches_reference": True,
        }
        for item in step["items"]
    ]
    return {
        "target_step_ref": step_ref,
        "outcome": status,
        "metadata": _metadata(case, step_ref),
        "visible_rows": copy.deepcopy(rows),
        "step_states": [
            {
                "step_ref": step_ref,
                "state": step["state"],
                "warnings": list(step["warnings"]),
            }
        ],
        "evidence_checks": evidence_checks,
        "rejection_codes": [],
    }


def _batch_outcome(dispatches: list[dict[str, Any]]) -> str:
    success = {"validated", "validated_with_withheld_steps"}
    attempted = [
        dispatch["outcome"]
        for dispatch in dispatches
        if dispatch["outcome"] not in {"skipped_empty", "not_attempted"}
    ]
    if "cancelled" in attempted:
        return "cancelled"
    if not attempted:
        return "no_target_steps"
    if all(outcome in success for outcome in attempted):
        return "complete"
    if any(outcome in success for outcome in attempted):
        return "partial"
    return "failed"


def _attempt(
    case: dict[str, Any], *, dispatch_overrides: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    dispatch_overrides = dispatch_overrides or {}
    dispatches = []
    for expected_step in case["expected"]["steps"]:
        dispatch = _dispatch(case, expected_step)
        if expected_step["step_ref"] in dispatch_overrides:
            dispatch.update(
                copy.deepcopy(dispatch_overrides[expected_step["step_ref"]])
            )
        dispatches.append(dispatch)
    return {"outcome": _batch_outcome(dispatches), "dispatches": dispatches}


def _case_result(case: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return {"case_id": case["id"], "attempts": [_attempt(case, **kwargs)]}


def _run(
    run_id: str,
    partition: str,
    cases: list[dict[str, Any]],
    *,
    repeat: int = 1,
    pricing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "partition": partition,
        "repeat": repeat,
        "provider": "openai",
        "requested_model": "gpt-6-luna",
        "retry_path": "worker_attempt_records",
        "cases": [_case_result(case) for case in cases],
        "pricing": pricing,
    }


def _qualified_inputs() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    partial_ids = {f"dev-{index:02}" for index in range(18, 36)}
    development = _reference_data(
        [f"dev-{index:02}" for index in range(42)],
        partial_ids=partial_ids,
        dataset="dev",
    )
    heldout = _reference_data(
        ["heldout-ordinary", "heldout-partial"],
        partial_ids={"heldout-partial"},
        dataset="heldout",
    )
    runs = [
        _run("dev-1", "development", development["cases"]),
        _run("dev-2", "development", development["cases"], repeat=2),
        _run("heldout-1", "heldout", heldout["cases"]),
    ]
    return development, heldout, runs


def _set_no_reference(case: dict[str, Any]) -> None:
    case["expected"]["steps"][0] = {
        "step_ref": "s1",
        "state": "none",
        "items": [],
        "warnings": [],
    }
    case["expected"]["visible_rows"] = []


@pytest.mark.parametrize(
    ("field", "value", "gate"),
    [
        ("requested_model", "other-model", "inconsistent_run_configuration"),
        ("provider_model", "other-model-version", "inconsistent_run_configuration"),
        ("reasoning_setting", "reasoning.effort=low", "inconsistent_run_configuration"),
        ("validator_version", "1.0.1", "configuration_version_not_current"),
        ("provider_model", None, "configuration_evidence_unavailable"),
    ],
)
def test_qualification_requires_same_current_configuration(
    field: str, value: str | None, gate: str
) -> None:
    development, heldout, runs = _qualified_inputs()
    run = runs[-1]
    if field == "requested_model":
        run[field] = value
    for case in run["cases"]:
        for attempt in case["attempts"]:
            for dispatch in attempt["dispatches"]:
                dispatch["metadata"][field] = value
    report = build_qualification_report(development, runs, heldout)
    assert report["qualification_status"] == "blocked"
    assert gate in report["gates"]


def test_qualification_rejects_mixed_providers_across_partitions() -> None:
    development, heldout, runs = _qualified_inputs()
    run = runs[-1]
    run.update(provider="gemini", requested_model="gemini-model")
    for case in run["cases"]:
        for attempt in case["attempts"]:
            for dispatch in attempt["dispatches"]:
                dispatch["metadata"].update(
                    provider="gemini",
                    requested_model="gemini-model",
                    provider_model="gemini-model-version",
                )
    report = build_qualification_report(development, runs, heldout)
    assert report["qualification_status"] == "blocked"
    assert "inconsistent_run_configuration" in report["gates"]


def test_qualification_rejects_uniformly_obsolete_validator() -> None:
    development, heldout, runs = _qualified_inputs()
    for run in runs:
        for case in run["cases"]:
            for attempt in case["attempts"]:
                for dispatch in attempt["dispatches"]:
                    dispatch["metadata"]["validator_version"] = "1.0.1"
    report = build_qualification_report(development, runs, heldout)
    assert report["qualification_status"] == "blocked"
    assert "configuration_version_not_current" in report["gates"]
    assert report["runs"][0]["configurations"][0]["validator_version"] == "1.0.1"


def test_earlier_validated_wrong_amount_is_not_hidden_by_retry() -> None:
    development, heldout, runs = _qualified_inputs()
    case = runs[0]["cases"][0]
    earlier = copy.deepcopy(case["attempts"][0])
    earlier["dispatches"][0]["visible_rows"][0]["quantity"] = "999"
    case["attempts"].insert(0, earlier)
    report = build_qualification_report(development, runs, heldout)
    assert report["qualification_status"] == "not_qualified"
    assert report["runs"][0]["independent_failures"]["incorrect_expected_amount"] == 1


def test_provider_failure_before_success_does_not_add_numeric_failure() -> None:
    development, heldout, runs = _qualified_inputs()
    case = runs[0]["cases"][0]
    earlier = copy.deepcopy(case["attempts"][0])
    earlier["outcome"] = "failed"
    dispatch = earlier["dispatches"][0]
    dispatch.update(
        outcome="provider_error", visible_rows=[], step_states=[], evidence_checks=[]
    )
    dispatch["metadata"]["provider_model"] = None
    case["attempts"].insert(0, earlier)
    report = build_qualification_report(development, runs, heldout)
    assert report["qualification_status"] == "qualified"
    assert report["runs"][0]["independent_failures"] == {}


def test_report_scores_source_totals_and_keeps_slices_separate() -> None:
    development, heldout, runs = _qualified_inputs()

    report = build_qualification_report(development, runs, heldout)

    assert report["qualification_status"] == "qualified"
    assert report["gates"] == []
    assert report["report_version"] == "5"
    assert (
        report["scoring_definition"]["unsupported_or_mislabeled_rows"]
        == "zero tolerance"
    )
    assert [(run["partition"], run["repeat"]) for run in report["runs"]] == [
        ("development", 1),
        ("development", 2),
        ("heldout", 1),
    ]
    metrics = report["runs"][0]["metrics"]
    assert metrics["eligible_opportunities"] == 42
    assert metrics["correct_opportunities"] == 42
    assert metrics["slices"]["ordinary"]["eligible_opportunities"] == 24
    assert metrics["slices"]["partial"]["eligible_opportunities"] == 18


def test_report_scores_step_amounts_separately_and_rejects_wrong_values() -> None:
    development, heldout, _ = _qualified_inputs()
    case = development["cases"][0]
    text = "Add 1/2 cup ingredient."
    case["snapshot"]["steps"][0]["text"] = text
    case["snapshot_sha256"] = hashlib.sha256(
        json.dumps(
            case["snapshot"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    item = case["expected"]["steps"][0]["items"][0]
    item.update(
        {
            "quantity": "1/2",
            "reference_type": "step_amount",
            "evidence": [{"quote": "ingredient", "start": text.index("ingredient")}],
            "provenance": {
                "basis": "explicit",
                "fraction": None,
                "basis_evidence": [],
                "source_amounts": [
                    {
                        "step_ref": "s1",
                        "basis": "explicit",
                        "quantity": "1/2",
                        "fraction": None,
                        "quote": "1/2 cup ingredient",
                    }
                ],
            },
        }
    )
    row = case["expected"]["visible_rows"][0]
    row.update({"quantity": "1/2", "reference_type": "step_amount"})
    run = _run("dev-1", "development", development["cases"])
    heldout_run = _run("heldout-1", "heldout", heldout["cases"])
    report = build_qualification_report(development, [run, heldout_run], heldout)
    kinds = report["runs"][0]["metrics"]["amount_kinds"]
    assert kinds["step_amount"] == {
        "eligible_opportunities": 1,
        "correct_opportunities": 1,
        "coverage": 1.0,
    }
    assert kinds["recipe_total_reference"]["eligible_opportunities"] == 41

    run["cases"][0]["attempts"][0]["dispatches"][0]["visible_rows"][0]["quantity"] = (
        "3/4"
    )
    failed = build_qualification_report(development, [run, heldout_run], heldout)
    assert failed["qualification_status"] == "not_qualified"
    assert (
        failed["runs"][0]["metrics"]["independent_failures"][
            "incorrect_expected_amount"
        ]
        == 1
    )


def test_each_slice_uses_the_integer_ninety_percent_threshold() -> None:
    development, heldout, _ = _qualified_inputs()
    for case in development["cases"][:14] + development["cases"][18:26]:
        _set_no_reference(case)
    run = _run("dev-1", "development", development["cases"])
    heldout_run = _run("heldout-1", "heldout", heldout["cases"])
    run["cases"][14]["attempts"][0]["dispatches"][0]["visible_rows"] = []
    run["cases"][26]["attempts"][0]["dispatches"][0]["visible_rows"] = []

    report = build_qualification_report(development, [run, heldout_run], heldout)
    metrics = report["runs"][0]["metrics"]
    assert metrics["slices"]["ordinary"]["eligible_opportunities"] == 10
    assert metrics["slices"]["ordinary"]["correct_opportunities"] == 9
    assert metrics["slices"]["ordinary"]["threshold_met"] is True
    assert metrics["slices"]["partial"]["eligible_opportunities"] == 10
    assert metrics["slices"]["partial"]["correct_opportunities"] == 9
    assert metrics["slices"]["partial"]["threshold_met"] is True
    assert report["runs"][0]["status"] == "passed"

    run["cases"][15]["attempts"][0]["dispatches"][0]["visible_rows"] = []
    failed = build_qualification_report(development, [run, heldout_run], heldout)
    assert failed["runs"][0]["metrics"]["slices"]["ordinary"]["threshold_met"] is False
    assert failed["qualification_status"] == "not_qualified"


@pytest.mark.parametrize(
    ("state", "warnings", "outcome"),
    [
        ("none", [], "validated"),
        ("withheld", ["ambiguous_identity"], "validated_with_withheld_steps"),
    ],
)
def test_validated_abstention_counts_as_coverage_miss(
    state: str, warnings: list[str], outcome: str
) -> None:
    development, heldout, _ = _qualified_inputs()
    for case in development["cases"][:14] + development["cases"][18:26]:
        _set_no_reference(case)
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    actual = validate_step_annotations(
        parse_snapshot(development["cases"][14]["snapshot"]),
        {"step_ref": "s1", "items": [], "warnings": warnings},
        target_step_ref="s1",
    )
    assert isinstance(actual, ValidatedAnnotations)
    assert actual.steps[0].state.value == state
    dispatch.update(
        outcome=outcome,
        visible_rows=list(actual.visible_rows),
        evidence_checks=[],
        step_states=[{"step_ref": "s1", "state": state, "warnings": warnings}],
    )
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert (
        report["runs"][0]["metrics"]["slices"]["ordinary"]["correct_opportunities"] == 9
    )
    assert report["runs"][0]["independent_failures"] == {}
    assert report["runs"][0]["status"] == "passed"
    second_dispatch = run["cases"][15]["attempts"][0]["dispatches"][0]
    second_dispatch.update(
        outcome=outcome,
        visible_rows=[],
        evidence_checks=[],
        step_states=[{"step_ref": "s1", "state": state, "warnings": warnings}],
    )
    below_threshold = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert below_threshold["runs"][0]["status"] == "not_qualified"


@pytest.mark.parametrize(
    ("state", "warnings", "outcome"),
    [
        ("none", ["ambiguous_identity"], "validated"),
        ("withheld", [], "validated_with_withheld_steps"),
        ("none", ["missing_quantity"], "validated"),
    ],
)
def test_inconsistent_abstentions_remain_independent_failures(
    state: str, warnings: list[str], outcome: str
) -> None:
    development, heldout, _ = _qualified_inputs()
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    dispatch.update(
        outcome=outcome,
        visible_rows=[],
        evidence_checks=[],
        step_states=[{"step_ref": "s1", "state": state, "warnings": warnings}],
    )
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert report["runs"][0]["independent_failures"]


def test_abstention_may_omit_expected_informational_warning() -> None:
    development, heldout, _ = _qualified_inputs()
    development["cases"][14]["expected"]["steps"][0]["warnings"] = ["inferred_group"]
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    dispatch.update(
        outcome="validated",
        visible_rows=[],
        evidence_checks=[],
        step_states=[{"step_ref": "s1", "state": "none", "warnings": []}],
    )
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert report["runs"][0]["independent_failures"] == {}


def test_withheld_hidden_evidence_mismatch_remains_failure() -> None:
    development, heldout, _ = _qualified_inputs()
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    dispatch.update(
        outcome="validated_with_withheld_steps",
        visible_rows=[],
        evidence_checks=[
            {"step_ref": "s1", "ingredient_ref": "i1", "matches_reference": False}
        ],
        step_states=[
            {"step_ref": "s1", "state": "withheld", "warnings": ["ambiguous_identity"]}
        ],
    )
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert report["runs"][0]["independent_failures"]["evidence_mismatch"] == 1


def test_withheld_unexpected_ingredient_evidence_remains_failure() -> None:
    development, heldout, _ = _qualified_inputs()
    case = development["cases"][14]
    ingredient = copy.deepcopy(case["snapshot"]["ingredients"][0])
    ingredient.update(ref="i2", name="salt")
    case["snapshot"]["ingredients"].append(ingredient)
    case["snapshot_sha256"] = hashlib.sha256(
        json.dumps(
            case["snapshot"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    dispatch.update(
        outcome="validated_with_withheld_steps",
        visible_rows=[],
        evidence_checks=[
            {"step_ref": "s1", "ingredient_ref": "i2", "matches_reference": False}
        ],
        step_states=[
            {"step_ref": "s1", "state": "withheld", "warnings": ["ambiguous_identity"]}
        ],
    )
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert report["runs"][0]["independent_failures"]["evidence_mismatch"] == 1


def test_none_with_retained_reminder_evidence_is_not_a_valid_abstention() -> None:
    development, heldout, _ = _qualified_inputs()
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    dispatch.update(
        outcome="validated",
        visible_rows=[],
        step_states=[{"step_ref": "s1", "state": "none", "warnings": []}],
    )
    assert dispatch["evidence_checks"]
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert report["runs"][0]["independent_failures"]["step_state_mismatch"] >= 1


def test_unexpected_evidence_on_expected_withheld_step_remains_failure() -> None:
    development, heldout, _ = _qualified_inputs()
    case = development["cases"][14]
    _set_no_reference(case)
    case["expected"]["steps"][0].update(
        state="withheld", warnings=["ambiguous_identity"]
    )
    run = _run("dev-1", "development", development["cases"])
    dispatch = run["cases"][14]["attempts"][0]["dispatches"][0]
    dispatch.update(
        outcome="validated_with_withheld_steps",
        visible_rows=[],
        evidence_checks=[
            {"step_ref": "s1", "ingredient_ref": "i1", "matches_reference": False}
        ],
        step_states=[
            {"step_ref": "s1", "state": "withheld", "warnings": ["ambiguous_identity"]}
        ],
    )
    report = build_qualification_report(
        development, [run, _run("heldout-1", "heldout", heldout["cases"])], heldout
    )
    assert report["runs"][0]["independent_failures"]["evidence_mismatch"] == 1


def test_qualification_accepts_persistence_source_fingerprints() -> None:
    development, heldout, runs = _qualified_inputs()
    cases = {case["id"]: case for case in development["cases"] + heldout["cases"]}
    for run in runs:
        for result in run["cases"]:
            fingerprint = fingerprint_source_snapshot(
                cases[result["case_id"]]["snapshot"]
            )
            for attempt in result["attempts"]:
                for dispatch in attempt["dispatches"]:
                    dispatch["metadata"]["source_fingerprint"] = fingerprint
    report = build_qualification_report(development, runs, heldout)
    assert report["qualification_status"] == "qualified"
    assert all(
        "source_mutation" not in run["independent_failures"] for run in report["runs"]
    )


def test_draft_references_block_release_qualification() -> None:
    development, heldout, runs = _qualified_inputs()
    development["review_summary"]["status"] = "draft-ai-authored"
    development["cases"][0]["review"]["status"] = "draft-ai-authored"

    report = build_qualification_report(development, runs, heldout)

    assert report["qualification_status"] == "blocked"
    assert report["development_reference"]["owner_reviewed"] is False
    assert "development_reference_not_fully_owner_reviewed" in report["gates"]
    assert all(run["status"] == "blocked" for run in report["runs"][:2])


def test_development_reference_requires_all_42_reviewed_cases() -> None:
    development, _, _ = _qualified_inputs()
    development["cases"].pop()

    report = build_qualification_report(development, [])

    assert report["development_reference"]["owner_reviewed"] is False
    assert "development_reference_not_fully_owner_reviewed" in report["gates"]


def test_heldout_reference_must_be_reviewed_frozen_registered_and_disjoint() -> None:
    development, heldout, runs = _qualified_inputs()
    heldout["cases"][0]["id"] = development["cases"][0]["id"]
    heldout["frozen_before_model_outputs"] = False
    heldout["review_summary"]["status"] = "draft-ai-authored"
    runs[2]["cases"][0]["case_id"] = development["cases"][0]["id"]

    report = build_qualification_report(development, runs, heldout)

    assert report["qualification_status"] == "blocked"
    assert report["heldout_reference"]["registered_and_owner_reviewed"] is False
    assert "heldout_reference_not_registered_and_owner_reviewed" in report["gates"]


@pytest.mark.parametrize(("dev_index", "heldout_index"), [(0, 0), (18, 1)])
def test_heldout_snapshot_overlap_is_blocked_even_with_distinct_case_ids(
    dev_index: int, heldout_index: int
) -> None:
    development, heldout, _ = _qualified_inputs()
    copied = copy.deepcopy(development["cases"][dev_index])
    copied["id"] = heldout["cases"][heldout_index]["id"]
    heldout["cases"][heldout_index] = copied
    runs = [
        _run("dev-1", "development", development["cases"]),
        _run("heldout-1", "heldout", heldout["cases"]),
    ]

    report = build_qualification_report(development, runs, heldout)

    assert report["qualification_status"] == "blocked"
    assert report["heldout_reference"]["registered_and_owner_reviewed"] is False
    assert "heldout_reference_overlaps_development" in report["gates"]
    serialized = json.dumps(report)
    assert copied["snapshot"]["steps"][0]["text"] not in serialized
    assert copied["snapshot_sha256"] not in serialized


def test_checked_in_draft_and_retired_heldout_examples_cannot_qualify(
    step_annotation_examples_dir: Path,
) -> None:
    development = json.loads(
        (step_annotation_examples_dir / "v1.json").read_text(encoding="utf-8")
    )
    heldout = json.loads(
        (step_annotation_examples_dir / "heldout-v1.json").read_text(encoding="utf-8")
    )

    blocked = build_qualification_report(development, [])

    assert blocked["development_reference"]["case_count"] == 42
    assert blocked["development_reference"]["owner_reviewed"] is False
    assert blocked["qualification_status"] == "blocked"
    with pytest.raises(ValueError, match="retired or exposed"):
        build_qualification_report(development, [], heldout)


def test_reference_requires_expected_results_for_every_snapshot_step() -> None:
    development, heldout, runs = _qualified_inputs()
    development["cases"][0]["expected"]["steps"].pop()
    with pytest.raises(ValueError, match="expected step refs are incomplete"):
        build_qualification_report(development, runs[:1], heldout)


def test_reference_cannot_approve_an_amount_that_requires_conflict_fallback() -> None:
    development, _, _ = _qualified_inputs()
    case = development["cases"][0]
    text = "Add 2 cup ingredient."
    case["snapshot"]["steps"][0]["text"] = text
    case["snapshot_sha256"] = hashlib.sha256(
        json.dumps(
            case["snapshot"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    item = case["expected"]["steps"][0]["items"][0]
    item.update(
        {
            "quantity": "2",
            "reference_type": "step_amount",
            "evidence": [{"quote": "ingredient", "start": text.index("ingredient")}],
            "provenance": {
                "basis": "explicit",
                "fraction": None,
                "basis_evidence": [],
                "source_amounts": [
                    {
                        "step_ref": "s1",
                        "basis": "explicit",
                        "quantity": "2",
                        "fraction": None,
                        "quote": "2 cup ingredient",
                    }
                ],
            },
        }
    )
    case["expected"]["visible_rows"][0].update(
        {"quantity": "2", "reference_type": "step_amount"}
    )
    with pytest.raises(ValueError, match="invalid source-bound provenance"):
        build_qualification_report(development, [])


@pytest.mark.parametrize(
    "alternatives",
    [[], [[]], [[{"quote": "ingredient", "start": 0}]], "ingredient"],
)
def test_reference_rejects_invalid_alternative_evidence(alternatives: Any) -> None:
    development, heldout, runs = _qualified_inputs()
    item = development["cases"][0]["expected"]["steps"][0]["items"][0]
    item["evidence_alternatives"] = alternatives

    with pytest.raises(ValueError, match="evidence"):
        build_qualification_report(development, runs, heldout)


@pytest.mark.parametrize(
    ("field", "value", "failure"),
    [
        ("reference_type", "allocated_amount", "mislabelled_or_allocation_reference"),
        ("quantity", "2", "source_total_mismatch"),
        ("step_ref", "s2", "irrelevant_or_unsupported_step_ingredient_pair"),
        ("ingredient_ref", "unknown", "unsupported_source_id"),
    ],
)
def test_unsupported_or_mislabeled_rows_fail_qualification(
    field: str, value: str, failure: str
) -> None:
    development, heldout, _ = _qualified_inputs()
    run = _run("dev-1", "development", development["cases"])
    heldout_run = _run("heldout-1", "heldout", heldout["cases"])
    row = run["cases"][0]["attempts"][0]["dispatches"][0]["visible_rows"][0]
    row[field] = value

    report = build_qualification_report(development, [run, heldout_run], heldout)

    assert report["runs"][0]["status"] == "not_qualified"
    assert report["runs"][0]["independent_failures"][failure] >= 1


def test_wrong_valid_amount_kind_fails_even_when_quantity_matches() -> None:
    development, heldout, _ = _qualified_inputs()
    run = _run("dev-1", "development", development["cases"])
    heldout_run = _run("heldout-1", "heldout", heldout["cases"])
    row = run["cases"][0]["attempts"][0]["dispatches"][0]["visible_rows"][0]
    row["reference_type"] = "step_amount"
    report = build_qualification_report(development, [run, heldout_run], heldout)
    assert report["runs"][0]["independent_failures"]["incorrect_expected_amount"] == 1
    assert report["runs"][0]["status"] == "not_qualified"


def test_no_numeric_opportunity_still_rejects_an_unexpected_row() -> None:
    development, heldout, _ = _qualified_inputs()
    original_row = copy.deepcopy(development["cases"][0]["expected"]["visible_rows"][0])
    _set_no_reference(development["cases"][0])
    run = _run("dev-1", "development", development["cases"])
    heldout_run = _run("heldout-1", "heldout", heldout["cases"])
    dispatch = run["cases"][0]["attempts"][0]["dispatches"][0]
    dispatch["visible_rows"] = [original_row]
    report = build_qualification_report(development, [run, heldout_run], heldout)
    failures = report["runs"][0]["independent_failures"]
    assert failures["irrelevant_or_unsupported_step_ingredient_pair"] == 1
    assert report["runs"][0]["status"] == "not_qualified"


def test_evidence_mismatch_and_unassessed_use_fail_qualification() -> None:
    development, heldout, _ = _qualified_inputs()
    run = _run("dev-1", "development", development["cases"])
    heldout_run = _run("heldout-1", "heldout", heldout["cases"])
    dispatch = run["cases"][0]["attempts"][0]["dispatches"][0]
    dispatch["evidence_checks"][0]["matches_reference"] = False
    run["cases"][1]["attempts"][0]["dispatches"][0]["evidence_checks"] = []

    report = build_qualification_report(development, [run, heldout_run], heldout)

    failures = report["runs"][0]["independent_failures"]
    assert failures["evidence_mismatch"] == 1
    assert failures["evidence_unassessed"] == 1
    assert report["runs"][0]["status"] == "not_qualified"


def test_cross_dispatch_evidence_cannot_cover_an_unassessed_row() -> None:
    development, heldout, _ = _qualified_inputs()
    case = development["cases"][0]
    case["snapshot"]["steps"].append({"ref": "s2", "text": "Add the ingredient."})
    case["snapshot_sha256"] = hashlib.sha256(
        json.dumps(
            case["snapshot"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    second_step = copy.deepcopy(case["expected"]["steps"][0])
    second_step["step_ref"] = "s2"
    case["expected"]["steps"].append(second_step)
    second_row = copy.deepcopy(case["expected"]["visible_rows"][0])
    second_row["step_ref"] = "s2"
    case["expected"]["visible_rows"].append(second_row)
    run = _run("dev-1", "development", development["cases"])
    first, second = run["cases"][0]["attempts"][0]["dispatches"]
    first["evidence_checks"].extend(second["evidence_checks"])
    second["evidence_checks"] = []

    with pytest.raises(ValueError, match="evidence check target"):
        build_qualification_report(development, [run], heldout)


def test_usage_retries_and_metadata_are_aggregated_per_dispatch() -> None:
    development, heldout, runs = _qualified_inputs()
    run = runs[0]
    first = run["cases"][0]["attempts"][0]
    run["cases"][0]["attempts"].append(copy.deepcopy(first))
    first["dispatches"][0]["metadata"]["input_tokens"] = None
    first["dispatches"][0]["metadata"]["error_classification"] = "raw provider text"
    first["dispatches"][0]["metadata"]["source_fingerprint"] = "mutated-source"
    run["pricing"] = {
        "effective_date": "2026-12-23",
        "source": "provider public pricing",
        "input_usd_per_million_tokens": "0.10",
        "output_usd_per_million_tokens": "0.50",
    }

    report = build_qualification_report(development, [run, runs[2]], heldout)

    operational = report["runs"][0]["operational"]
    assert operational["provider_attempts"] == 61
    assert operational["retry_attempts"] == 1
    assert operational["retry_rate_numerator"] == 1
    assert operational["retry_rate_denominator"] == 60
    assert operational["input_usage_unknown_attempts"] == 1
    assert operational["cost_estimate_usd"] is None
    assert operational["cost_status"] == "usage_incomplete"
    assert operational["safe_error_classifications"] == {"other": 1}
    assert report["runs"][0]["independent_failures"]["source_mutation"] == 1
    assert "raw provider text" not in str(report)


def test_generation_attempt_record_omits_recipe_quotes_and_classifies_safely() -> None:
    quote = "private recipe wording"
    annotations = ValidatedAnnotations(
        contract_version="1.0.0",
        target_step_ref="s1",
        steps=(
            ResolvedStep(
                step_ref="s1",
                state=StepState.REFERENCED,
                warnings=(),
                reminders=(
                    Reminder(
                        ingredient_ref="i1",
                        role=Role.USE,
                        evidence=(EvidenceSpan(quote=quote, start=0),),
                        provenance=AmountProvenance("total", None, (), ()),
                    ),
                ),
            ),
        ),
        visible_rows=(
            VisibleRow(
                step_ref="s1",
                ingredient_ref="i1",
                quantity="1.00",
                unit="cup",
                reference_type=ReferenceType.RECIPE_TOTAL,
            ),
        ),
    )
    metadata = GenerationMetadata(
        provider="openai",
        requested_model="gpt-6-luna",
        provider_model="gpt-6-luna-2026-12-01",
        reasoning_setting="reasoning.effort=medium",
        contract_version="1.0.0",
        validator_version="2.0.0",
        prompt_version="2.0.0",
        schema_version="output-quantity.v1",
        schema_projection_version="1",
        resolver_version="recipe-total-reference.v1",
        model_config_version="1",
        target_step_ref="s1",
        source_fingerprint="fingerprint",
        input_tokens=10,
        output_tokens=5,
        latency_ms=100,
        error_classification="raw provider error text",
    )
    result = GenerationResult(
        status=BatchGenerationStatus.COMPLETE,
        steps=(
            GenerationStepResult(
                target_step_ref="s1",
                status=GenerationStatus.VALIDATED,
                annotations=annotations,
                metadata=metadata,
            ),
        ),
        visible_rows=annotations.visible_rows,
    )
    expected: dict[str, Any] = {
        "steps": [
            {
                "step_ref": "s1",
                "items": [
                    {
                        "ingredient_ref": "i1",
                        "role": "use",
                        "evidence": [{"quote": quote, "start": 0}],
                        "provenance": {
                            "basis": "total",
                            "fraction": None,
                            "basis_evidence": [],
                            "source_amounts": [],
                        },
                    }
                ],
            }
        ]
    }

    record = generation_attempt_record(result, expected=expected)

    assert quote not in str(record)
    dispatch = record["dispatches"][0]
    assert dispatch["metadata"]["error_classification"] == "other"
    assert dispatch["evidence_checks"] == [
        {"step_ref": "s1", "ingredient_ref": "i1", "matches_reference": True}
    ]
    assert dispatch["visible_rows"][0]["quantity"] == "1.00"

    item = expected["steps"][0]["items"][0]
    item["evidence"] = [{"quote": "private", "start": 0}]
    assert not generation_attempt_record(result, expected=expected)["dispatches"][0][
        "evidence_checks"
    ][0]["matches_reference"]

    item["evidence_alternatives"] = [[{"quote": quote, "start": 0}]]
    alternative_record = generation_attempt_record(result, expected=expected)
    assert alternative_record["dispatches"][0]["evidence_checks"][0][
        "matches_reference"
    ]
    assert quote not in str(alternative_record)

    item["provenance"]["basis"] = "explicit"
    assert not generation_attempt_record(result, expected=expected)["dispatches"][0][
        "evidence_checks"
    ][0]["matches_reference"]

    item["role"] = "prepare"
    assert not generation_attempt_record(result, expected=expected)["dispatches"][0][
        "evidence_checks"
    ][0]["matches_reference"]


def test_generation_attempt_checks_reviewed_cross_step_provenance(
    step_annotation_examples_dir: Path,
) -> None:
    cases = json.loads((step_annotation_examples_dir / "v1.json").read_text())["cases"]
    outputs = json.loads(
        (step_annotation_examples_dir / "v1-outputs.json").read_text()
    )["valid"]
    case = next(case for case in cases if case["id"] == "14")
    output = next(
        entry["output"]
        for entry in outputs
        if entry["case"] == "14" and entry["step_ref"] == "s2"
    )
    annotations = validate_step_annotations(
        parse_snapshot(case["snapshot"]), output, target_step_ref="s2"
    )
    assert isinstance(annotations, ValidatedAnnotations)
    result = GenerationResult(
        status=BatchGenerationStatus.COMPLETE,
        steps=(
            GenerationStepResult(
                target_step_ref="s2",
                status=GenerationStatus.VALIDATED,
                annotations=annotations,
                metadata=None,
            ),
        ),
        visible_rows=annotations.visible_rows,
    )
    expected = copy.deepcopy(case["expected"])
    correct = generation_attempt_record(result, expected=expected)
    assert correct["dispatches"][0]["evidence_checks"][0]["matches_reference"]

    step = next(step for step in expected["steps"] if step["step_ref"] == "s2")
    step["items"][0]["provenance"]["source_amounts"][0]["quote"] = "1/4 cup"
    mismatch = generation_attempt_record(result, expected=expected)
    assert not mismatch["dispatches"][0]["evidence_checks"][0]["matches_reference"]
    assert "1/4 cup sugar" not in str(mismatch)


def test_cli_builds_an_offline_json_report(tmp_path: Path) -> None:
    development, heldout, runs = _qualified_inputs()
    development_path = tmp_path / "development.json"
    heldout_path = tmp_path / "heldout.json"
    runs_path = tmp_path / "runs.json"
    output_path = tmp_path / "report.json"
    development_path.write_text(json.dumps(development), encoding="utf-8")
    heldout_path.write_text(json.dumps(heldout), encoding="utf-8")
    runs_path.write_text(json.dumps({"runs": runs}), encoding="utf-8")

    exit_code = main(
        [
            "--development-reference",
            str(development_path),
            "--heldout-reference",
            str(heldout_path),
            "--runs",
            str(runs_path),
            "--output",
            str(output_path),
        ]
    )

    assert exit_code == 0
    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["execution_mode"] == "offline_report"
    assert report["qualification_status"] == "qualified"
