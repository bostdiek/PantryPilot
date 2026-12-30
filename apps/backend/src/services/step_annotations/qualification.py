"""Offline qualification reporting for sanitized per-step generation records."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict, fields
from datetime import date
from decimal import Decimal, InvalidOperation
from math import ceil
from pathlib import Path
from typing import Any

from crud.step_annotation_source import fingerprint_source_snapshot
from services.step_annotations.generation import (
    STEP_ANNOTATION_MODEL_CONFIG_VERSION,
    STEP_ANNOTATION_PROMPT_VERSION,
    STEP_ANNOTATION_RESOLVER_VERSION,
    STEP_ANNOTATION_SCHEMA_PROJECTION_VERSION,
    STEP_ANNOTATION_SCHEMA_VERSION,
    GenerationMetadata,
    GenerationResult,
)
from services.step_annotations.models import (
    CONTRACT_VERSION,
    VALIDATOR_VERSION,
    WITHHOLDING_WARNINGS,
    AmountProvenance,
    ReferenceType,
    RejectedOutput,
    RejectionCode,
    Role,
    Snapshot,
    StepState,
    StepWarning,
    ValidatedAnnotations,
    parse_amount,
    parse_snapshot,
)
from services.step_annotations.validator import validate_step_annotations


_METADATA_FIELDS = {field.name for field in fields(GenerationMetadata)}
_CONFIGURATION_FIELDS = (
    "provider",
    "requested_model",
    "reasoning_setting",
    "contract_version",
    "validator_version",
    "prompt_version",
    "schema_version",
    "schema_projection_version",
    "resolver_version",
    "model_config_version",
)
_CURRENT_VERSIONS = {
    "contract_version": CONTRACT_VERSION,
    "validator_version": VALIDATOR_VERSION,
    "prompt_version": STEP_ANNOTATION_PROMPT_VERSION,
    "schema_version": STEP_ANNOTATION_SCHEMA_VERSION,
    "schema_projection_version": STEP_ANNOTATION_SCHEMA_PROJECTION_VERSION,
    "resolver_version": STEP_ANNOTATION_RESOLVER_VERSION,
    "model_config_version": STEP_ANNOTATION_MODEL_CONFIG_VERSION,
}
_VALIDATED_OUTCOMES = {"validated", "validated_with_withheld_steps"}
_ALLOWED_DISPATCH_OUTCOMES = _VALIDATED_OUTCOMES | {
    "malformed_output",
    "validation_rejected",
    "refused",
    "incomplete",
    "provider_error",
    "cancelled",
    "skipped_empty",
    "not_attempted",
}
_ALLOWED_BATCH_OUTCOMES = {
    "complete",
    "partial",
    "failed",
    "cancelled",
    "no_target_steps",
}
_SAFE_ERROR_CLASSIFICATIONS = {
    "cancelled",
    "incomplete_response",
    "provider_api_error",
    "provider_auth_error",
    "provider_refusal",
    "provider_response_not_completed",
    "transient_network_error",
    "transient_service_error",
    "transient_database_error",
}
_ROW_FIELDS = {
    "step_ref",
    "ingredient_ref",
    "quantity",
    "unit",
    "reference_type",
}
_ROW_ID_FIELDS = ("step_ref", "ingredient_ref")
_STEP_STATES = {state.value for state in StepState}
_STEP_WARNINGS = {warning.value for warning in StepWarning}
_ROLES = {role.value for role in Role}
_REJECTION_CODES = {code.value for code in RejectionCode}
_REFERENCE_TYPES = {reference.value for reference in ReferenceType}
_DISPATCH_FIELDS = {
    "target_step_ref",
    "outcome",
    "metadata",
    "visible_rows",
    "step_states",
    "evidence_checks",
    "rejection_codes",
}


def generation_attempt_record(
    result: GenerationResult, *, expected: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Serialize per-step outcomes and boolean evidence checks, never recipe quotes."""
    expected_steps = _expected_steps_by_ref(expected) if expected is not None else {}
    dispatches: list[dict[str, Any]] = []
    for step_result in result.steps:
        annotations = step_result.annotations
        visible_rows: list[dict[str, Any]] = []
        step_states: list[dict[str, Any]] = []
        evidence_checks: list[dict[str, Any]] = []
        rejection_codes: list[str] = []
        if isinstance(annotations, ValidatedAnnotations):
            visible_rows = [asdict(row) for row in annotations.visible_rows]
            step_states = [
                {
                    "step_ref": step.step_ref,
                    "state": step.state.value,
                    "warnings": [warning.value for warning in step.warnings],
                }
                for step in annotations.steps
            ]
            expected_step = expected_steps.get(step_result.target_step_ref)
            if expected_step is not None:
                evidence_checks = _evidence_checks(annotations, expected_step)
        elif isinstance(annotations, RejectedOutput):
            rejection_codes = [reason.code.value for reason in annotations.reasons]
        metadata = (
            None if step_result.metadata is None else asdict(step_result.metadata)
        )
        if metadata is not None and metadata["error_classification"] not in (
            _SAFE_ERROR_CLASSIFICATIONS | {None}
        ):
            metadata["error_classification"] = "other"
        dispatches.append(
            {
                "target_step_ref": step_result.target_step_ref,
                "outcome": step_result.status.value,
                "metadata": metadata,
                "visible_rows": visible_rows,
                "step_states": step_states,
                "evidence_checks": evidence_checks,
                "rejection_codes": rejection_codes,
            }
        )
    return {"outcome": result.status.value, "dispatches": dispatches}


def _expected_steps_by_ref(expected: dict[str, Any]) -> dict[str, dict[str, Any]]:
    steps = expected.get("steps")
    if not isinstance(steps, list):
        raise ValueError("expected result must contain a steps list")
    indexed: dict[str, dict[str, Any]] = {}
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("step_ref"), str):
            raise ValueError("expected result contains an invalid step")
        if step["step_ref"] in indexed:
            raise ValueError("expected result contains duplicate step refs")
        indexed[step["step_ref"]] = step
    return indexed


def _evidence_checks(
    annotations: ValidatedAnnotations, expected_step: dict[str, Any]
) -> list[dict[str, Any]]:
    expected_checks = _expected_evidence_by_ingredient(
        annotations.target_step_ref, expected_step.get("items")
    )
    actual_checks = _actual_evidence_by_ingredient(annotations)
    return [
        {
            "step_ref": key[0],
            "ingredient_ref": key[1],
            "matches_reference": len(actual_checks[key]) == 1
            and actual_checks[key][0] in expected_checks.get(key, set()),
        }
        for key in sorted(actual_checks)
    ]


def _expected_evidence_by_ingredient(
    step_ref: str, items: Any
) -> dict[tuple[str, str], set[tuple[Any, ...]]]:
    if not isinstance(items, list):
        raise ValueError("expected step must contain an items list")
    checks: dict[tuple[str, str], set[tuple[Any, ...]]] = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(
            item.get("ingredient_ref"), str
        ):
            raise ValueError("expected step contains an invalid item")
        alternatives = item.get("evidence_alternatives", [])
        if not isinstance(alternatives, list):
            raise ValueError("expected item has invalid evidence alternatives")
        role = item.get("role")
        if not isinstance(role, str):
            raise ValueError("expected item has an invalid role")
        key = (step_ref, item["ingredient_ref"])
        if key in checks:
            raise ValueError("expected step contains duplicate ingredient refs")
        checks[key] = set()
        for evidence in [item.get("evidence"), *alternatives]:
            checks[key].add(
                (
                    role,
                    _evidence_signature(evidence),
                    _expected_provenance_signature(item["provenance"]),
                )
            )
    return checks


def _expected_provenance_signature(provenance: dict[str, Any]) -> tuple[Any, ...]:
    return (
        provenance["basis"],
        _normalized_optional_amount(provenance["fraction"]),
        tuple(
            sorted(
                (entry["step_ref"], entry["quote"])
                for entry in provenance["basis_evidence"]
            )
        ),
        tuple(
            sorted(
                (
                    source["step_ref"],
                    source["basis"],
                    str(parse_amount(source["quantity"])),
                    _normalized_optional_amount(source["fraction"]),
                    source["quote"],
                )
                for source in provenance["source_amounts"]
            )
        ),
    )


def _normalized_optional_amount(value: str | None) -> str:
    return "" if value is None else str(parse_amount(value))


def _actual_provenance_signature(provenance: AmountProvenance) -> tuple[Any, ...]:
    return (
        provenance.basis,
        _normalized_optional_amount(provenance.fraction),
        tuple(
            sorted(
                (entry.step_ref, entry.span.quote)
                for entry in provenance.basis_evidence
            )
        ),
        tuple(
            sorted(
                (
                    source.evidence.step_ref,
                    source.basis,
                    str(parse_amount(source.quantity)),
                    _normalized_optional_amount(source.fraction),
                    source.evidence.span.quote,
                )
                for source in provenance.source_amounts
            )
        ),
    )


def _evidence_signature(evidence: Any) -> tuple[tuple[str, int], ...]:
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("expected item must contain a nonempty evidence list")
    signatures: list[tuple[str, int]] = []
    for span in evidence:
        if (
            not isinstance(span, dict)
            or not isinstance(span.get("quote"), str)
            or not isinstance(span.get("start"), int)
            or isinstance(span["start"], bool)
        ):
            raise ValueError("expected item contains an invalid evidence span")
        signatures.append((span["quote"], span["start"]))
    return tuple(sorted(signatures))


def _actual_evidence_by_ingredient(
    annotations: ValidatedAnnotations,
) -> dict[tuple[str, str], list[tuple[Any, ...]]]:
    checks: dict[tuple[str, str], list[tuple[Any, ...]]] = {}
    for step in annotations.steps:
        for reminder in step.reminders:
            key = (step.step_ref, reminder.ingredient_ref)
            checks.setdefault(key, []).append(
                (
                    reminder.role.value,
                    tuple(
                        sorted((span.quote, span.start) for span in reminder.evidence)
                    ),
                    _actual_provenance_signature(reminder.provenance),
                )
            )
    return checks


def build_qualification_report(
    development_reference: dict[str, Any],
    runs: list[dict[str, Any]],
    heldout_reference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate offline run records; this function never calls a provider."""
    development_cases = _reference_cases(development_reference, expected_set="dev")
    heldout_cases = (
        {}
        if heldout_reference is None
        else _reference_cases(heldout_reference, expected_set="heldout")
    )
    snapshots_overlap = bool(
        {case["snapshot_sha256"] for case in development_cases.values()}
        & {case["snapshot_sha256"] for case in heldout_cases.values()}
    )
    development_approved, heldout_registered = _reference_approval(
        development_reference,
        development_cases,
        heldout_reference,
        heldout_cases,
        snapshots_overlap=snapshots_overlap,
    )
    gates = _qualification_gates(development_approved, heldout_registered, runs)
    if snapshots_overlap:
        gates.append("heldout_reference_overlaps_development")
    run_reports = _build_run_reports(
        runs,
        development_cases,
        heldout_cases,
        development_approved,
        heldout_registered,
    )
    gates.extend(_configuration_gates(run_reports))
    reported_partitions = {run["partition"] for run in run_reports}
    gates.extend(
        f"missing_{partition}_run"
        for partition in {"development", "heldout"} - reported_partitions
    )
    return {
        "report_version": "5",
        "execution_mode": "offline_report",
        "qualification_status": _qualification_status(gates, run_reports),
        "gates": gates,
        "scoring_definition": {
            "eligible_opportunity": (
                "One owner-reviewed target-step/ingredient pair with an expected "
                "numeric step amount or recipe-total reference."
            ),
            "correct_opportunity": (
                "Exactly one matching reviewed amount and kind, expected "
                "target-step state, and matching evidence check."
            ),
            "coverage_threshold": (
                "At least 90 percent overall and separately for ordinary and "
                "partial cases."
            ),
            "unsupported_or_mislabeled_rows": "zero tolerance",
        },
        "development_reference": {
            "case_count": len(development_cases),
            "owner_reviewed": development_approved,
        },
        "heldout_reference": {
            "case_count": len(heldout_cases),
            "registered_and_owner_reviewed": heldout_registered,
        },
        "runs": run_reports,
    }


def _qualification_gates(
    development_approved: bool,
    heldout_registered: bool,
    runs: list[dict[str, Any]],
) -> list[str]:
    gates = []
    if not development_approved:
        gates.append("development_reference_not_fully_owner_reviewed")
    if not heldout_registered:
        gates.append("heldout_reference_not_registered_and_owner_reviewed")
    if not runs:
        gates.append("no_run_records")
    return gates


def _configuration_gates(runs: list[dict[str, Any]]) -> list[str]:
    if not runs:
        return []
    configurations = {
        tuple(config[field] for field in _CONFIGURATION_FIELDS)
        for run in runs
        for config in run["configurations"]
    }
    provider_models = {model for run in runs for model in run["provider_models"]}
    gates = []
    if (
        not configurations
        or not provider_models
        or any(run["provider_model_unavailable"] for run in runs)
    ):
        gates.append("configuration_evidence_unavailable")
    if len(configurations) > 1 or len(provider_models) > 1:
        gates.append("inconsistent_run_configuration")
    if any(
        any(config[field] != expected for field, expected in _CURRENT_VERSIONS.items())
        for run in runs
        for config in run["configurations"]
    ):
        gates.append("configuration_version_not_current")
    return gates


def _build_run_reports(
    runs: list[dict[str, Any]],
    development_cases: dict[str, dict[str, Any]],
    heldout_cases: dict[str, dict[str, Any]],
    development_approved: bool,
    heldout_registered: bool,
) -> list[dict[str, Any]]:
    run_ids: set[str] = set()
    reports = []
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("each run must be an object")
        run_id = run.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip() or run_id in run_ids:
            raise ValueError("run_id values must be unique non-empty strings")
        run_ids.add(run_id)
        partition = run.get("partition")
        if not isinstance(partition, str) or partition not in {
            "development",
            "heldout",
        }:
            raise ValueError("run partition must be 'development' or 'heldout'")
        reference_cases, approved = (
            (development_cases, development_approved)
            if partition == "development"
            else (heldout_cases, heldout_registered)
        )
        if not reference_cases:
            reports.append(_blocked_run_without_reference(run, partition))
            continue
        reports.append(_report_run(run, reference_cases, approved=approved))
    return reports


def _blocked_run_without_reference(
    run: dict[str, Any], partition: str
) -> dict[str, Any]:
    run_id = run.get("run_id")
    repeat = run.get("repeat")
    provider = run.get("provider")
    requested_model = run.get("requested_model")
    if (
        not isinstance(run_id, str)
        or not run_id.strip()
        or not isinstance(repeat, int)
        or isinstance(repeat, bool)
        or repeat < 1
        or not isinstance(provider, str)
        or not isinstance(requested_model, str)
    ):
        raise ValueError("blocked run is missing its safe run identity fields")
    return {
        "run_id": run_id,
        "partition": partition,
        "repeat": repeat,
        "provider": provider,
        "requested_model": requested_model,
        "configurations": [],
        "provider_models": [],
        "provider_model_unavailable": True,
        "status": "blocked",
        "gates": ["partition_reference_unavailable"],
        "metrics": None,
        "independent_failures": {},
        "operational": {},
        "cases": [],
    }


def _qualification_status(gates: list[str], runs: list[dict[str, Any]]) -> str:
    if gates:
        return "blocked"
    if all(run["status"] == "passed" for run in runs):
        return "qualified"
    return "not_qualified"


def _reference_cases(
    reference: dict[str, Any], *, expected_set: str
) -> dict[str, dict[str, Any]]:
    _validate_reference_header(reference, expected_set)
    cases = reference.get("cases")
    if not isinstance(cases, list):
        raise ValueError(f"reference must contain a {expected_set!r} case set")
    indexed: dict[str, dict[str, Any]] = {}
    for case in cases:
        _validate_reference_case(case, indexed)
    return indexed


def _validate_reference_header(reference: dict[str, Any], expected_set: str) -> None:
    if expected_set == "heldout" and (
        reference.get("set") == "retired_exposed"
        or reference.get("status") == "exposed_not_reusable"
    ):
        raise ValueError("retired or exposed data cannot be a held-out reference")
    if (
        reference.get("contract") != "pantrypilot.step-ingredient-annotations"
        or reference.get("examples_version") != "1.0.0"
        or reference.get("set") != expected_set
    ):
        raise ValueError(f"reference must contain a {expected_set!r} case set")


def _validate_reference_case(case: Any, indexed: dict[str, dict[str, Any]]) -> None:
    if not isinstance(case, dict) or not isinstance(case.get("id"), str):
        raise ValueError("reference contains a case without a string id")
    case_id = case["id"]
    if not case_id.strip() or case_id in indexed:
        raise ValueError(f"reference contains duplicate or empty case id {case_id!r}")
    snapshot = case.get("snapshot")
    fingerprint = case.get("snapshot_sha256")
    expected = case.get("expected")
    if not isinstance(snapshot, dict) or not isinstance(fingerprint, str):
        raise ValueError(f"case {case_id!r} has no source snapshot fingerprint")
    if not isinstance(expected, dict):
        raise ValueError(f"case {case_id!r} has no expected result")
    parsed_snapshot = parse_snapshot(snapshot)
    canonical_snapshot = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    if hashlib.sha256(canonical_snapshot.encode()).hexdigest() != fingerprint:
        raise ValueError(f"case {case_id!r} source fingerprint does not match")
    expected_by_step = _validate_expected_steps(
        case_id, snapshot, expected.get("steps")
    )
    _validate_expected_provenance(case_id, parsed_snapshot, expected_by_step)
    expected_rows = expected.get("visible_rows")
    if not isinstance(expected_rows, list):
        raise ValueError(f"case {case_id!r} expected result has no visible_rows list")
    derived_rows = _derive_expected_rows(snapshot, expected_by_step)
    if _row_multiset(expected_rows) != _row_multiset(derived_rows):
        raise ValueError(f"case {case_id!r} visible rows do not match its step items")
    if len(parsed_snapshot.steps) != len(expected_by_step):
        raise ValueError(f"case {case_id!r} expected step refs are incomplete")
    indexed[case_id] = case


def _validate_expected_provenance(
    case_id: str, snapshot: Snapshot, expected_by_step: dict[str, dict[str, Any]]
) -> None:
    for step_ref, step in expected_by_step.items():
        items = []
        for item in step["items"]:
            model_item = {
                key: value
                for key, value in item.items()
                if key != "evidence_alternatives"
            }
            model_item["evidence"] = [
                {"quote": span["quote"]} for span in item["evidence"]
            ]
            items.append(model_item)
        outcome = validate_step_annotations(
            snapshot,
            {"step_ref": step_ref, "items": items, "warnings": step["warnings"]},
            target_step_ref=step_ref,
        )
        if not isinstance(outcome, ValidatedAnnotations) or any(
            reminder.fallback_reason is not None
            for resolved_step in outcome.steps
            for reminder in resolved_step.reminders
        ):
            raise ValueError(f"case {case_id!r} has invalid source-bound provenance")


def _validate_expected_steps(
    case_id: str, snapshot: dict[str, Any], expected_steps: Any
) -> dict[str, dict[str, Any]]:
    if not isinstance(expected_steps, list):
        raise ValueError(f"case {case_id!r} expected result has invalid steps")
    snapshot_steps = {step["ref"]: step for step in snapshot["steps"]}
    source_ingredients = {item["ref"]: item for item in snapshot["ingredients"]}
    indexed: dict[str, dict[str, Any]] = {}
    for step in expected_steps:
        step_ref, validated_step = _validate_expected_step(
            case_id, step, snapshot_steps, source_ingredients
        )
        if step_ref in indexed:
            raise ValueError(f"case {case_id!r} expected step refs are duplicated")
        indexed[step_ref] = validated_step
    if set(indexed) != set(snapshot_steps):
        raise ValueError(f"case {case_id!r} expected step refs are incomplete")
    return indexed


def _validate_expected_step(
    case_id: str,
    step: Any,
    snapshot_steps: dict[str, dict[str, Any]],
    source_ingredients: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    if not isinstance(step, dict) or not isinstance(step.get("step_ref"), str):
        raise ValueError(f"case {case_id!r} expected step refs are invalid")
    step_ref = step["step_ref"]
    if step_ref not in snapshot_steps:
        raise ValueError(f"case {case_id!r} expected step ref is unknown")
    state, items, warnings = (
        step.get("state"),
        step.get("items"),
        step.get("warnings"),
    )
    if not isinstance(state, str) or state not in _STEP_STATES:
        raise ValueError(f"case {case_id!r} has an invalid expected step state")
    _validate_expected_warnings(case_id, state, warnings)
    if not isinstance(items, list):
        raise ValueError(f"case {case_id!r} expected step items are invalid")
    _validate_expected_items(
        case_id, step_ref, items, snapshot_steps, source_ingredients
    )
    if state == StepState.REFERENCED.value and not items:
        raise ValueError(f"case {case_id!r} referenced step has no expected items")
    if state == StepState.NONE.value and items:
        raise ValueError(f"case {case_id!r} empty step has expected items")
    return step_ref, step


def _validate_expected_warnings(case_id: str, state: Any, warnings: Any) -> None:
    if not isinstance(warnings, list):
        raise ValueError(f"case {case_id!r} expected step warnings are invalid")
    if any(
        not isinstance(warning, str) or warning not in _STEP_WARNINGS
        for warning in warnings
    ):
        raise ValueError(f"case {case_id!r} expected step warnings are invalid")
    if len(set(warnings)) != len(warnings):
        raise ValueError(f"case {case_id!r} expected step has duplicate warnings")
    withholding_warnings = {"ambiguous_identity", "invalid_input"}
    if (state == StepState.WITHHELD.value) != bool(
        withholding_warnings.intersection(warnings)
    ):
        raise ValueError(
            f"case {case_id!r} expected step state conflicts with warnings"
        )


def _validate_expected_items(
    case_id: str,
    step_ref: str,
    items: list[Any],
    snapshot_steps: dict[str, dict[str, Any]],
    source_ingredients: dict[str, dict[str, Any]],
) -> None:
    seen_ingredients: set[str] = set()
    for item in items:
        _validate_expected_item(
            case_id,
            item,
            source_ingredients,
            snapshot_steps[step_ref]["text"],
            seen_ingredients,
        )


def _validate_expected_item(
    case_id: str,
    item: Any,
    source_ingredients: dict[str, dict[str, Any]],
    step_text: str,
    seen_ingredients: set[str],
) -> None:
    fields_expected = {
        "ingredient_ref",
        "quantity",
        "unit",
        "reference_type",
        "role",
        "provenance",
        "evidence",
    }
    if not isinstance(item, dict) or not (
        set(item) == fields_expected
        or set(item) == fields_expected | {"evidence_alternatives"}
    ):
        raise ValueError(f"case {case_id!r} has an invalid expected item")
    ref = item["ingredient_ref"]
    source = source_ingredients.get(ref) if isinstance(ref, str) else None
    if source is None or ref in seen_ingredients:
        raise ValueError(
            f"case {case_id!r} expected item has an unknown or duplicate ref"
        )
    seen_ingredients.add(ref)
    _validate_expected_item_source(case_id, item, source)
    if not isinstance(item["role"], str) or item["role"] not in _ROLES:
        raise ValueError(f"case {case_id!r} expected item has an invalid role")
    _validate_expected_evidence(case_id, item["evidence"], step_text)
    alternatives = item.get("evidence_alternatives", [])
    if not isinstance(alternatives, list) or (
        not alternatives and "evidence_alternatives" in item
    ):
        raise ValueError(f"case {case_id!r} has invalid evidence alternatives")
    for alternative in alternatives:
        _validate_expected_evidence(case_id, alternative, step_text)


def _validate_expected_item_source(
    case_id: str, item: dict[str, Any], source: dict[str, Any]
) -> None:
    quantity = item["quantity"]
    try:
        amount_matches = isinstance(quantity, str) and parse_amount(quantity) >= 0
        if item["reference_type"] == ReferenceType.RECIPE_TOTAL.value:
            amount_matches = (
                amount_matches
                and source["quantity"] is not None
                and parse_amount(quantity) == parse_amount(source["quantity"])
            )
    except (ValueError, ZeroDivisionError):
        amount_matches = False
    if not amount_matches:
        raise ValueError(f"case {case_id!r} expected item has an unsupported amount")
    if item["unit"] != source["unit"]:
        raise ValueError(f"case {case_id!r} expected item has an unsupported unit")
    if item["reference_type"] not in _REFERENCE_TYPES:
        raise ValueError(f"case {case_id!r} expected item has an invalid amount kind")


def _validate_expected_evidence(case_id: str, evidence: Any, step_text: str) -> None:
    if not isinstance(evidence, list) or not evidence:
        raise ValueError(f"case {case_id!r} expected item has no evidence")
    for span in evidence:
        if (
            not isinstance(span, dict)
            or set(span) != {"quote", "start"}
            or not isinstance(span["quote"], str)
            or not span["quote"]
            or not isinstance(span["start"], int)
            or isinstance(span["start"], bool)
            or span["start"] < 0
            or step_text[span["start"] : span["start"] + len(span["quote"])]
            != span["quote"]
        ):
            raise ValueError(f"case {case_id!r} expected item has invalid evidence")


def _derive_expected_rows(
    snapshot: dict[str, Any], expected_steps: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    ingredients = {item["ref"]: item for item in snapshot["ingredients"]}
    rows: list[dict[str, Any]] = []
    for step_ref, step in expected_steps.items():
        if step["state"] != StepState.REFERENCED.value:
            continue
        rows.extend(
            {
                "step_ref": step_ref,
                "ingredient_ref": item["ingredient_ref"],
                "quantity": (
                    ingredients[item["ingredient_ref"]]["quantity"]
                    if item["reference_type"] == ReferenceType.RECIPE_TOTAL.value
                    else str(parse_amount(item["quantity"]))
                ),
                "unit": item["unit"],
                "reference_type": item["reference_type"],
            }
            for item in step["items"]
        )
    return rows


def _row_multiset(rows: list[Any]) -> Counter[tuple[Any, ...]]:
    return Counter(_row_signature(row) for row in rows)


def _all_owner_reviewed(cases: dict[str, dict[str, Any]]) -> bool:
    return bool(cases) and all(_is_owner_reviewed(case) for case in cases.values())


def _is_owner_reviewed(case: dict[str, Any]) -> bool:
    review = case.get("review")
    return isinstance(review, dict) and review.get("status") == "owner-reviewed"


def _reference_approval(
    development_reference: dict[str, Any],
    development_cases: dict[str, dict[str, Any]],
    heldout_reference: dict[str, Any] | None,
    heldout_cases: dict[str, dict[str, Any]],
    *,
    snapshots_overlap: bool,
) -> tuple[bool, bool]:
    development_approved = (
        len(development_cases) == 42
        and isinstance(development_reference.get("review_summary"), dict)
        and development_reference["review_summary"].get("status") == "owner-reviewed"
        and _all_owner_reviewed(development_cases)
    )
    heldout_review = (
        None if heldout_reference is None else heldout_reference.get("review_summary")
    )
    heldout_scope = (
        None if heldout_reference is None else heldout_reference.get("scope")
    )
    registration = development_reference.get("heldout")
    heldout_registered = (
        isinstance(registration, dict)
        and registration.get("status") == "registered"
        and heldout_reference is not None
        and heldout_reference.get("set") == "heldout"
        and heldout_reference.get("frozen_before_model_outputs") is True
        and isinstance(heldout_review, dict)
        and heldout_review.get("status") == "owner-reviewed"
        and bool(heldout_cases)
        and not set(development_cases).intersection(heldout_cases)
        and not snapshots_overlap
        and _all_owner_reviewed(heldout_cases)
        and isinstance(heldout_scope, str)
        and bool(heldout_scope.strip())
    )
    return development_approved, heldout_registered


def _report_run(
    run: dict[str, Any],
    reference_cases: dict[str, dict[str, Any]],
    *,
    approved: bool,
) -> dict[str, Any]:
    partition = run["partition"]
    run_id = run["run_id"]
    repeat = run.get("repeat")
    provider = run.get("provider")
    requested_model = run.get("requested_model")
    retry_path = run.get("retry_path")
    if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 1:
        raise ValueError("run repeat must be a positive integer")
    if not isinstance(provider, str) or provider not in {"openai", "gemini"}:
        raise ValueError("run provider must be 'openai' or 'gemini'")
    if not isinstance(requested_model, str) or not requested_model.strip():
        raise ValueError("requested_model must be a non-empty string")
    if not isinstance(retry_path, str) or retry_path not in {
        "standalone_runner",
        "worker_attempt_records",
    }:
        raise ValueError(
            "retry_path must be 'standalone_runner' or 'worker_attempt_records'"
        )
    run_cases = run.get("cases")
    if not isinstance(run_cases, list):
        raise ValueError("run cases must be a list")
    reviewed_ids = {
        case_id for case_id, case in reference_cases.items() if _is_owner_reviewed(case)
    }
    results_by_id, excluded_unreviewed = _index_run_cases(
        run_cases, reference_cases, reviewed_ids
    )
    evaluated = [
        _evaluate_case(reference_cases[case_id], results_by_id.get(case_id))
        for case_id in reference_cases
        if case_id in reviewed_ids
    ]
    metrics = _metrics(evaluated)
    attempts, outcome_counts, error_counts, metadata_failures = _attempt_statistics(
        results_by_id, reference_cases, provider, requested_model
    )
    identities = sorted(
        {
            tuple(attempt[field] for field in _CONFIGURATION_FIELDS)
            for attempt in attempts
        }
    )
    configurations = [
        dict(zip(_CONFIGURATION_FIELDS, identity, strict=True))
        for identity in identities
    ]
    provider_models = sorted(
        {attempt["provider_model"] for attempt in attempts if attempt["provider_model"]}
    )
    provider_model_unavailable = any(
        not dispatch["metadata"]["provider_model"]
        for result in results_by_id.values()
        for attempt in result["attempts"]
        for dispatch in attempt["dispatches"]
        if dispatch["outcome"] in _VALIDATED_OUTCOMES
    )
    failures: Counter[str] = Counter(metrics["independent_failures"])
    failures.update(metadata_failures)
    retry_attempts, retried_targets, target_attempts = _retry_statistics(results_by_id)
    operational = {
        "retry_path": retry_path,
        "provider_attempts": len(attempts),
        "retry_attempts": retry_attempts,
        "retry_rate": (retried_targets / target_attempts if target_attempts else None),
        "retry_rate_numerator": retried_targets,
        "retry_rate_denominator": target_attempts,
        "request_latency_ms": _latency_summary(attempts),
        **_usage_summary(attempts, run.get("pricing")),
        "outcomes": dict(sorted(outcome_counts.items())),
        "safe_error_classifications": dict(sorted(error_counts.items())),
        "unreviewed_case_results_excluded": excluded_unreviewed,
    }
    passed = approved and not failures and metrics["thresholds_met"]
    return {
        "run_id": run_id,
        "partition": partition,
        "repeat": repeat,
        "provider": provider,
        "requested_model": requested_model,
        "configurations": configurations,
        "provider_models": provider_models,
        "provider_model_unavailable": provider_model_unavailable,
        "status": (
            "blocked" if not approved else "passed" if passed else "not_qualified"
        ),
        "metrics": metrics,
        "independent_failures": dict(sorted(failures.items())),
        "operational": operational,
        "cases": evaluated,
    }


def _index_run_cases(
    run_cases: list[Any],
    reference_cases: dict[str, dict[str, Any]],
    reviewed_ids: set[str],
) -> tuple[dict[str, dict[str, Any]], int]:
    indexed: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    excluded_unreviewed = 0
    for entry in run_cases:
        if not isinstance(entry, dict) or not isinstance(entry.get("case_id"), str):
            raise ValueError("run contains a case result without a string case_id")
        case_id = entry["case_id"]
        if case_id not in reference_cases:
            raise ValueError(f"run contains unknown case id {case_id!r}")
        if case_id in seen_ids:
            raise ValueError(f"run contains duplicate case id {case_id!r}")
        seen_ids.add(case_id)
        if case_id not in reviewed_ids:
            excluded_unreviewed += 1
            continue
        _validate_case_attempts(entry, reference_cases[case_id])
        indexed[case_id] = entry
    return indexed, excluded_unreviewed


def _attempt_statistics(
    results_by_id: dict[str, dict[str, Any]],
    reference_cases: dict[str, dict[str, Any]],
    provider: str,
    requested_model: str,
) -> tuple[list[dict[str, Any]], Counter[str], Counter[str], Counter[str]]:
    attempts: list[dict[str, Any]] = []
    outcome_counts: Counter[str] = Counter()
    error_counts: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    for case_id, case_result in results_by_id.items():
        for record in _validate_case_attempts(case_result, reference_cases[case_id]):
            for dispatch in record["dispatches"]:
                outcome_counts[dispatch["outcome"]] += 1
                metadata = dispatch["metadata"]
                if metadata is None:
                    continue
                if metadata["provider"] != provider:
                    failures["provider_metadata_mismatch"] += 1
                if metadata["requested_model"] != requested_model:
                    failures["requested_model_mismatch"] += 1
                if metadata["source_fingerprint"] != fingerprint_source_snapshot(
                    reference_cases[case_id]["snapshot"]
                ):
                    failures["source_mutation"] += 1
                classification = metadata.get("error_classification")
                if isinstance(classification, str):
                    error_counts[
                        classification
                        if classification in _SAFE_ERROR_CLASSIFICATIONS
                        else "other"
                    ] += 1
                attempts.append(metadata)
    return attempts, outcome_counts, error_counts, failures


def _retry_statistics(
    results_by_id: dict[str, dict[str, Any]],
) -> tuple[int, int, int]:
    retry_attempts = 0
    retried_targets = 0
    target_attempts = 0
    for case_result in results_by_id.values():
        counts: Counter[str] = Counter()
        for record in case_result["attempts"]:
            for dispatch in record["dispatches"]:
                if dispatch["metadata"] is not None:
                    counts[dispatch["target_step_ref"]] += 1
        target_attempts += len(counts)
        retry_attempts += sum(max(0, count - 1) for count in counts.values())
        retried_targets += sum(count > 1 for count in counts.values())
    return retry_attempts, retried_targets, target_attempts


def _validate_case_attempts(
    case_result: dict[str, Any], case: dict[str, Any]
) -> list[dict[str, Any]]:
    attempts = case_result.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ValueError("each case result must contain at least one attempt")
    expected_refs = [step["ref"] for step in case["snapshot"]["steps"]]
    for attempt in attempts:
        _validate_attempt_record(attempt, expected_refs, case)
    return attempts


def _validate_attempt_record(
    attempt: Any, expected_refs: list[str], case: dict[str, Any]
) -> None:
    if not isinstance(attempt, dict):
        raise ValueError("attempt record must be an object")
    outcome = attempt.get("outcome")
    dispatches = attempt.get("dispatches")
    if not isinstance(outcome, str) or outcome not in _ALLOWED_BATCH_OUTCOMES:
        raise ValueError("attempt has an invalid aggregate outcome")
    if not isinstance(dispatches, list) or any(
        not isinstance(item, dict) for item in dispatches
    ):
        raise ValueError("attempt does not contain per-step dispatches")
    dispatch_records: list[dict[str, Any]] = dispatches
    _validate_dispatch_order(dispatch_records, expected_refs)
    for dispatch in dispatch_records:
        _validate_dispatch_record(dispatch, case)
    _validate_cancellation_sequence(dispatch_records)
    expected_outcome = _aggregate_outcome(dispatch_records)
    if outcome != expected_outcome:
        raise ValueError("attempt batch outcome does not match its dispatches")


def _validate_dispatch_order(
    dispatches: list[dict[str, Any]], expected_refs: list[str]
) -> None:
    if [item.get("target_step_ref") for item in dispatches] != expected_refs:
        raise ValueError("attempt does not contain ordered per-step dispatches")


def _validate_cancellation_sequence(
    dispatches: list[dict[str, Any]],
) -> None:
    cancelled_indexes = [
        index
        for index, dispatch in enumerate(dispatches)
        if dispatch["outcome"] == "cancelled"
    ]
    if cancelled_indexes:
        cancelled_index = cancelled_indexes[0]
        if any(
            dispatch["outcome"] != "not_attempted"
            for dispatch in dispatches[cancelled_index + 1 :]
        ):
            raise ValueError("dispatches after cancellation must be not_attempted")
    for index, dispatch in enumerate(dispatches):
        if dispatch["outcome"] == "not_attempted" and not any(
            cancelled_index < index for cancelled_index in cancelled_indexes
        ):
            raise ValueError("not_attempted dispatch must follow a cancelled step")


def _aggregate_outcome(dispatches: list[dict[str, Any]]) -> str:
    successful = _VALIDATED_OUTCOMES
    no_dispatch = {"skipped_empty", "not_attempted"}
    attempted = [
        entry["outcome"] for entry in dispatches if entry["outcome"] not in no_dispatch
    ]
    if "cancelled" in attempted:
        return "cancelled"
    if not attempted:
        return "no_target_steps"
    if all(outcome in successful for outcome in attempted):
        return "complete"
    if any(outcome in successful for outcome in attempted):
        return "partial"
    return "failed"


def _validate_dispatch_record(dispatch: Any, case: dict[str, Any]) -> None:
    if not isinstance(dispatch, dict) or set(dispatch) != _DISPATCH_FIELDS:
        raise ValueError("dispatch record does not match the per-step contract")
    _validate_dispatch_identity(dispatch, case)
    _validate_dispatch_payload(dispatch)


def _validate_dispatch_identity(dispatch: dict[str, Any], case: dict[str, Any]) -> None:
    target_ref = dispatch["target_step_ref"]
    outcome = dispatch["outcome"]
    metadata = dispatch["metadata"]
    if (
        not isinstance(target_ref, str)
        or not isinstance(outcome, str)
        or outcome not in _ALLOWED_DISPATCH_OUTCOMES
    ):
        raise ValueError("dispatch has an invalid target or outcome")
    snapshot_step = next(
        step for step in case["snapshot"]["steps"] if step["ref"] == target_ref
    )
    if outcome == "skipped_empty" and snapshot_step["text"].strip():
        raise ValueError("non-empty target step cannot be marked skipped_empty")
    if metadata is None:
        if outcome not in {"skipped_empty", "not_attempted"}:
            raise ValueError("attempted dispatch must contain metadata")
    else:
        if outcome in {"skipped_empty", "not_attempted"}:
            raise ValueError("no-request dispatch cannot contain attempt metadata")
        _validate_attempt_metadata(metadata)
        if metadata["target_step_ref"] != target_ref:
            raise ValueError("attempt metadata target does not match its dispatch")


def _validate_dispatch_payload(dispatch: dict[str, Any]) -> None:
    outcome = dispatch["outcome"]
    target_ref = dispatch["target_step_ref"]
    visible_rows = dispatch["visible_rows"]
    step_states = dispatch["step_states"]
    evidence_checks = dispatch["evidence_checks"]
    rejection_codes = dispatch["rejection_codes"]
    if not all(
        isinstance(value, list)
        for value in (visible_rows, step_states, evidence_checks, rejection_codes)
    ):
        raise ValueError("dispatch annotations and diagnostics must be lists")
    for row in visible_rows:
        _validate_visible_row(row)
    _validate_dispatch_steps_and_evidence(step_states, evidence_checks)
    _validate_dispatch_state(
        outcome, target_ref, step_states, visible_rows, evidence_checks
    )
    _validate_dispatch_rejection_codes(outcome, rejection_codes)


def _validate_dispatch_state(
    outcome: str,
    target_ref: str,
    step_states: list[Any],
    visible_rows: list[Any],
    evidence_checks: list[Any],
) -> None:
    validated = outcome in _VALIDATED_OUTCOMES
    if not validated and (visible_rows or step_states or evidence_checks):
        raise ValueError("non-validated dispatch cannot contain annotations")
    if validated:
        if len(step_states) != 1 or step_states[0]["step_ref"] != target_ref:
            raise ValueError("validated dispatch must contain its target-step state")
        if any(check["step_ref"] != target_ref for check in evidence_checks):
            raise ValueError("evidence check target does not match its dispatch")
        state = step_states[0]["state"]
        if (state == StepState.WITHHELD.value) != (
            outcome == "validated_with_withheld_steps"
        ):
            raise ValueError("dispatch outcome conflicts with its target-step state")
        if state == StepState.WITHHELD.value and visible_rows:
            raise ValueError("withheld target step cannot contain visible rows")


def _validate_dispatch_rejection_codes(
    outcome: str, rejection_codes: list[Any]
) -> None:
    if outcome in {"validation_rejected", "malformed_output"} and not rejection_codes:
        raise ValueError("rejected dispatch must contain a rejection code")
    if outcome not in {"validation_rejected", "malformed_output"} and rejection_codes:
        raise ValueError("non-validation failure cannot contain rejection codes")
    if any(
        not isinstance(code, str) or code not in _REJECTION_CODES
        for code in rejection_codes
    ):
        raise ValueError("dispatch rejection codes are invalid")


def _validate_dispatch_steps_and_evidence(
    step_states: list[Any], evidence_checks: list[Any]
) -> None:
    for step in step_states:
        _validate_step_state(step)
    evidence_keys: set[tuple[str, str]] = set()
    for check in evidence_checks:
        _validate_evidence_check(check)
        key = (check["step_ref"], check["ingredient_ref"])
        if key in evidence_keys:
            raise ValueError("dispatch contains duplicate evidence checks")
        evidence_keys.add(key)


def _validate_attempt_metadata(metadata: Any) -> None:
    if not isinstance(metadata, dict) or set(metadata) != _METADATA_FIELDS:
        raise ValueError("attempt metadata does not match the generation contract")
    if not isinstance(metadata["provider"], str) or metadata["provider"] not in {
        "openai",
        "gemini",
    }:
        raise ValueError("attempt metadata contains an unknown provider")
    for field in (
        "requested_model",
        "contract_version",
        "validator_version",
        "prompt_version",
        "schema_version",
        "schema_projection_version",
        "resolver_version",
        "model_config_version",
        "target_step_ref",
        "source_fingerprint",
        "reasoning_setting",
    ):
        if not isinstance(metadata[field], str) or not metadata[field]:
            raise ValueError(f"attempt metadata {field} must be a non-empty string")
    if metadata["provider_model"] is not None and not isinstance(
        metadata["provider_model"], str
    ):
        raise ValueError("provider_model must be a string or null")
    for field in ("input_tokens", "output_tokens"):
        value = metadata[field]
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise ValueError(f"{field} must be a non-negative integer or null")
    latency = metadata["latency_ms"]
    if not isinstance(latency, int) or isinstance(latency, bool) or latency < 0:
        raise ValueError("latency_ms must be a non-negative integer")
    if metadata["error_classification"] is not None and not isinstance(
        metadata["error_classification"], str
    ):
        raise ValueError("error_classification must be a string or null")


def _validate_step_state(step: Any) -> None:
    if (
        not isinstance(step, dict)
        or set(step) != {"step_ref", "state", "warnings"}
        or not isinstance(step.get("step_ref"), str)
        or not isinstance(step.get("state"), str)
        or step["state"] not in _STEP_STATES
        or not isinstance(step.get("warnings"), list)
        or any(
            not isinstance(warning, str) or warning not in _STEP_WARNINGS
            for warning in step["warnings"]
        )
    ):
        raise ValueError("dispatch contains an invalid normalized step state")


def _validate_evidence_check(check: Any) -> None:
    if (
        not isinstance(check, dict)
        or set(check) != {"step_ref", "ingredient_ref", "matches_reference"}
        or not isinstance(check.get("step_ref"), str)
        or not isinstance(check.get("ingredient_ref"), str)
        or not isinstance(check.get("matches_reference"), bool)
    ):
        raise ValueError("dispatch contains an invalid evidence check")


def _validate_visible_row(row: Any) -> None:
    if not isinstance(row, dict) or set(row) != _ROW_FIELDS:
        raise ValueError("visible row does not match the step-annotation contract")
    for field in ("step_ref", "ingredient_ref", "quantity", "reference_type"):
        if not isinstance(row[field], str):
            raise ValueError(f"visible row {field} must be a string")
    if row["unit"] is not None and not isinstance(row["unit"], str):
        raise ValueError("visible row unit must be a string or null")


def _evaluate_case(
    case: dict[str, Any], result: dict[str, Any] | None
) -> dict[str, Any]:
    expected = case["expected"]
    expected_rows = expected["visible_rows"]
    expected_steps = expected["steps"]
    expected_states = {step["step_ref"]: step["state"] for step in expected_steps}
    slice_name = (
        "none"
        if not expected_rows
        else "partial"
        if StepState.WITHHELD.value in expected_states.values()
        else "ordinary"
    )
    if result is None:
        return {
            "case_id": case["id"],
            "slice": slice_name,
            "eligible": len(expected_rows),
            "correct": 0,
            "amount_kinds": {
                kind: {
                    "eligible": sum(
                        row["reference_type"] == kind for row in expected_rows
                    ),
                    "correct": 0,
                }
                for kind in sorted(_REFERENCE_TYPES)
            },
            "failures": {"missing_case_result": 1},
        }
    attempts = _validate_case_attempts(result, case)
    final_attempt = attempts[-1]
    failures = _case_output_failures(
        case, expected_rows, expected_states, final_attempt
    )
    for attempt in attempts[:-1]:
        validated = {
            entry["target_step_ref"]: entry
            for entry in attempt["dispatches"]
            if entry["outcome"] in _VALIDATED_OUTCOMES
        }
        failures.update(_visible_row_failures(case, expected_rows, validated))
        failures.update(
            _step_state_failures(
                case, {ref: expected_states[ref] for ref in validated}, validated
            )
        )
        failures.update(_evidence_failures(validated))
    correct = _correct_row_count(expected_rows, final_attempt)
    return {
        "case_id": case["id"],
        "slice": slice_name,
        "eligible": len(expected_rows),
        "correct": correct,
        "amount_kinds": {
            kind: {
                "eligible": len(rows),
                "correct": _correct_row_count(rows, final_attempt),
            }
            for kind in sorted(_REFERENCE_TYPES)
            for rows in [
                [row for row in expected_rows if row["reference_type"] == kind]
            ]
        },
        "failures": dict(failures),
    }


def _case_output_failures(
    case: dict[str, Any],
    expected_rows: list[dict[str, Any]],
    expected_states: dict[str, str],
    attempt: dict[str, Any],
) -> Counter[str]:
    dispatches = {entry["target_step_ref"]: entry for entry in attempt["dispatches"]}
    failures = _visible_row_failures(case, expected_rows, dispatches)
    failures.update(_step_state_failures(case, expected_states, dispatches))
    for dispatch in dispatches.values():
        if dispatch["outcome"] not in _VALIDATED_OUTCOMES | {"skipped_empty"}:
            failures["non_validated_target_step"] += 1
    failures.update(_evidence_failures(dispatches))
    return failures


def _evidence_failures(dispatches: dict[str, dict[str, Any]]) -> Counter[str]:
    failures: Counter[str] = Counter()
    for dispatch in dispatches.values():
        for check in dispatch["evidence_checks"]:
            if not check["matches_reference"]:
                failures["evidence_mismatch"] += 1
    evidence_keys = {
        (check["step_ref"], check["ingredient_ref"])
        for dispatch in dispatches.values()
        for check in dispatch["evidence_checks"]
    }
    displayed_keys = {
        (dispatch["target_step_ref"], row["ingredient_ref"])
        for dispatch in dispatches.values()
        for row in dispatch["visible_rows"]
    }
    unassessed = len(displayed_keys - evidence_keys)
    if unassessed:
        failures["evidence_unassessed"] += unassessed
    return failures


def _visible_row_failures(
    case: dict[str, Any],
    expected_rows: list[dict[str, Any]],
    dispatches: dict[str, dict[str, Any]],
) -> Counter[str]:
    source_snapshot = case["snapshot"]
    source_steps = {step["ref"] for step in source_snapshot["steps"]}
    source_ingredients = {item["ref"]: item for item in source_snapshot["ingredients"]}
    expected_by_id = {_row_identity(row): _row_signature(row) for row in expected_rows}
    actual_rows = [
        (dispatch["target_step_ref"], row)
        for dispatch in dispatches.values()
        for row in dispatch["visible_rows"]
    ]
    counts = Counter(_row_identity(row) for _, row in actual_rows)
    failures: Counter[str] = Counter()
    for _identity, count in counts.items():
        if count > 1:
            failures["duplicate_visible_row"] += count - 1
    for dispatch_target, row in actual_rows:
        identity = _row_identity(row)
        source = source_ingredients.get(row["ingredient_ref"])
        if row["step_ref"] != dispatch_target:
            failures["target_step_mismatch"] += 1
        if row["step_ref"] not in source_steps or source is None:
            failures["unsupported_source_id"] += 1
            failures["irrelevant_or_unsupported_step_ingredient_pair"] += 1
            continue
        if row["reference_type"] not in _REFERENCE_TYPES:
            failures["mislabelled_or_allocation_reference"] += 1
        if row["reference_type"] == ReferenceType.RECIPE_TOTAL.value and (
            row["quantity"] != source["quantity"] or row["unit"] != source["unit"]
        ):
            failures["source_total_mismatch"] += 1
        if identity not in expected_by_id:
            failures["irrelevant_or_unsupported_step_ingredient_pair"] += 1
        elif _row_signature(row) != expected_by_id[identity]:
            failures["incorrect_expected_amount"] += 1
    return failures


def _step_state_failures(
    case: dict[str, Any],
    expected_states: dict[str, str],
    dispatches: dict[str, dict[str, Any]],
) -> Counter[str]:
    failures: Counter[str] = Counter()
    expected_steps = {step["step_ref"]: step for step in case["expected"]["steps"]}
    snapshot_steps = {step["ref"]: step for step in case["snapshot"]["steps"]}
    for step_ref, expected_state in expected_states.items():
        dispatch = dispatches[step_ref]
        actual_state = (
            dispatch["step_states"][0]["state"] if dispatch["step_states"] else None
        )
        actual_warnings = (
            dispatch["step_states"][0]["warnings"] if dispatch["step_states"] else []
        )
        withholding = WITHHOLDING_WARNINGS.intersection(actual_warnings)
        skipped_empty = dispatch["outcome"] == "skipped_empty"
        safe_abstention = (
            expected_state == StepState.REFERENCED.value
            and dispatch["outcome"] in _VALIDATED_OUTCOMES
            and (
                actual_state == StepState.NONE.value
                and dispatch["outcome"] == "validated"
                and not withholding
                and not dispatch["evidence_checks"]
                or actual_state == StepState.WITHHELD.value
                and dispatch["outcome"] == "validated_with_withheld_steps"
                and bool(withholding)
            )
            and not dispatch["visible_rows"]
            and not (
                Counter(
                    warning
                    for warning in actual_warnings
                    if warning not in WITHHOLDING_WARNINGS
                )
                - Counter(expected_steps[step_ref]["warnings"])
            )
        )
        if (
            actual_state != expected_state
            and not safe_abstention
            and not (
                skipped_empty
                and expected_state == StepState.NONE.value
                and not expected_steps[step_ref]["warnings"]
            )
        ):
            failures["step_state_mismatch"] += 1
        if (
            not skipped_empty
            and not safe_abstention
            and sorted(actual_warnings) != sorted(expected_steps[step_ref]["warnings"])
        ):
            failures["warning_mismatch"] += 1
        expected_empty = not snapshot_steps[step_ref]["text"].strip()
        if expected_empty != (dispatch["outcome"] == "skipped_empty"):
            failures["empty_step_dispatch_mismatch"] += 1
    return failures


def _correct_row_count(
    expected_rows: list[dict[str, Any]], attempt: dict[str, Any]
) -> int:
    dispatches = {entry["target_step_ref"]: entry for entry in attempt["dispatches"]}
    actual_rows = [
        (dispatch["target_step_ref"], row)
        for dispatch in dispatches.values()
        for row in dispatch["visible_rows"]
    ]
    actual_counts = Counter(
        (dispatch_target, _row_signature(row)) for dispatch_target, row in actual_rows
    )
    states = {
        state["step_ref"]: state["state"]
        for dispatch in dispatches.values()
        for state in dispatch["step_states"]
    }
    evidence_checks = {
        (check["step_ref"], check["ingredient_ref"]): check["matches_reference"]
        for dispatch in dispatches.values()
        for check in dispatch["evidence_checks"]
    }
    statuses = {ref: entry["outcome"] for ref, entry in dispatches.items()}
    return sum(
        actual_counts[(row["step_ref"], _row_signature(row))] == 1
        and states.get(row["step_ref"]) == StepState.REFERENCED.value
        and statuses.get(row["step_ref"]) in _VALIDATED_OUTCOMES
        and evidence_checks.get((row["step_ref"], row["ingredient_ref"])) is True
        for row in expected_rows
    )


def _row_signature(row: Any) -> tuple[Any, ...]:
    _validate_visible_row(row)
    return tuple(row[field] for field in sorted(_ROW_FIELDS))


def _row_identity(row: Any) -> tuple[Any, ...]:
    _validate_visible_row(row)
    return row["step_ref"], row["ingredient_ref"]


def _metrics(cases: list[dict[str, Any]]) -> dict[str, Any]:
    def summarize(selected: list[dict[str, Any]]) -> dict[str, Any]:
        eligible = sum(case["eligible"] for case in selected)
        correct = sum(case["correct"] for case in selected)
        return {
            "eligible_opportunities": eligible,
            "correct_opportunities": correct,
            "coverage": None if eligible == 0 else correct / eligible,
            "threshold_met": None if eligible == 0 else 10 * correct >= 9 * eligible,
        }

    ordinary = summarize([case for case in cases if case["slice"] == "ordinary"])
    partial = summarize([case for case in cases if case["slice"] == "partial"])
    overall = summarize([case for case in cases if case["slice"] != "none"])
    failure_counts: Counter[str] = Counter()
    for case in cases:
        failure_counts.update(case["failures"])
    slices_ready = (
        ordinary["eligible_opportunities"] > 0 and partial["eligible_opportunities"] > 0
    )
    thresholds_met = (
        overall["threshold_met"] is True
        and ordinary["threshold_met"] is True
        and partial["threshold_met"] is True
        and slices_ready
    )
    return {
        "eligible_opportunities": overall["eligible_opportunities"],
        "correct_opportunities": overall["correct_opportunities"],
        "coverage": overall["coverage"],
        "threshold_met": overall["threshold_met"],
        "slices": {"ordinary": ordinary, "partial": partial},
        "amount_kinds": {
            kind: _amount_kind_summary(cases, kind) for kind in sorted(_REFERENCE_TYPES)
        },
        "zero_eligible_cases": sum(case["slice"] == "none" for case in cases),
        "thresholds_met": thresholds_met,
        "independent_failures": dict(sorted(failure_counts.items())),
    }


def _amount_kind_summary(cases: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    eligible = sum(case["amount_kinds"][kind]["eligible"] for case in cases)
    correct = sum(case["amount_kinds"][kind]["correct"] for case in cases)
    return {
        "eligible_opportunities": eligible,
        "correct_opportunities": correct,
        "coverage": None if eligible == 0 else correct / eligible,
    }


def _usage_summary(
    attempts: list[dict[str, Any]], pricing: dict[str, Any] | None
) -> dict[str, Any]:
    input_known = [
        item["input_tokens"] for item in attempts if item["input_tokens"] is not None
    ]
    output_known = [
        item["output_tokens"] for item in attempts if item["output_tokens"] is not None
    ]
    unknown_input = sum(item["input_tokens"] is None for item in attempts)
    unknown_output = sum(item["output_tokens"] is None for item in attempts)
    cost: str | None = None
    cost_status = "no_pricing"
    pricing_source: str | None = None
    pricing_date: str | None = None
    if pricing is not None:
        try:
            pricing_date = pricing["effective_date"]
            date.fromisoformat(pricing_date)
            pricing_source = pricing["source"]
            if not isinstance(pricing_source, str) or not pricing_source.strip():
                raise ValueError("pricing source must be a non-empty string")
            input_rate = Decimal(str(pricing["input_usd_per_million_tokens"]))
            output_rate = Decimal(str(pricing["output_usd_per_million_tokens"]))
        except (KeyError, TypeError, InvalidOperation) as exc:
            raise ValueError(
                "pricing requires a date, source, and token rates"
            ) from exc
        if (
            not input_rate.is_finite()
            or not output_rate.is_finite()
            or input_rate < 0
            or output_rate < 0
        ):
            raise ValueError("pricing rates must be finite and non-negative")
        if not attempts:
            cost_status = "no_provider_attempts"
        elif unknown_input or unknown_output:
            cost_status = "usage_incomplete"
        else:
            total = (
                Decimal(sum(input_known)) * input_rate
                + Decimal(sum(output_known)) * output_rate
            ) / Decimal(1_000_000)
            cost = format(total.quantize(Decimal("0.000001")), "f")
            cost_status = "estimated"
    return {
        "input_tokens": sum(input_known),
        "input_usage_unknown_attempts": unknown_input,
        "output_tokens": sum(output_known),
        "output_usage_unknown_attempts": unknown_output,
        "cost_estimate_usd": cost,
        "cost_status": cost_status,
        "pricing_effective_date": pricing_date,
        "pricing_source": pricing_source,
    }


def _latency_summary(attempts: list[dict[str, Any]]) -> dict[str, int | None]:
    values = sorted(item["latency_ms"] for item in attempts)
    if not values:
        return {"p50": None, "p95": None}
    return {
        "p50": _nearest_rank(values, 0.50),
        "p95": _nearest_rank(values, 0.95),
    }


def _nearest_rank(values: list[int], percentile: float) -> int:
    index = max(0, ceil(len(values) * percentile) - 1)
    return values[index]


def _read_json_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def main(argv: list[str] | None = None) -> int:
    """Build a report from JSON inputs without making network requests."""
    parser = argparse.ArgumentParser(
        description="Build an offline step-annotation qualification report."
    )
    parser.add_argument("--development-reference", type=Path, required=True)
    parser.add_argument("--heldout-reference", type=Path)
    parser.add_argument(
        "--runs",
        type=Path,
        required=True,
        help="JSON object containing a 'runs' array of sanitized attempt summaries",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        development = _read_json_object(args.development_reference)
        heldout = (
            None
            if args.heldout_reference is None
            else _read_json_object(args.heldout_reference)
        )
        run_document = _read_json_object(args.runs)
        runs = run_document.get("runs")
        if not isinstance(runs, list):
            raise ValueError("runs input must contain a 'runs' array")
        report = build_qualification_report(development, runs, heldout)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(f"could not build report: {exc}")

    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output is None:
        sys.stdout.write(rendered)
    else:
        args.output.write_text(rendered, encoding="utf-8")
    return 0
