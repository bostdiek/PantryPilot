"""Pure validation of step ingredient annotation model output (contract v1.0.0).

Generation and review code call ``validate_step_annotations`` (or the ``_json``
variant for a raw response) with a ``Snapshot`` from ``parse_snapshot``. The result
is either ``RejectedOutput`` or ``ValidatedAnnotations``; match on the type, since
there is no success flag. Only ``ValidatedAnnotations.visible_rows`` may be shown.
"""

from .models import (
    CONTRACT_VERSION,
    VALIDATOR_VERSION,
    WITHHOLDING_WARNINGS,
    Basis,
    EvidenceSpan,
    FailureRule,
    InvalidSnapshotError,
    Prep,
    RejectedOutput,
    RejectionCode,
    RejectionReason,
    Reminder,
    ResolvedPortion,
    ResolvedStep,
    Role,
    RuleFailure,
    Servings,
    Snapshot,
    SnapshotIngredient,
    SnapshotStep,
    StepState,
    StepWarning,
    ValidatedAnnotations,
    ValidationOutcome,
    VisibleRow,
    parse_snapshot,
)
from .validator import validate_step_annotations, validate_step_annotations_json


__all__ = [
    "CONTRACT_VERSION",
    "VALIDATOR_VERSION",
    "WITHHOLDING_WARNINGS",
    "Basis",
    "EvidenceSpan",
    "FailureRule",
    "InvalidSnapshotError",
    "Prep",
    "RejectedOutput",
    "RejectionCode",
    "RejectionReason",
    "Reminder",
    "ResolvedPortion",
    "ResolvedStep",
    "Role",
    "RuleFailure",
    "Servings",
    "Snapshot",
    "SnapshotIngredient",
    "SnapshotStep",
    "StepState",
    "StepWarning",
    "ValidatedAnnotations",
    "ValidationOutcome",
    "VisibleRow",
    "parse_snapshot",
    "validate_step_annotations",
    "validate_step_annotations_json",
]
