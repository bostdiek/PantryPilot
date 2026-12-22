"""Deterministic validator for step ingredient annotation model output.

The model reads the recipe; this module never parses step wording. It checks that
an output is well formed, that quotes appear in the step, and that every amount
follows exactly from the listed quantities and the stated provenance, as the
v1 contract's Validation section defines. Arithmetic uses ``Fraction`` only.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Literal, NoReturn, cast

from .models import (
    CONTRACT_VERSION,
    QUANTITY_RULES,
    WITHHOLDING_WARNINGS,
    Basis,
    EvidenceSpan,
    FailureRule,
    RejectedOutput,
    RejectionCode,
    RejectionReason,
    Reminder,
    ResolvedPortion,
    ResolvedStep,
    Role,
    RuleFailure,
    Snapshot,
    SnapshotIngredient,
    StepState,
    StepWarning,
    ValidatedAnnotations,
    ValidationOutcome,
    VisibleRow,
    canonical,
    parse_amount,
)
from .schema import OUTPUT_SCHEMA, schema_errors


PortionKey = tuple[str, Fraction, str | None, Basis, Fraction | None, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class _Item:
    ingredient_ref: str
    portion_id: str
    role: Role
    stated: bool
    quantity: Fraction
    unit: str | None
    basis: Basis
    fraction: Fraction | None
    after_portions: tuple[str, ...]
    quotes: tuple[str, ...]

    @property
    def key(self) -> PortionKey:
        """A portion's identity, comparing amounts as exact rationals."""
        return (
            self.ingredient_ref,
            self.quantity,
            self.unit,
            self.basis,
            self.fraction,
            self.after_portions,
        )


@dataclass(frozen=True, slots=True)
class _Step:
    step_ref: str
    state: StepState
    items: tuple[_Item, ...]
    warnings: tuple[StepWarning, ...]


def _parse_item(data: Mapping[str, Any]) -> _Item:
    prov = data["provenance"]
    fraction = prov["fraction"]
    return _Item(
        ingredient_ref=data["ingredient_ref"],
        portion_id=data["portion_id"],
        role=Role(data["role"]),
        stated=data["stated"],
        quantity=Fraction(data["quantity"]),
        unit=data["unit"],
        basis=Basis(prov["basis"]),
        fraction=None if fraction is None else Fraction(fraction),
        after_portions=tuple(prov["after_portions"]),
        quotes=tuple(e["quote"] for e in data["evidence"]),
    )


def _parse_step(data: Mapping[str, Any]) -> _Step:
    return _Step(
        step_ref=data["step_ref"],
        state=StepState(data["state"]),
        items=tuple(_parse_item(i) for i in data["items"]),
        warnings=tuple(StepWarning(w) for w in data["warnings"]),
    )


# --- Evidence --------------------------------------------------------------


def quote_starts(text: str, quotes: Sequence[str]) -> list[int | None]:
    """Match each quote to the earliest occurrence of that text the item hasn't
    used yet, or None when none is left. Different quote texts may share a start.
    Offsets count Unicode code points, as Python string indexes do."""
    used: set[tuple[str, int]] = set()
    starts: list[int | None] = []
    for quote in quotes:
        start = text.find(quote)
        while (quote, start) in used:
            start = text.find(quote, start + 1)
        if start < 0:
            starts.append(None)
            continue
        used.add((quote, start))
        starts.append(start)
    return starts


def _evidence(items: Sequence[_Item], text: str) -> list[tuple[list[int | None], bool]]:
    """Each item's quote starts and whether it fails evidence: a quote missing
    from the step, or one overlapping an earlier item of the same ingredient in
    the step. A portion repeated in the step is a portion error, not an overlap."""
    spans: dict[str, list[tuple[int, int]]] = {}
    seen: set[str] = set()
    result = []
    for item in items:
        starts = quote_starts(text, item.quotes)
        # Quotes that were found still claim their text, even if another
        # quote in the same item is missing.
        mine = [
            (s, s + len(q))
            for s, q in zip(starts, item.quotes, strict=True)
            if s is not None
        ]
        prior = spans.setdefault(item.ingredient_ref, [])
        overlap = item.portion_id not in seen and any(
            a < d and c < b for a, b in mine for c, d in prior
        )
        seen.add(item.portion_id)
        prior.extend(mine)
        result.append((starts, None in starts or overlap))
    return result


# --- Quantities ------------------------------------------------------------


def _unused_operand(item: _Item) -> bool:
    """Provenance fields a basis doesn't use must be empty."""
    uses_fraction = item.basis in (Basis.FRACTION, Basis.EQUAL_SPLIT)
    if (item.fraction is not None) != uses_fraction:
        return True
    return item.basis is not Basis.REMAINDER and bool(item.after_portions)


def _derived_quantity(
    item: _Item, listed: Fraction, declared: Mapping[str, _Item]
) -> Fraction | None:
    """The amount the provenance implies, or None when it can't be derived."""
    if item.basis is Basis.TOTAL:
        return listed
    if item.basis in (Basis.FRACTION, Basis.EQUAL_SPLIT) and item.fraction is not None:
        return listed * item.fraction
    if item.basis is Basis.REMAINDER and all(
        p in declared for p in item.after_portions
    ):
        used = (declared[p].quantity for p in item.after_portions)
        return listed - sum(used, Fraction(0))
    return None


def _arithmetic_error(
    item: _Item, ingredient: SnapshotIngredient, declared: Mapping[str, _Item]
) -> bool:
    if item.unit != ingredient.unit:
        return True
    if ingredient.quantity is None or _unused_operand(item):
        return True
    if item.basis is Basis.EXPLICIT:
        # An explicit amount is one the step states, so its first item is stated.
        return not item.stated
    expected = _derived_quantity(item, ingredient.quantity, declared)
    return expected is None or expected != item.quantity


def _state_error(step: _Step) -> bool:
    withholding = bool(WITHHOLDING_WARNINGS.intersection(step.warnings))
    if (step.state is StepState.WITHHELD) != withholding:
        return True
    if step.state is StepState.NONE:
        return bool(step.items)
    if step.state is StepState.ADD:
        return all(i.stated for i in step.items)
    if step.state is StepState.ALREADY_PRESENT:
        return not step.items or not all(i.stated for i in step.items)
    return False


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object while rejecting duplicate keys at every nesting level."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> NoReturn:
    """Reject JavaScript constants such as NaN and Infinity."""
    raise ValueError("non-standard JSON constant")


# --- Ledger ----------------------------------------------------------------


@dataclass(slots=True)
class _Ledger:
    """Portions in declaration order, their failures, and recorded failures."""

    ingredients: Mapping[str, SnapshotIngredient]
    declared: dict[str, _Item] = field(default_factory=dict)
    failed: dict[str, FailureRule] = field(default_factory=dict)
    failed_at: dict[str, str] = field(default_factory=dict)
    own_failures: dict[str, FailureRule] = field(default_factory=dict)
    accepted: set[str] = field(default_factory=set)
    failures: list[RuleFailure] = field(default_factory=list)

    def report(self, rule: FailureRule, step_ref: str, ref: str | None) -> None:
        self.failures.append(RuleFailure(rule, step_ref, ref))

    def fail_portion(self, pid: str, step_ref: str) -> None:
        """Fail a contradicted portion and every remainder declared on it so far.
        Failures apply forward only; steps already checked stay as they were."""
        for portion_id, item in self.declared.items():
            if portion_id != pid and pid not in item.after_portions:
                continue
            failure = self._current_failure(portion_id)
            if failure is None or failure is FailureRule.EVIDENCE:
                failure = FailureRule.PORTION
                self.own_failures[portion_id] = failure
            self.failed[portion_id] = failure
            self.failed_at.setdefault(portion_id, step_ref)

    def inherited_failure(self, item: _Item) -> FailureRule | None:
        """The first quantity failure among the portions a remainder subtracts,
        otherwise evidence if any of them failed."""
        found = [self.failed[p] for p in item.after_portions if p in self.failed]
        quantity = (f for f in found if f in QUANTITY_RULES)
        return next(quantity, found[0] if found else None)

    def _current_failure(self, pid: str) -> FailureRule | None:
        own = self.own_failures.get(pid)
        item = self.declared[pid]
        inherited = (
            self.inherited_failure(item) if item.basis is Basis.REMAINDER else None
        )
        if inherited in QUANTITY_RULES and own in (None, FailureRule.EVIDENCE):
            return inherited
        return own or inherited

    def _refresh_failure(self, pid: str, step_ref: str) -> None:
        failure = self._current_failure(pid)
        if failure is not None:
            self.failed[pid] = failure
            self.failed_at.setdefault(pid, step_ref)

    def remainder_error(self, item: _Item) -> bool:
        """A remainder subtracts every earlier portion of its ingredient exactly
        once, in order. Only earlier portions qualify, so there are no cycles."""
        if item.basis is not Basis.REMAINDER:
            return False
        earlier = tuple(
            p
            for p, it in self.declared.items()
            if it.ingredient_ref == item.ingredient_ref
        )
        return item.after_portions != earlier

    def over_allocated(self, ref: str) -> bool:
        listed = self.ingredients[ref].quantity
        allocated = sum(
            (it.quantity for it in self.declared.values() if it.ingredient_ref == ref),
            Fraction(0),
        )
        return listed is not None and allocated > listed

    def check_reuse(self, item: _Item, step_ref: str) -> None:
        pid = item.portion_id
        if self.declared[pid].key != item.key:
            self.report(FailureRule.PORTION, step_ref, pid)
            self.fail_portion(pid, step_ref)
        elif (failure := self.failed.get(pid)) is not None:
            # Reusing a rejected portion would show the rejected amount.
            self.report(failure, step_ref, pid)

    def declare(self, item: _Item, bad_evidence: bool, step_ref: str) -> None:
        """Record a new portion. A failed claim stays recorded as claimed, so it
        still counts toward allocations and later remainders."""
        pid, ref = item.portion_id, item.ingredient_ref
        rule: FailureRule | None = None
        inherited: FailureRule | None = None
        if self.remainder_error(item):
            rule = FailureRule.REMAINDER_DEPENDENCIES
        elif _arithmetic_error(item, self.ingredients[ref], self.declared):
            rule = FailureRule.ARITHMETIC
        else:
            inherited = self.inherited_failure(item)
            rule = inherited
        self.declared[pid] = item
        # Once an ingredient is over its total, every later new allocation of
        # it overflows too.
        if rule is None and self.over_allocated(ref):
            rule = FailureRule.OVER_ALLOCATION
        if rule is not None:
            if inherited is None:
                self.own_failures[pid] = rule
            self._refresh_failure(pid, step_ref)
            self.report(rule, step_ref, pid)
        elif bad_evidence:
            self.own_failures[pid] = FailureRule.EVIDENCE
            self._refresh_failure(pid, step_ref)
        else:
            self.accepted.add(pid)

    def check_step(self, step: _Step, text: str) -> list[list[int | None]]:
        """Run every check on one step and return each item's quote starts."""
        ref = step.step_ref
        if _state_error(step):
            self.report(FailureRule.STATE, ref, None)
        pids = [i.portion_id for i in step.items]
        if len(pids) != len(set(pids)):
            self.report(FailureRule.PORTION, ref, None)
        evidence = _evidence(step.items, text)
        for item, (_, bad_evidence) in zip(step.items, evidence, strict=True):
            if bad_evidence:
                self.report(FailureRule.EVIDENCE, ref, item.portion_id)
            if item.portion_id in self.declared:
                self.check_reuse(item, ref)
            else:
                self.declare(item, bad_evidence, ref)
        return [starts for starts, _ in evidence]


# --- Resolution ------------------------------------------------------------


def _withholding_codes(rules: Iterable[FailureRule]) -> list[StepWarning]:
    rules = set(rules)
    codes = []
    if rules & QUANTITY_RULES:
        codes.append(StepWarning.QUANTITY_CONFLICT)
    if rules & {FailureRule.EVIDENCE, FailureRule.STATE}:
        codes.append(StepWarning.INVALID_INPUT)
    return codes


def _resolve_step(
    step: _Step, starts: list[list[int | None]], rules: list[FailureRule]
) -> ResolvedStep:
    warnings = list(step.warnings)
    warnings += [c for c in _withholding_codes(rules) if c not in warnings]
    reminders = tuple(
        Reminder(
            portion_id=item.portion_id,
            ingredient_ref=item.ingredient_ref,
            role=item.role,
            stated=item.stated,
            evidence=tuple(
                EvidenceSpan(q, s)
                for q, s in zip(item.quotes, item_starts, strict=True)
            ),
        )
        for item, item_starts in zip(step.items, starts, strict=True)
    )
    return ResolvedStep(
        step_ref=step.step_ref,
        state=StepState.WITHHELD if rules else step.state,
        warnings=tuple(warnings),
        model_state=step.state,
        reminders=reminders,
    )


def _visible_rows(
    steps: Sequence[ResolvedStep], declared: Mapping[str, _Item]
) -> tuple[VisibleRow, ...]:
    """The unstated reminders on steps that stay ``add`` after validation."""
    return tuple(
        VisibleRow(
            step_ref=step.step_ref,
            ingredient_ref=portion.ingredient_ref,
            portion_id=r.portion_id,
            quantity=canonical(portion.quantity),
            unit=portion.unit,
            qualifier="remaining" if portion.basis is Basis.REMAINDER else None,
        )
        for step in steps
        if step.state is StepState.ADD
        for r in step.reminders
        if not r.stated
        for portion in (declared[r.portion_id],)
    )


def _whole_output_reasons(
    snapshot: Snapshot, output: Mapping[str, Any]
) -> list[RejectionReason]:
    reasons = []
    expected = [s.ref for s in snapshot.steps]
    if [s["step_ref"] for s in output["steps"]] != expected:
        reasons.append(RejectionReason(RejectionCode.STEP_LIST, "$.steps"))
    refs = {i.ref for i in snapshot.ingredients}
    reasons += [
        RejectionReason(
            RejectionCode.REFERENCE, f"$.steps[{s}].items[{i}].ingredient_ref"
        )
        for s, step in enumerate(output["steps"])
        for i, item in enumerate(step["items"])
        if item["ingredient_ref"] not in refs
    ]
    return reasons


def _amount_reasons(output: Mapping[str, Any]) -> list[RejectionReason]:
    """Amounts that match the schema pattern but can't become a ``Fraction``,
    such as numbers past Python's integer digit limit."""
    reasons = []
    for s, step in enumerate(output["steps"]):
        for i, item in enumerate(step["items"]):
            amounts = (
                ("quantity", item["quantity"]),
                ("provenance.fraction", item["provenance"]["fraction"]),
            )
            for name, value in amounts:
                try:
                    if value is not None:
                        parse_amount(value)
                except ValueError:
                    path = f"$.steps[{s}].items[{i}].{name}"
                    reasons.append(
                        RejectionReason(RejectionCode.SCHEMA, path, "out_of_range")
                    )
    return reasons


def validate_step_annotations(snapshot: Snapshot, output: object) -> ValidationOutcome:
    """Validate a decoded model output against its source snapshot.

    Returns ``RejectedOutput`` for a schema failure (including an amount too
    large to represent), a step list that isn't the
    snapshot's steps in order, or an unknown ingredient ref. Otherwise returns
    ``ValidatedAnnotations`` in which every step that fails a check is withheld
    with ``quantity_conflict`` or ``invalid_input``.
    """
    errors = schema_errors(output, OUTPUT_SCHEMA)
    if errors:
        return RejectedOutput(
            tuple(RejectionReason(RejectionCode.SCHEMA, e.path, e.kind) for e in errors)
        )
    data = cast(dict[str, Any], output)
    reasons = _amount_reasons(data) or _whole_output_reasons(snapshot, data)
    if reasons:
        return RejectedOutput(tuple(reasons))

    texts = {s.ref: s.text for s in snapshot.steps}
    ledger = _Ledger({i.ref: i for i in snapshot.ingredients})
    steps = []
    for step in (_parse_step(s) for s in data["steps"]):
        before = len(ledger.failures)
        starts = ledger.check_step(step, texts[step.step_ref])
        rules = [f.rule for f in ledger.failures[before:]]
        steps.append(_resolve_step(step, starts, rules))

    portions = tuple(
        ResolvedPortion(
            id=pid,
            ingredient_ref=item.ingredient_ref,
            quantity=item.quantity,
            unit=item.unit,
            source=item.basis,
            failure=ledger.failed.get(pid),
            failed_at_step=ledger.failed_at.get(pid),
        )
        for pid, item in ledger.declared.items()
        if pid in ledger.accepted
    )
    case_warnings = cast(tuple[Literal["missing_steps"], ...], tuple(data["warnings"]))
    return ValidatedAnnotations(
        contract_version=CONTRACT_VERSION,
        steps=tuple(steps),
        portions=portions,
        visible_rows=_visible_rows(steps, ledger.declared),
        warnings=case_warnings,
        failures=tuple(ledger.failures),
    )


def validate_step_annotations_json(
    snapshot: Snapshot, raw: str | bytes
) -> ValidationOutcome:
    """Decode a raw model response, then validate it. Undecodable input is a
    ``malformed_json`` rejection, never an empty result."""
    try:
        output = json.loads(
            raw,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        return RejectedOutput((RejectionReason(RejectionCode.MALFORMED_JSON, "$"),))
    return validate_step_annotations(snapshot, output)
