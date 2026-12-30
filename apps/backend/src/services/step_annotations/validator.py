"""Validate one target-step amount against its source snapshot."""

import copy
import json
import re
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any, NoReturn, cast

from .models import (
    CONTRACT_VERSION,
    WITHHOLDING_WARNINGS,
    AmountProvenance,
    EvidenceSpan,
    ReferenceType,
    RejectedOutput,
    RejectionCode,
    RejectionReason,
    Reminder,
    ResolvedStep,
    Role,
    Snapshot,
    SnapshotIngredient,
    SourceAmount,
    SourceEvidence,
    StepState,
    StepWarning,
    ValidatedAnnotations,
    ValidationOutcome,
    VisibleRow,
    parse_amount,
)
from .schema import OUTPUT_SCHEMA, schema_errors


_NUMBER = re.compile(
    r"(?<![\w./-])(?:(\d+)(?:\s+|-)(\d+/\d+)|"
    r"(\d+)?[\s-]*([¼½¾⅓⅔⅛⅜⅝⅞])|"
    r"(\d+(?:/\d+|\.\d+)?))(?![\w./-])"
)
_WRITTEN_AMOUNT = (
    r"(?<!\w)(?:(?:one|two|three|four|five|six)\s+and\s+a\s+"
    r"(?:half|third|quarter)|(?:one|two|three|four|five|six)[\s-]+"
    r"(?:halves|thirds|quarters|half|third|quarter)|"
    r"(?:a\s+)?(?:half|third|quarter))(?!\w)"
)
_RANGE_AMOUNT = (
    r"(?:\d+(?:\s+|-)\d+/\d+|(?:\d+[\s-]*)?[¼½¾⅓⅔⅛⅜⅝⅞]|"
    r"\d+/\d+|\d+(?:\.\d+)?|\.\d+|"
    r"(?:(?:one|two|three|four|five|six)\s+and\s+a\s+(?:half|third|quarter)|"
    r"(?:one|two|three|four|five|six)[\s-]+"
    r"(?:halves|thirds|quarters|eighths|half|third|quarter|eighth)|"
    r"(?:(?:a|an)\s+)?(?:half|third|quarter|eighth)|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|all)(?!\w))"
)
_WORDS = {
    "all": Fraction(1),
    "one": Fraction(1),
    "two": Fraction(2),
    "three": Fraction(3),
    "four": Fraction(4),
    "five": Fraction(5),
    "six": Fraction(6),
}
_WORD_FRACTIONS = {
    "half": Fraction(1, 2),
    "halves": Fraction(1, 2),
    "third": Fraction(1, 3),
    "thirds": Fraction(1, 3),
    "quarter": Fraction(1, 4),
    "quarters": Fraction(1, 4),
}
_VULGAR_FRACTIONS = {
    "¼": Fraction(1, 4),
    "½": Fraction(1, 2),
    "¾": Fraction(3, 4),
    "⅓": Fraction(1, 3),
    "⅔": Fraction(2, 3),
    "⅛": Fraction(1, 8),
    "⅜": Fraction(3, 8),
    "⅝": Fraction(5, 8),
    "⅞": Fraction(7, 8),
}


def _numbers_in_quote(quote: str) -> set[Fraction]:
    """Extract supported numeric literals, not their meaning in the recipe."""
    numbers: set[Fraction] = set()
    for match in _NUMBER.finditer(quote):
        try:
            whole, fraction, vulgar_whole, vulgar, number = match.groups()
            if whole is not None:
                numbers.add(Fraction(int(whole)) + parse_amount(fraction))
            elif vulgar is not None:
                numbers.add(
                    Fraction(int(vulgar_whole or "0")) + _VULGAR_FRACTIONS[vulgar]
                )
            else:
                numbers.add(parse_amount(number))
        except (ValueError, ZeroDivisionError):
            continue
    words = re.findall(r"[a-z]+", quote.casefold())
    index = 0
    while index < len(words):
        word = words[index]
        if (
            word in _WORDS
            and index + 3 < len(words)
            and words[index + 1 : index + 3] == ["and", "a"]
            and words[index + 3] in _WORD_FRACTIONS
        ):
            numbers.add(_WORDS[word] + _WORD_FRACTIONS[words[index + 3]])
            index += 4
        elif (
            word in _WORDS
            and index + 1 < len(words)
            and words[index + 1] in _WORD_FRACTIONS
        ):
            numbers.add(_WORDS[word] * _WORD_FRACTIONS[words[index + 1]])
            index += 2
        else:
            if word in _WORDS:
                numbers.add(_WORDS[word])
            if word in _WORD_FRACTIONS:
                numbers.add(_WORD_FRACTIONS[word])
            index += 1
    return numbers


def _fraction_in_quote(fraction: Fraction, basis: str, quote: str) -> bool:
    numbers = _numbers_in_quote(quote)
    if fraction in numbers:
        return True
    return (
        basis == "equal_split"
        and "equal" in quote.casefold()
        and fraction > 0
        and Fraction(1, 1) / fraction in numbers
    )


def _source_quote_error(
    source_steps: Mapping[str, str],
    target_index: int,
    entries: Sequence[Mapping[str, Any]],
    path: str,
    *,
    earlier_only: bool,
    distinct_occurrences: bool,
) -> RejectedOutput | None:
    quotes_by_step: dict[str, list[str]] = {}
    for index, entry in enumerate(entries):
        ref = entry["step_ref"]
        if ref not in source_steps:
            return _rejection(RejectionCode.REFERENCE, f"{path}[{index}].step_ref")
        step_index = int(ref[1:])
        if step_index > target_index or (earlier_only and step_index == target_index):
            return _rejection(RejectionCode.REFERENCE, f"{path}[{index}].step_ref")
        quotes_by_step.setdefault(ref, []).append(entry["quote"])
    for ref, quotes in quotes_by_step.items():
        starts = quote_starts(source_steps[ref], quotes)
        if any(start is None for start in starts):
            return _rejection(RejectionCode.EVIDENCE, path)
        if distinct_occurrences:
            spans = sorted(
                (start, start + len(quote))
                for start, quote in zip(starts, quotes, strict=True)
                if start is not None
            )
            if any(
                left[1] > right[0]
                for left, right in zip(spans, spans[1:], strict=False)
            ):
                return _rejection(RejectionCode.EVIDENCE, path)
    return None


def _validated_fraction(
    value: str | None, basis: str, quotes: Sequence[str]
) -> Fraction | None:
    if value is None:
        return None
    try:
        fraction = parse_amount(value)
    except (ValueError, ZeroDivisionError):
        return None
    if not 0 < fraction <= 1:
        return None
    if any(_fraction_in_quote(fraction, basis, quote) for quote in quotes):
        return fraction
    return None


def _source_amount(
    source: Mapping[str, Any], ingredient: SnapshotIngredient, path: str
) -> Fraction | RejectedOutput:
    try:
        amount = parse_amount(source["quantity"])
    except (ValueError, ZeroDivisionError):
        return _rejection(RejectionCode.AMOUNT, path)
    if source["basis"] == "explicit":
        if source["fraction"] is not None:
            return _rejection(RejectionCode.AMOUNT, path)
        numbers = _numbers_in_quote(source["quote"])
        if not numbers or (
            amount not in numbers and _range_matches(source["quote"], ingredient.unit)
        ):
            return _rejection(RejectionCode.AMOUNT, path, "source_incomplete")
        if amount not in numbers:
            return _rejection(RejectionCode.AMOUNT, path)
        if ingredient.unit and not re.search(
            rf"(?<!\w){re.escape(ingredient.unit)}s?(?!\w)",
            source["quote"],
            flags=re.IGNORECASE,
        ):
            return _rejection(RejectionCode.UNIT, path, "source_incomplete")
        if not re.search(
            rf"(?<!\w){re.escape(ingredient.name)}(?!\w)",
            source["quote"],
            flags=re.IGNORECASE,
        ):
            return _rejection(RejectionCode.AMOUNT, path, "source_incomplete")
        pattern = _literal_amount_pattern(ingredient)
        if pattern is not None and not any(
            _numbers_in_quote(match.group("amount")) == {amount}
            for match in pattern.finditer(source["quote"])
        ):
            return _rejection(RejectionCode.AMOUNT, path, "source_incomplete")
    else:
        factor = _validated_fraction(
            source["fraction"], source["basis"], [source["quote"]]
        )
        if (
            ingredient.quantity is None
            or factor is None
            or amount != ingredient.quantity * factor
        ):
            return _rejection(RejectionCode.AMOUNT, path)
    return amount


def _derive_step_amount(
    provenance: Mapping[str, Any],
    ingredient: SnapshotIngredient,
    target_step_ref: str,
    path: str,
) -> Fraction | RejectedOutput:
    basis = provenance["basis"]
    sources = provenance["source_amounts"]
    evidence = provenance["basis_evidence"]
    fraction = provenance["fraction"]
    source_path = f"{path}.provenance.source_amounts"
    if basis in {"fraction", "equal_split"}:
        factor = _validated_fraction(
            fraction, basis, [entry["quote"] for entry in evidence]
        )
        if sources or ingredient.quantity is None or factor is None:
            return _rejection(RejectionCode.AMOUNT, f"{path}.provenance")
        return ingredient.quantity * factor
    if fraction is not None or not sources:
        return _rejection(RejectionCode.AMOUNT, f"{path}.provenance")
    if basis == "remainder" and not any(
        entry["step_ref"] == target_step_ref for entry in evidence
    ):
        return _rejection(RejectionCode.EVIDENCE, f"{path}.provenance.basis_evidence")
    if basis == "explicit" and (
        evidence or any(source["step_ref"] != target_step_ref for source in sources)
    ):
        return _rejection(RejectionCode.REFERENCE, source_path)
    total = Fraction(0)
    for index, source in enumerate(sources):
        source_amount = _source_amount(source, ingredient, f"{source_path}[{index}]")
        if isinstance(source_amount, RejectedOutput):
            return source_amount
        total += source_amount
    if basis == "explicit":
        return total
    if basis == "remainder" and ingredient.quantity is not None:
        return ingredient.quantity - total
    return _rejection(RejectionCode.AMOUNT, f"{path}.provenance")


def _validate_total(
    item: Mapping[str, Any],
    ingredient: SnapshotIngredient,
    amount: Fraction,
    path: str,
) -> RejectedOutput | None:
    provenance = item["provenance"]
    if (
        item["reference_type"] != ReferenceType.RECIPE_TOTAL.value
        or provenance["fraction"] is not None
        or provenance["source_amounts"]
        or provenance["basis_evidence"]
    ):
        return _rejection(RejectionCode.LABEL, f"{path}.provenance")
    if ingredient.quantity is None or amount != ingredient.quantity:
        return _rejection(RejectionCode.AMOUNT, f"{path}.quantity")
    return None


def _literal_amount_pattern(ingredient: SnapshotIngredient) -> re.Pattern[str] | None:
    if not ingredient.name:
        return None
    unit = rf"{_unit_pattern(ingredient.unit)}\s+" if ingredient.unit else ""
    return re.compile(
        rf"(?P<amount>{_NUMBER.pattern}|{_WRITTEN_AMOUNT})\s+"
        rf"{unit}"
        rf"(?:of\s+(?:the\s+)?)?{re.escape(ingredient.name)}(?!\w|-(?![-\s]))",
        flags=re.IGNORECASE,
    )


def _omitted_literal_amount(
    provenance: Mapping[str, Any],
    ingredient: SnapshotIngredient,
    source_steps: Mapping[str, str],
    target_index: int,
) -> bool:
    basis = provenance["basis"]
    pattern = _literal_amount_pattern(ingredient)
    if basis not in {"explicit", "remainder"} or pattern is None:
        return False
    sources = provenance["source_amounts"]
    for ref, text in source_steps.items():
        index = int(ref[1:])
        if (basis == "explicit" and index != target_index) or (
            basis == "remainder" and index >= target_index
        ):
            continue
        quotes = [source["quote"] for source in sources if source["step_ref"] == ref]
        spans = [
            (start, start + len(quote))
            for quote, start in zip(quotes, quote_starts(text, quotes), strict=True)
            if start is not None
        ]
        used_spans: set[int] = set()
        for match in pattern.finditer(text):
            start, end = match.span("amount")
            span_index = next(
                (
                    index
                    for index, (left, right) in enumerate(spans)
                    if left <= start and end <= right
                ),
                None,
            )
            if span_index is None or span_index in used_spans:
                return True
            used_spans.add(span_index)
    return False


def _unit_pattern(unit: str) -> str:
    singular = unit[:-1] if unit.endswith("s") and not unit.endswith("ss") else unit
    return rf"{re.escape(singular)}s?"


def _range_pattern(unit: str | None) -> re.Pattern[str]:
    unit_pattern = _unit_pattern(unit) if unit else ""
    separator = r"(?:\s+(?:to|or|through)\s+|\s*[–—−-]\s*)"
    return re.compile(
        rf"(?<![\w./])(?P<range>"
        rf"(?:between\s+{_RANGE_AMOUNT}(?:\s+{unit_pattern})?\s+and\s+"
        rf"|{_RANGE_AMOUNT}(?:\s+{unit_pattern})?{separator})"
        rf"(?:(?:about|approximately|roughly)\s+)?{_RANGE_AMOUNT})"
        rf"(?![\d/]|[.]\d)",
        re.IGNORECASE,
    )


def _range_matches(text: str, unit: str | None) -> list[re.Match[str]]:
    return [
        match
        for match in _range_pattern(unit).finditer(text)
        if not re.fullmatch(
            r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)-"
            r"(?:\d+/\d+|[¼½¾⅓⅔⅛⅜⅝⅞]|half|third|quarter|eighth|eighths)",
            match.group("range"),
            re.IGNORECASE,
        )
        and not re.fullmatch(r"all\s+to\s+one", match.group("range"), re.IGNORECASE)
        and not (
            re.fullmatch(
                r"(?:half|a half|one half)\s+to\s+(?:one|1)",
                match.group("range"),
                re.IGNORECASE,
            )
            and re.match(
                r"\s+(?:bowl|pan|dish|plate|container)\b",
                text[match.end() :],
                re.IGNORECASE,
            )
        )
    ]


def _uncertain_amount_in_steps(
    provenance: Mapping[str, Any],
    ingredient: SnapshotIngredient,
    source_steps: Mapping[str, str],
    target_index: int,
) -> bool:
    cited_refs = {
        entry["step_ref"]
        for entry in provenance["source_amounts"] + provenance["basis_evidence"]
    }
    units = (
        r"(?:teaspoons?|tablespoons?|cups?|ounces?|pounds?|"
        r"tsp|tbsp|oz|lbs?|grams?|g|kg|milliliters?|ml|liters?|l)"
    )
    initial = (
        rf"(?<![\w./])(?:{_RANGE_AMOUNT}|an?)\s+"
        rf"(?:(?:heaped|heaping|level|rounded|scant)\s+)?{units}"
    )
    separator = r"(?:\s+(?:to|through)\s+|\s*[–—−]\s*|\s*(?<!\d)-\s*)"
    endpoint = (
        rf"(?:(?:about|approximately|roughly)\s+)?{_RANGE_AMOUNT}\s*{units}(?!\w)"
    )
    ingredient_name = rf"(?:of\s+(?:the\s+)?)?{re.escape(ingredient.name)}(?![\w-])"
    expanded_range = re.compile(
        rf"{initial}(?:\s+\([^)]{{1,40}}\))?{separator}{endpoint}|"
        rf"{initial}\s+{ingredient_name}{separator}{endpoint}"
        rf"(?:\s+{ingredient_name}|(?=\s*[.,;:!?]|$))|"
        rf"\bhalf\s+(?:a\s+)?{units}\s+to\s+(?:a|one)\s+{units}\b",
        re.IGNORECASE,
    )
    between_range = re.compile(
        rf"\bbetween\s+(?:{_RANGE_AMOUNT}|an?)\b[^.!?;]{{0,50}}?"
        rf"\band\s+(?:{_RANGE_AMOUNT}|an?)\b",
        re.IGNORECASE,
    )
    for ref, text in source_steps.items():
        index = int(ref[1:])
        if (
            index != target_index
            and ref not in cited_refs
            and not (provenance["basis"] == "remainder" and index < target_index)
        ):
            continue
        if (
            re.search(
                r"\b(?:or|alternatively|alternative|instead of|"
                r"up to|at most|at least|no more than)\b",
                text,
                re.IGNORECASE,
            )
            or between_range.search(text)
            or _range_matches(text, None)
            or _range_matches(text, ingredient.unit)
            or expanded_range.search(text)
        ):
            return True
    return False


def _obvious_prior_conflict(
    amount: Fraction,
    ingredient: SnapshotIngredient,
    source_steps: Mapping[str, str],
    target_index: int,
) -> bool:
    pattern = _literal_amount_pattern(ingredient)
    if ingredient.quantity is None or pattern is None:
        return False
    prior = Fraction(0)
    for ref, text in source_steps.items():
        if int(ref[1:]) >= target_index:
            continue
        for match in pattern.finditer(text):
            values = _numbers_in_quote(match.group("amount"))
            if len(values) == 1:
                prior += next(iter(values))
    return amount + prior > ingredient.quantity


def _target_literal_conflict(
    amount: Fraction, ingredient: SnapshotIngredient, target_text: str
) -> bool:
    pattern = _literal_amount_pattern(ingredient)
    if pattern is None:
        return False
    amounts = [
        _numbers_in_quote(match.group("amount"))
        for match in pattern.finditer(target_text)
    ]
    return (
        bool(amounts)
        and all(len(values) == 1 for values in amounts)
        and sum((next(iter(values)) for values in amounts), Fraction(0)) != amount
    )


def _validate_derived_amount(
    amount: Fraction,
    expected: Fraction,
    ingredient: SnapshotIngredient,
    source_steps: Mapping[str, str],
    target_index: int,
    basis: str,
    path: str,
) -> RejectedOutput | None:
    if expected < 0 or amount != expected:
        return _rejection(RejectionCode.AMOUNT, f"{path}.quantity")
    if ingredient.quantity is not None and ingredient.quantity < 0:
        return _rejection(RejectionCode.AMOUNT, f"{path}.quantity")
    if (
        (ingredient.quantity is not None and amount > ingredient.quantity)
        or (
            basis == "explicit"
            and _obvious_prior_conflict(amount, ingredient, source_steps, target_index)
        )
        or _target_literal_conflict(
            amount, ingredient, source_steps[f"s{target_index}"]
        )
    ):
        return _rejection(RejectionCode.AMOUNT, f"{path}.quantity", "source_conflict")
    return None


def _validate_provenance(
    item: Mapping[str, Any],
    ingredient: SnapshotIngredient,
    source_steps: Mapping[str, str],
    target_step_ref: str,
    path: str,
) -> RejectedOutput | None:
    provenance = item["provenance"]
    basis = provenance["basis"]
    sources = provenance["source_amounts"]
    basis_evidence = provenance["basis_evidence"]
    target_index = int(target_step_ref[1:])
    source_path = f"{path}.provenance.source_amounts"
    evidence_path = f"{path}.provenance.basis_evidence"
    for entries, entry_path, earlier_only, distinct in (
        (sources, source_path, basis == "remainder", True),
        (basis_evidence, evidence_path, False, False),
    ):
        error = _source_quote_error(
            source_steps,
            target_index,
            entries,
            entry_path,
            earlier_only=earlier_only,
            distinct_occurrences=distinct,
        )
        if error is not None:
            return error

    try:
        amount = parse_amount(item["quantity"])
    except (ValueError, ZeroDivisionError):
        return _rejection(RejectionCode.SCHEMA, f"{path}.quantity", "out_of_range")
    if item["unit"] != ingredient.unit:
        return _rejection(RejectionCode.UNIT, f"{path}.unit")
    if basis == "total":
        return _validate_total(item, ingredient, amount, path)
    if item["reference_type"] != ReferenceType.STEP_AMOUNT.value:
        return _rejection(RejectionCode.LABEL, f"{path}.reference_type")

    if basis in {"fraction", "equal_split"} and any(
        re.search(r"\b(?:remaining|remainder|rest|left)\b", entry["quote"], re.I)
        for entry in basis_evidence
    ):
        return _rejection(RejectionCode.AMOUNT, evidence_path, "source_conflict")
    expected = _derive_step_amount(provenance, ingredient, target_step_ref, path)
    if isinstance(expected, RejectedOutput):
        return expected
    if _uncertain_amount_in_steps(
        provenance, ingredient, source_steps, target_index
    ) or _omitted_literal_amount(provenance, ingredient, source_steps, target_index):
        return _rejection(RejectionCode.AMOUNT, source_path, "source_incomplete")
    return _validate_derived_amount(
        amount, expected, ingredient, source_steps, target_index, basis, path
    )


def quote_starts(text: str, quotes: Sequence[str]) -> list[int | None]:
    """Find each quote occurrence once, using Unicode code-point offsets."""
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


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object while rejecting duplicate keys at every nesting level."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> NoReturn:
    """Reject JavaScript constants such as NaN and Infinity."""
    raise ValueError("non-standard JSON constant")


def _rejection(
    code: RejectionCode, path: str, kind: str | None = None
) -> RejectedOutput:
    return RejectedOutput((RejectionReason(code, path, kind),))


def _validate_item(
    item: Mapping[str, Any],
    index: int,
    ingredients: Mapping[str, SnapshotIngredient],
    source_steps: Mapping[str, str],
    target_step_ref: str,
    seen_refs: set[str],
) -> RejectedOutput | None:
    ref = item["ingredient_ref"]
    path = f"$.items[{index}]"
    ingredient = ingredients.get(ref)
    if ingredient is None:
        return _rejection(RejectionCode.REFERENCE, f"{path}.ingredient_ref")
    if ref in seen_refs:
        return _rejection(RejectionCode.DUPLICATE_ITEM, path)
    seen_refs.add(ref)

    quotes = [entry["quote"] for entry in item["evidence"]]
    if any(
        start is None for start in quote_starts(source_steps[target_step_ref], quotes)
    ):
        return _rejection(RejectionCode.EVIDENCE, f"{path}.evidence")
    return _validate_provenance(item, ingredient, source_steps, target_step_ref, path)


def _validate_target_and_items(
    snapshot: Snapshot,
    target_step_ref: str,
    data: dict[str, Any],
    fallbacks: dict[str, str],
) -> RejectedOutput | None:
    source_steps = {step.ref: step.text for step in snapshot.steps}
    target = source_steps.get(target_step_ref)
    if target is None:
        return _rejection(RejectionCode.TARGET_STEP, "$.step_ref")
    if data["step_ref"] != target_step_ref:
        return _rejection(RejectionCode.TARGET_STEP, "$.step_ref")

    ingredients = {ingredient.ref: ingredient for ingredient in snapshot.ingredients}
    seen_refs: set[str] = set()
    for index, item in enumerate(data["items"]):
        rejection = _validate_item(
            item, index, ingredients, source_steps, target_step_ref, seen_refs
        )
        if rejection is not None:
            reason = rejection.reasons[0].kind
            if reason not in {"source_conflict", "source_incomplete"}:
                return rejection
            ingredient = ingredients[item["ingredient_ref"]]
            if ingredient.quantity_text is None:
                return rejection
            if ingredient.quantity is None or ingredient.quantity < 0:
                return _rejection(RejectionCode.AMOUNT, f"$.items[{index}].quantity")
            item["quantity"] = ingredient.quantity_text
            item["reference_type"] = ReferenceType.RECIPE_TOTAL.value
            item["provenance"] = {
                "basis": "total",
                "fraction": None,
                "basis_evidence": [],
                "source_amounts": [],
            }
            fallbacks[item["ingredient_ref"]] = reason

    return None


def _resolved_evidence(
    entries: list[dict[str, Any]], source_steps: Mapping[str, str]
) -> tuple[SourceEvidence, ...]:
    offsets: dict[str, list[int | None]] = {}
    for ref in {entry["step_ref"] for entry in entries}:
        quotes = [entry["quote"] for entry in entries if entry["step_ref"] == ref]
        offsets[ref] = quote_starts(source_steps[ref], quotes)
    positions = dict.fromkeys(offsets, 0)
    result = []
    for entry in entries:
        ref = entry["step_ref"]
        start = offsets[ref][positions[ref]]
        if start is None:
            raise RuntimeError("Validated provenance evidence is unavailable")
        positions[ref] += 1
        result.append(SourceEvidence(ref, EvidenceSpan(entry["quote"], start)))
    return tuple(result)


def _resolved_provenance(
    data: dict[str, Any], source_steps: Mapping[str, str]
) -> AmountProvenance:
    source_evidence = _resolved_evidence(data["source_amounts"], source_steps)
    return AmountProvenance(
        basis=data["basis"],
        fraction=data["fraction"],
        basis_evidence=_resolved_evidence(data["basis_evidence"], source_steps),
        source_amounts=tuple(
            SourceAmount(
                evidence=evidence,
                basis=source["basis"],
                quantity=source["quantity"],
                fraction=source["fraction"],
            )
            for source, evidence in zip(
                data["source_amounts"], source_evidence, strict=True
            )
        ),
    )


def validate_step_annotations(
    snapshot: Snapshot, output: object, *, target_step_ref: str
) -> ValidationOutcome:
    """Validate a single target-step response against the complete source snapshot.

    Invalid output rejects this step only. Callers must preserve other step results
    independently and may display values only from ``ValidatedAnnotations``.
    """
    errors = schema_errors(output, OUTPUT_SCHEMA)
    if errors:
        return RejectedOutput(
            tuple(
                RejectionReason(RejectionCode.SCHEMA, error.path, error.kind)
                for error in errors
            )
        )

    data = copy.deepcopy(cast(dict[str, Any], output))
    fallbacks: dict[str, str] = {}
    rejection = _validate_target_and_items(snapshot, target_step_ref, data, fallbacks)
    if rejection is not None:
        return rejection

    source_step = next(step for step in snapshot.steps if step.ref == target_step_ref)
    source_steps = {step.ref: step.text for step in snapshot.steps}
    ingredients = {ingredient.ref: ingredient for ingredient in snapshot.ingredients}
    warnings = tuple(StepWarning(warning) for warning in data["warnings"])
    reminders = tuple(
        Reminder(
            ingredient_ref=item["ingredient_ref"],
            role=Role(item["role"]),
            evidence=tuple(
                EvidenceSpan(entry["quote"], start)
                for entry, start in zip(
                    item["evidence"],
                    quote_starts(
                        source_step.text,
                        [evidence["quote"] for evidence in item["evidence"]],
                    ),
                    strict=True,
                )
                if start is not None
            ),
            provenance=_resolved_provenance(item["provenance"], source_steps),
            fallback_reason=fallbacks.get(item["ingredient_ref"]),
        )
        for item in data["items"]
    )
    state = (
        StepState.WITHHELD
        if WITHHOLDING_WARNINGS.intersection(warnings)
        else StepState.REFERENCED
        if reminders
        else StepState.NONE
    )
    rows: tuple[VisibleRow, ...] = ()
    if state is not StepState.WITHHELD:
        rows = tuple(
            VisibleRow(
                step_ref=target_step_ref,
                ingredient_ref=item["ingredient_ref"],
                quantity=(
                    ingredients[item["ingredient_ref"]].quantity_text or ""
                    if item["reference_type"] == ReferenceType.RECIPE_TOTAL.value
                    else str(parse_amount(item["quantity"]))
                ),
                unit=item["unit"],
                reference_type=ReferenceType(item["reference_type"]),
            )
            for item in data["items"]
        )
    resolved_step = ResolvedStep(
        step_ref=target_step_ref,
        state=state,
        warnings=warnings,
        reminders=reminders,
    )
    return ValidatedAnnotations(
        contract_version=CONTRACT_VERSION,
        target_step_ref=target_step_ref,
        steps=(resolved_step,),
        visible_rows=rows,
    )


def validate_step_annotations_json(
    snapshot: Snapshot, raw: str | bytes, *, target_step_ref: str
) -> ValidationOutcome:
    """Decode and validate raw JSON, rejecting malformed output explicitly."""
    try:
        output = json.loads(
            raw,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        return _rejection(RejectionCode.MALFORMED_JSON, "$")
    return validate_step_annotations(snapshot, output, target_step_ref=target_step_ref)
