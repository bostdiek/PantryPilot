"""Typed inputs and outcomes for step ingredient annotation validation.

Quotes and snapshot text are recipe data. Use ``log_summary()`` for logs; it holds
only codes, refs, paths, and counts.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from typing import Any, Literal, cast

from .schema import SNAPSHOT_SCHEMA, schema_errors


CONTRACT_VERSION = "1.0.0"
# Bump when validator behavior changes without a contract change.
VALIDATOR_VERSION = "1.0.1"


class StepState(StrEnum):
    ADD = "add"
    ALREADY_PRESENT = "already_present"
    WITHHELD = "withheld"
    NONE = "none"


class Basis(StrEnum):
    TOTAL = "total"
    EXPLICIT = "explicit"
    FRACTION = "fraction"
    EQUAL_SPLIT = "equal_split"
    REMAINDER = "remainder"


class Role(StrEnum):
    PREPARE = "prepare"
    USE = "use"


class StepWarning(StrEnum):
    AMBIGUOUS_ALLOCATION = "ambiguous_allocation"
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    QUANTITY_CONFLICT = "quantity_conflict"
    INVALID_INPUT = "invalid_input"
    MISSING_QUANTITY = "missing_quantity"
    UNSUPPORTED_INGREDIENT = "unsupported_ingredient"
    PREPARED_MIXTURE = "prepared_mixture"
    IGNORED_INSTRUCTION = "ignored_instruction"
    UNIT_EQUIVALENCE_UNKNOWN = "unit_equivalence_unknown"
    INFERRED_GROUP = "inferred_group"


WITHHOLDING_WARNINGS = frozenset(
    {
        StepWarning.AMBIGUOUS_ALLOCATION,
        StepWarning.AMBIGUOUS_IDENTITY,
        StepWarning.QUANTITY_CONFLICT,
        StepWarning.INVALID_INPUT,
    }
)


class FailureRule(StrEnum):
    """A check that withholds a step without rejecting the whole output."""

    EVIDENCE = "evidence"
    ARITHMETIC = "arithmetic"
    OVER_ALLOCATION = "over_allocation"
    REMAINDER_DEPENDENCIES = "remainder_dependencies"
    STATE = "state"
    PORTION = "portion"


QUANTITY_RULES = frozenset(
    {
        FailureRule.ARITHMETIC,
        FailureRule.OVER_ALLOCATION,
        FailureRule.REMAINDER_DEPENDENCIES,
        FailureRule.PORTION,
    }
)


class RejectionCode(StrEnum):
    """A failure that rejects the whole output."""

    MALFORMED_JSON = "malformed_json"
    SCHEMA = "schema"
    STEP_LIST = "step_list"
    REFERENCE = "reference"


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
class RuleFailure:
    """A failed check. ``portion_id`` is None for step-level checks."""

    rule: FailureRule
    step_ref: str
    portion_id: str | None


@dataclass(frozen=True, slots=True)
class EvidenceSpan:
    """A verbatim quote and its 0-based Unicode code-point offset in the step.

    ``start`` is None only when the quote isn't in the step, which fails evidence.
    Recipe and model text (quotes and units) is left out of outcome ``repr``s.
    """

    quote: str = field(repr=False)
    start: int | None


@dataclass(frozen=True, slots=True)
class Reminder:
    portion_id: str
    ingredient_ref: str
    role: Role
    stated: bool
    evidence: tuple[EvidenceSpan, ...]


@dataclass(frozen=True, slots=True)
class ResolvedStep:
    """A step's final result. Withheld steps keep reminders but never show them."""

    step_ref: str
    state: StepState
    warnings: tuple[StepWarning, ...]
    model_state: StepState
    reminders: tuple[Reminder, ...]


@dataclass(frozen=True, slots=True)
class ResolvedPortion:
    """A portion whose first declaration passed its item checks.

    Only accepted first declarations appear in ``ValidatedAnnotations.portions``.
    Failed claims stay in the private ledger for allocation checks. Failures apply
    forward only: ``failed_at_step`` is the first step from which later uses fail,
    and ``failure`` is the rule those uses report after the whole output is checked.
    Earlier uses stand, so use ``ValidatedAnnotations.visible_rows`` to decide
    what to show.
    """

    id: str
    ingredient_ref: str
    quantity: Fraction
    unit: str | None = field(repr=False)
    source: Basis
    failure: FailureRule | None
    failed_at_step: str | None

    @property
    def canonical_quantity(self) -> str:
        return canonical(self.quantity)


@dataclass(frozen=True, slots=True)
class VisibleRow:
    """A reminder the recipe page may show beside a step."""

    step_ref: str
    ingredient_ref: str
    portion_id: str
    quantity: str
    unit: str | None = field(repr=False)
    qualifier: Literal["remaining"] | None


@dataclass(frozen=True, slots=True)
class ValidatedAnnotations:
    """Output that passed whole-output checks. Failing steps are withheld."""

    contract_version: str
    steps: tuple[ResolvedStep, ...]
    portions: tuple[ResolvedPortion, ...]
    visible_rows: tuple[VisibleRow, ...]
    warnings: tuple[Literal["missing_steps"], ...]
    failures: tuple[RuleFailure, ...]

    def log_summary(self) -> dict[str, object]:
        return {
            "outcome": "validated",
            "contract_version": self.contract_version,
            "validator_version": VALIDATOR_VERSION,
            "steps": len(self.steps),
            "withheld_steps": [
                s.step_ref for s in self.steps if s.state is StepState.WITHHELD
            ],
            "visible_rows": len(self.visible_rows),
            "failures": [
                {
                    "rule": f.rule.value,
                    "step_ref": f.step_ref,
                    "portion_id": f.portion_id,
                }
                for f in self.failures
            ],
        }


ValidationOutcome = RejectedOutput | ValidatedAnnotations
