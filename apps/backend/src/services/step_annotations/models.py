"""Typed inputs and outcomes for step ingredient annotation validation.

Quotes and snapshot text are recipe data. Use ``log_summary()`` for logs; it holds
only codes, refs, paths, and counts.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from typing import Any, cast

from .schema import SNAPSHOT_SCHEMA, schema_errors


CONTRACT_VERSION = "1.0.0"
# Bump when validator behavior changes without a contract change.
VALIDATOR_VERSION = "3.0.3"


class StepState(StrEnum):
    REFERENCED = "referenced"
    WITHHELD = "withheld"
    NONE = "none"


class Role(StrEnum):
    PREPARE = "prepare"
    USE = "use"


class ReferenceType(StrEnum):
    STEP_AMOUNT = "step_amount"
    RECIPE_TOTAL = "recipe_total_reference"


class StepWarning(StrEnum):
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    MISSING_QUANTITY = "missing_quantity"
    UNSUPPORTED_INGREDIENT = "unsupported_ingredient"
    INVALID_INPUT = "invalid_input"
    PREPARED_MIXTURE = "prepared_mixture"
    IGNORED_INSTRUCTION = "ignored_instruction"
    INFERRED_GROUP = "inferred_group"


WITHHOLDING_WARNINGS = frozenset(
    {
        StepWarning.AMBIGUOUS_IDENTITY,
        StepWarning.INVALID_INPUT,
    }
)


class RejectionCode(StrEnum):
    """A failure that rejects the whole output."""

    MALFORMED_JSON = "malformed_json"
    SCHEMA = "schema"
    TARGET_STEP = "target_step"
    REFERENCE = "reference"
    AMOUNT = "amount"
    UNIT = "unit"
    LABEL = "label"
    EVIDENCE = "evidence"
    DUPLICATE_ITEM = "duplicate_item"


def canonical(value: Fraction) -> str:
    """An integer, or a reduced fraction with a denominator above 1."""
    return str(value)


def parse_amount(value: str) -> Fraction:
    """Parse a contract amount, raising ``ValueError`` when it can't round-trip.

    A schema-valid amount can parse yet still produce a numerator or
    denominator past Python's integer digit limit, which only fails later when
    the value is turned back into a string.
    """
    amount = Fraction(value)
    canonical(amount)
    return amount


# --- Source snapshot -------------------------------------------------------


class InvalidSnapshotError(ValueError):
    """The caller supplied a snapshot that breaks the v1 snapshot contract."""


@dataclass(frozen=True, slots=True)
class Servings:
    min: int | None
    max: int | None


@dataclass(frozen=True, slots=True)
class Prep:
    method: str | None
    size_descriptor: str | None


@dataclass(frozen=True, slots=True)
class SnapshotIngredient:
    ref: str
    name: str
    quantity: Fraction | None
    quantity_text: str | None = field(repr=False)
    unit: str | None
    prep: Prep | None
    optional: bool
    note: str | None


@dataclass(frozen=True, slots=True)
class SnapshotStep:
    ref: str
    text: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    servings: Servings | None
    ingredients: tuple[SnapshotIngredient, ...]
    steps: tuple[SnapshotStep, ...]


def _ingredient(data: dict[str, Any]) -> SnapshotIngredient:
    prep = data["prep"]
    quantity = data["quantity"]
    return SnapshotIngredient(
        ref=data["ref"],
        name=data["name"],
        quantity=None if quantity is None else parse_amount(quantity),
        quantity_text=quantity,
        unit=data["unit"],
        prep=None if prep is None else Prep(prep["method"], prep["size_descriptor"]),
        optional=data["optional"],
        note=data["note"],
    )


def _ingredients(entries: list[dict[str, Any]]) -> tuple[SnapshotIngredient, ...]:
    parsed = []
    for n, entry in enumerate(entries):
        try:
            parsed.append(_ingredient(entry))
        except ValueError:
            # A schema-valid amount can still exceed Python's integer digit limit.
            raise InvalidSnapshotError(
                f"$.ingredients[{n}].quantity is out of range"
            ) from None
    return tuple(parsed)


def parse_snapshot(data: object) -> Snapshot:
    """Build a snapshot from its v1 JSON form.

    Raises ``InvalidSnapshotError`` when the data breaks the snapshot schema or its
    refs aren't ``i1``, ``i2``, ... and ``s1``, ``s2``, ... in order. The message
    holds JSON paths only.
    """
    errors = schema_errors(data, SNAPSHOT_SCHEMA)
    if errors:
        paths = ", ".join(f"{e.path} ({e.kind})" for e in errors)
        raise InvalidSnapshotError(f"snapshot breaks the v1 schema: {paths}")
    data = cast(dict[str, Any], data)
    for key, prefix in (("ingredients", "i"), ("steps", "s")):
        refs = [entry["ref"] for entry in data[key]]
        if refs != [f"{prefix}{n}" for n in range(1, len(refs) + 1)]:
            raise InvalidSnapshotError(f"$.{key} refs are not sequential")
    servings = data["servings"]
    return Snapshot(
        servings=None
        if servings is None
        else Servings(servings["min"], servings["max"]),
        ingredients=_ingredients(data["ingredients"]),
        steps=tuple(SnapshotStep(s["ref"], s["text"]) for s in data["steps"]),
    )


# --- Outcomes --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RejectionReason:
    """Why the whole output was rejected. Holds no recipe or model text."""

    code: RejectionCode
    path: str
    kind: str | None = None


@dataclass(frozen=True, slots=True)
class RejectedOutput:
    """The output can't be trusted at all; nothing from it may be stored."""

    reasons: tuple[RejectionReason, ...]

    def log_summary(self) -> dict[str, object]:
        return {
            "outcome": "rejected",
            "contract_version": CONTRACT_VERSION,
            "validator_version": VALIDATOR_VERSION,
            "reasons": [
                {"code": r.code.value, "path": r.path, "kind": r.kind}
                for r in self.reasons
            ],
        }


@dataclass(frozen=True, slots=True)
class EvidenceSpan:
    """A verbatim quote and its 0-based Unicode code-point offset in the step.

    ``start`` is None only when the quote isn't in the step, which fails evidence.
    Recipe and model text (quotes and units) is left out of outcome ``repr``s.
    """

    quote: str = field(repr=False)
    start: int | None


@dataclass(frozen=True, slots=True)
class SourceEvidence:
    step_ref: str
    span: EvidenceSpan


@dataclass(frozen=True, slots=True)
class SourceAmount:
    evidence: SourceEvidence
    basis: str
    quantity: str
    fraction: str | None


@dataclass(frozen=True, slots=True)
class AmountProvenance:
    basis: str
    fraction: str | None
    basis_evidence: tuple[SourceEvidence, ...]
    source_amounts: tuple[SourceAmount, ...]


@dataclass(frozen=True, slots=True)
class Reminder:
    ingredient_ref: str
    role: Role
    evidence: tuple[EvidenceSpan, ...]
    provenance: AmountProvenance
    fallback_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedStep:
    """A target step's validated result, or an explicit withheld/empty state."""

    step_ref: str
    state: StepState
    warnings: tuple[StepWarning, ...]
    reminders: tuple[Reminder, ...]


@dataclass(frozen=True, slots=True)
class VisibleRow:
    """A source-bound step amount or listed recipe-total reference."""

    step_ref: str
    ingredient_ref: str
    quantity: str
    unit: str | None = field(repr=False)
    reference_type: ReferenceType


@dataclass(frozen=True, slots=True)
class ValidatedAnnotations:
    """One target-step result that passed source and evidence validation."""

    contract_version: str
    target_step_ref: str
    steps: tuple[ResolvedStep, ...]
    visible_rows: tuple[VisibleRow, ...]

    def log_summary(self) -> dict[str, object]:
        return {
            "outcome": "validated",
            "contract_version": self.contract_version,
            "validator_version": VALIDATOR_VERSION,
            "target_step_ref": self.target_step_ref,
            "state": self.steps[0].state.value if self.steps else None,
            "visible_rows": len(self.visible_rows),
            "source_conflict_fallbacks": sum(
                reminder.fallback_reason == "source_conflict"
                for step in self.steps
                for reminder in step.reminders
            ),
            "incomplete_source_fallbacks": sum(
                reminder.fallback_reason == "source_incomplete"
                for step in self.steps
                for reminder in step.reminders
            ),
        }


ValidationOutcome = RejectedOutput | ValidatedAnnotations
