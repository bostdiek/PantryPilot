"""Contract tests for the shared step ingredient annotation examples.

The examples live outside the backend package so the frontend can read them too.
"""

import copy
import hashlib
import json
import random
import re
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict

from services.step_annotations import (
    RejectedOutput,
    ValidatedAnnotations,
    parse_snapshot,
    validate_step_annotations,
)


_CONTRACT_SUBDIR = Path("contracts") / "step-ingredient-annotations"
# The backend dev container mounts only apps/backend, so search upward and skip
# below when the shared folder is absent.
CONTRACT_DIR = next(
    (
        parent / _CONTRACT_SUBDIR
        for parent in Path(__file__).resolve().parents
        if (parent / _CONTRACT_SUBDIR).is_dir()
    ),
    _CONTRACT_SUBDIR,
)
SCHEMA_DIR = CONTRACT_DIR / "schemas"
EXAMPLES_PATH = CONTRACT_DIR / "examples" / "v1.json"
OUTPUTS_PATH = CONTRACT_DIR / "examples" / "v1-outputs.json"

WITHHOLDING_WARNINGS = {
    "ambiguous_allocation",
    "ambiguous_identity",
    "quantity_conflict",
    "invalid_input",
}
CANONICAL_RATIONAL = re.compile(r"^(0|[1-9][0-9]*)(/[1-9][0-9]*)?$")


def _is_canonical(value: str) -> bool:
    """An integer, or a reduced fraction with a denominator above 1."""
    if not CANONICAL_RATIONAL.match(value):
        return False
    number = Fraction(value)
    expected = (
        str(number.numerator)
        if number.denominator == 1
        else f"{number.numerator}/{number.denominator}"
    )
    return value == expected


if not CONTRACT_DIR.is_dir():  # pragma: no cover - only outside a full checkout
    pytest.skip(f"contract folder not found at {CONTRACT_DIR}", allow_module_level=True)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Span(_Strict):
    quote: str
    start: int


class Reminder(_Strict):
    portion_id: str
    role: Literal["prepare", "use"]
    stated: bool
    evidence: list[Span]


class StepResult(_Strict):
    step_ref: str
    state: Literal["add", "already_present", "withheld", "none"]
    reminders: list[Reminder]
    warnings: list[str]


class Portion(_Strict):
    id: str
    ingredient_ref: str
    quantity: str
    unit: str | None
    source: Literal["total", "explicit", "fraction", "equal_split", "remainder"]


class VisibleRow(_Strict):
    step_ref: str
    ingredient_ref: str
    portion_id: str
    quantity: str
    unit: str | None
    qualifier: Literal["remaining"] | None


class Expected(_Strict):
    case_warnings: list[Literal["missing_steps"]]
    portions: list[Portion]
    steps: list[StepResult]
    visible_rows: list[VisibleRow]


class Review(_Strict):
    status: Literal["draft-ai-authored", "owner-reviewed"]
    notes: str | None


class Case(_Strict):
    id: str
    band: Literal["easy", "grounding", "hard", "negative", "embedded_directive"]
    scenarios: list[str]
    snapshot: dict[str, Any]
    snapshot_sha256: str
    expected: Expected
    review: Review


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


_TYPE_CHECKS: dict[str, Any] = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _string_errors(value: str, schema: dict[str, Any], path: str) -> list[str]:
    errors = []
    # ECMAScript `$` never matches before a trailing newline; Python's does.
    pattern = schema.get("pattern")
    if pattern is not None and not re.search(pattern.replace("$", r"\Z"), value):
        errors.append(f"{path}: {value!r} does not match {schema['pattern']}")
    if len(value) < schema.get("minLength", 0):
        errors.append(f"{path}: shorter than minLength")
    return errors


def _array_errors(value: list[Any], schema: dict[str, Any], path: str) -> list[str]:
    errors = []
    if len(value) < schema.get("minItems", 0):
        errors.append(f"{path}: fewer than minItems")
    for i, item in enumerate(value):
        errors += _validate(item, schema.get("items", {}), f"{path}[{i}]")
    return errors


def _object_errors(
    value: dict[str, Any], schema: dict[str, Any], path: str
) -> list[str]:
    props = schema.get("properties", {})
    errors = [
        f"{path}: missing {key}"
        for key in schema.get("required", [])
        if key not in value
    ]
    if schema.get("additionalProperties") is False:
        errors += [f"{path}: unexpected {key}" for key in value.keys() - props.keys()]
    for key, sub in props.items():
        if key in value:
            errors += _validate(value[key], sub, f"{path}.{key}")
    return errors


def _validate(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate against the JSON Schema subset the contract schemas use."""
    types = schema.get("type")
    if types is not None:
        allowed = types if isinstance(types, list) else [types]
        if not any(_TYPE_CHECKS[t](instance) for t in allowed):
            return [f"{path}: expected {allowed}, got {instance!r}"]
    errors = []
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in {schema['enum']}")
    if isinstance(instance, str):
        errors += _string_errors(instance, schema, path)
    elif isinstance(instance, list):
        errors += _array_errors(instance, schema, path)
    elif isinstance(instance, dict):
        errors += _object_errors(instance, schema, path)
    return errors


def _strict_subset_violations(schema: Any, path: str = "$") -> list[str]:
    """Every object must require all its properties and forbid extras."""
    found: list[str] = []
    if isinstance(schema, dict):
        if "properties" in schema:
            if set(schema.get("required", [])) != set(schema["properties"]):
                found.append(f"{path}: not all properties required")
            if schema.get("additionalProperties") is not False:
                found.append(f"{path}: additionalProperties not false")
        for unsupported in ("oneOf", "anyOf", "allOf", "$ref", "if"):
            if unsupported in schema:
                found.append(f"{path}: uses {unsupported}")
        for key, value in schema.items():
            found += _strict_subset_violations(value, f"{path}.{key}")
    elif isinstance(schema, list):
        for i, value in enumerate(schema):
            found += _strict_subset_violations(value, f"{path}[{i}]")
    return found


DOC = _load(EXAMPLES_PATH)
CASES = [Case.model_validate(c) for c in DOC["cases"]]
SNAPSHOT_SCHEMA = _load(SCHEMA_DIR / "snapshot.v1.schema.json")


def test_examples_cover_the_dev_cases_without_claiming_approval() -> None:
    assert [c.id for c in CASES] == [f"{i:02d}" for i in range(1, 37)]
    assert DOC["set"] == "dev"
    assert DOC["heldout"]["status"] == "not-registered"
    # Widening this set needs the recipe owner's review, not just an edit.
    assert DOC["review_summary"]["status"] == "partially-owner-reviewed"
    assert {c.id for c in CASES if c.review.status == "owner-reviewed"} == {
        "06",
        "08",
        "09",
        "14",
        "16",
        "20",
        "22",
        "23",
        "28",
    }
    assert sum(len(c.expected.visible_rows) for c in CASES) > 0
    assert {c.band for c in CASES} == {
        "easy",
        "grounding",
        "hard",
        "negative",
        "embedded_directive",
    }


@pytest.mark.parametrize("name", ["snapshot.v1", "output-quantity.v1"])
def test_schemas_stay_inside_strict_structured_output_subset(name: str) -> None:
    schema = _load(SCHEMA_DIR / f"{name}.schema.json")
    assert _strict_subset_violations(schema) == []


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_case_snapshot_matches_schema_and_hash(case: Case) -> None:
    assert _validate(case.snapshot, SNAPSHOT_SCHEMA) == []
    canonical = json.dumps(
        case.snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert hashlib.sha256(canonical.encode()).hexdigest() == case.snapshot_sha256
    ingredients = case.snapshot["ingredients"]
    steps = case.snapshot["steps"]
    assert [i["ref"] for i in ingredients] == [
        f"i{n}" for n in range(1, len(ingredients) + 1)
    ]
    assert [s["ref"] for s in steps] == [f"s{n}" for n in range(1, len(steps) + 1)]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_expected_result_is_consistent_with_its_snapshot(case: Case) -> None:
    ingredients = {i["ref"]: i for i in case.snapshot["ingredients"]}
    step_text = {s["ref"]: s["text"] for s in case.snapshot["steps"]}
    expected = case.expected
    portions = {p.id: p for p in expected.portions}

    assert [s.step_ref for s in expected.steps] == list(step_text)
    assert ("missing_steps" in expected.case_warnings) == (not step_text)

    for portion in expected.portions:
        assert portion.ingredient_ref in ingredients
        assert _is_canonical(portion.quantity), portion
        assert portion.unit == ingredients[portion.ingredient_ref]["unit"]

    for ref, ingredient in ingredients.items():
        allocated = sum(
            (
                Fraction(p.quantity)
                for p in portions.values()
                if p.ingredient_ref == ref
            ),
            start=Fraction(0),
        )
        if allocated:
            assert ingredient["quantity"] is not None
            assert allocated <= Fraction(ingredient["quantity"]), ref

    used_portions: set[str] = set()
    for step in expected.steps:
        text = step_text[step.step_ref]
        withholding = WITHHOLDING_WARNINGS & set(step.warnings)
        assert (step.state == "withheld") == bool(withholding), step
        if step.state == "none":
            assert step.reminders == []
        if step.state == "add":
            assert any(not r.stated for r in step.reminders)
        if step.state == "already_present":
            assert step.reminders and all(r.stated for r in step.reminders)
        for reminder in step.reminders:
            assert reminder.portion_id in portions
            used_portions.add(reminder.portion_id)
            quotes = [span.quote for span in reminder.evidence]
            assert [span.start for span in reminder.evidence] == _occurrences(
                text, quotes
            )

    assert used_portions == set(portions)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_visible_rows_are_the_unstated_reminders_on_add_steps(case: Case) -> None:
    portions = {p.id: p for p in case.expected.portions}
    derived = [
        VisibleRow(
            step_ref=step.step_ref,
            ingredient_ref=portions[r.portion_id].ingredient_ref,
            portion_id=r.portion_id,
            quantity=portions[r.portion_id].quantity,
            unit=portions[r.portion_id].unit,
            qualifier="remaining"
            if portions[r.portion_id].source == "remainder"
            else None,
        )
        for step in case.expected.steps
        if step.state == "add"
        for r in step.reminders
        if not r.stated
    ]
    assert case.expected.visible_rows == derived
    assert all(_is_canonical(row.quantity) for row in derived)


def test_canonical_quantities_are_reduced() -> None:
    assert all(_is_canonical(v) for v in ("0", "1", "3/4", "12"))
    assert not any(_is_canonical(v) for v in ("2/4", "1/1", "0/1", "0.5", "01"))


def test_evidence_offsets_count_unicode_code_points() -> None:
    case = next(c for c in CASES if c.id == "36")
    text = case.snapshot["steps"][0]["text"]
    span = case.expected.steps[0].reminders[0].evidence[0]
    assert span.quote == "olive oil"
    assert span.start == 11
    assert text[span.start :].startswith(span.quote)
    # JavaScript string indexes count UTF-16 code units, which put it at 12.
    assert len(text[: span.start].encode("utf-16-le")) // 2 == 12


def test_withheld_step_keeps_its_known_allocation_for_a_later_remainder() -> None:
    case = next(c for c in CASES if c.id == "31")
    assert [s.state for s in case.expected.steps] == ["withheld", "add", "withheld"]
    assert [r.portion_id for r in case.expected.steps[0].reminders] == ["p1"]
    assert [
        (r.step_ref, r.quantity, r.unit, r.qualifier)
        for r in case.expected.visible_rows
    ] == [("s2", "3/4", "cup", "remaining")]


def test_preparation_and_later_use_share_one_portion() -> None:
    for case_id in ("06", "18"):
        case = next(c for c in CASES if c.id == case_id)
        rows = case.expected.visible_rows
        assert len(case.expected.portions) == 1
        assert [r.step_ref for r in rows] == ["s1", "s2"]
        assert {r.portion_id for r in rows} == {case.expected.portions[0].id}


@pytest.mark.parametrize(
    ("case_id", "states", "visible"),
    [
        ("09", ["add"], [("s1", "1", "stick")]),
        (
            "16",
            ["add", "add"],
            [("s1", "1", "cup"), ("s1", "1/4", "tsp"), ("s2", "1", "cup")],
        ),
        ("20", ["already_present", "withheld"], []),
        ("23", ["add"], [("s1", "1", "tbsp")]),
    ],
)
def test_owner_reviewed_policy_cases(
    case_id: str, states: list[str], visible: list[tuple[str, str, str]]
) -> None:
    case = next(c for c in CASES if c.id == case_id)
    assert case.review.status == "owner-reviewed"
    assert [s.state for s in case.expected.steps] == states
    assert [
        (r.step_ref, r.quantity, r.unit) for r in case.expected.visible_rows
    ] == visible


def _quote_starts(text: str, quotes: list[str]) -> list[int | None]:
    """Match each quote to the earliest occurrence of that text the item hasn't
    used yet, or None when none is left. Different quote texts may start at
    the same offset."""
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


def _occurrences(text: str, quotes: list[str]) -> list[int] | None:
    starts = _quote_starts(text, quotes)
    return None if None in starts else [s for s in starts if s is not None]


RULE_LABELS = (
    "reference",
    "step_list",
    "evidence",
    "arithmetic",
    "over_allocation",
    "remainder_dependencies",
    "state",
    "portion",
)


def _remainder_error(item: dict[str, Any], recorded: list[tuple[str, str]]) -> bool:
    """A remainder subtracts every earlier portion of its ingredient exactly once.
    Only earlier portions qualify, so remainder dependencies can't form a cycle."""
    prov = item["provenance"]
    if prov["basis"] != "remainder":
        return False
    earlier = [p for r, p in recorded if r == item["ingredient_ref"]]
    return bool(prov["after_portions"] != list(dict.fromkeys(earlier)))


def _unused_operand(item: dict[str, Any]) -> bool:
    """Provenance fields a basis doesn't use must be empty."""
    prov = item["provenance"]
    uses_fraction = prov["basis"] in ("fraction", "equal_split")
    if (prov["fraction"] is not None) != uses_fraction:
        return True
    return prov["basis"] != "remainder" and bool(prov["after_portions"])


def _derived_quantity(
    item: dict[str, Any], listed: Fraction, declared: dict[str, dict[str, Any]]
) -> Fraction | None:
    """The amount the provenance implies, or None when it can't be derived."""
    prov = item["provenance"]
    if prov["basis"] == "total":
        return listed
    if prov["basis"] in ("fraction", "equal_split") and prov["fraction"] is not None:
        return listed * Fraction(prov["fraction"])
    if prov["basis"] == "remainder" and all(
        p in declared for p in prov["after_portions"]
    ):
        used = (Fraction(declared[p]["quantity"]) for p in prov["after_portions"])
        return listed - sum(used, Fraction(0))
    return None


def _arithmetic_error(
    item: dict[str, Any],
    ingredient: dict[str, Any],
    declared: dict[str, dict[str, Any]],
) -> bool:
    if item["unit"] != ingredient["unit"]:
        return True
    if ingredient["quantity"] is None or _unused_operand(item):
        return True
    if item["provenance"]["basis"] == "explicit":
        # An explicit amount is one the step states, so its first item is stated.
        return not item["stated"]
    expected = _derived_quantity(item, Fraction(ingredient["quantity"]), declared)
    return expected is None or expected != Fraction(item["quantity"])


def _portion_key(item: dict[str, Any]) -> tuple[Any, ...]:
    """A portion's identity, comparing amounts as exact rationals."""
    prov = item["provenance"]
    fraction = prov["fraction"]
    return (
        item["ingredient_ref"],
        Fraction(item["quantity"]),
        item["unit"],
        prov["basis"],
        None if fraction is None else Fraction(fraction),
        tuple(prov["after_portions"]),
    )


def _state_error(step: dict[str, Any]) -> bool:
    items, state = step["items"], step["state"]
    if (state == "withheld") != bool(WITHHOLDING_WARNINGS & set(step["warnings"])):
        return True
    if state == "none":
        return bool(items)
    if state == "add":
        return not any(not i["stated"] for i in items)
    if state == "already_present":
        return not items or not all(i["stated"] for i in items)
    return False


def _fail_portion(
    pid: str, declared: dict[str, dict[str, Any]], failed: dict[str, str]
) -> None:
    """Fail a contradicted portion and every remainder declared on it so far.
    Failures apply forward only; steps already accepted stay accepted."""
    pending = [pid]
    while pending:
        current = pending.pop()
        # A conflict is a quantity failure, so it outranks an evidence failure.
        if failed.get(current, "evidence") == "evidence":
            failed[current] = "portion"
        pending.extend(
            d
            for d, it in declared.items()
            if current in it["provenance"]["after_portions"]
            and failed.get(d, "evidence") == "evidence"
        )


def _check_reuse(
    item: dict[str, Any],
    declared: dict[str, dict[str, Any]],
    failed: dict[str, str],
    errors: dict[str, list[str]],
) -> None:
    pid = item["portion_id"]
    if _portion_key(declared[pid]) != _portion_key(item):
        errors["portion"].append(pid)
        _fail_portion(pid, declared, failed)
    elif pid in failed:
        # Reusing a rejected portion would show the rejected amount.
        errors[failed[pid]].append(pid)


def _inherited_failure(item: dict[str, Any], failed: dict[str, str]) -> str | None:
    """The failure a remainder inherits: the first quantity failure among the
    portions it subtracts, otherwise evidence if any of them failed."""
    found = [failed[p] for p in item["provenance"]["after_portions"] if p in failed]
    return next((f for f in found if f != "evidence"), found[0] if found else None)


def _check_item(
    item: dict[str, Any],
    bad_evidence: bool,
    case: "Case",
    declared: dict[str, dict[str, Any]],
    recorded: list[tuple[str, str]],
    failed: dict[str, str],
    errors: dict[str, list[str]],
) -> None:
    ref, pid = item["ingredient_ref"], item["portion_id"]
    ingredients = {i["ref"]: i for i in case.snapshot["ingredients"]}
    if bad_evidence:
        errors["evidence"].append(pid)
    if pid in declared:
        _check_reuse(item, declared, failed, errors)
        return
    if ref not in ingredients:
        return  # reported as a reference error
    # Report one root cause per item. A failed item stays recorded as claimed,
    # so it still counts toward allocations and later remainders.
    if _remainder_error(item, recorded):
        failed[pid] = "remainder_dependencies"
    elif _arithmetic_error(item, ingredients[ref], declared):
        failed[pid] = "arithmetic"
    elif dependency := _inherited_failure(item, failed):
        # A remainder after a rejected portion would show an unsupported amount.
        failed[pid] = dependency
    declared[pid] = item
    recorded.append((ref, pid))
    listed = ingredients[ref]["quantity"]
    allocated = sum(
        (Fraction(declared[p]["quantity"]) for r, p in recorded if r == ref),
        Fraction(0),
    )
    # Once an ingredient is over its total, every later new allocation of it
    # overflows too, so those steps are withheld as well.
    if pid not in failed and listed is not None and allocated > Fraction(listed):
        failed[pid] = "over_allocation"
    if pid in failed:
        errors[failed[pid]].append(pid)
    elif bad_evidence:
        failed[pid] = "evidence"


def _evidence_failures(step: dict[str, Any], text: str) -> list[bool]:
    """Whether each item fails the evidence rule: a quote missing from the step,
    or a quote overlapping an earlier item of the same ingredient in the step.
    One mention gives one reminder; different ingredients may share a phrase.
    A portion's repeat in the same step is a portion error, so it is exempt."""
    spans: dict[str, list[tuple[int, int]]] = {}
    seen: set[str] = set()
    result = []
    for item in step["items"]:
        quotes = [e["quote"] for e in item["evidence"]]
        starts = _quote_starts(text, quotes)
        # Quotes that were found still claim their text, even if another
        # quote in the same item is missing.
        mine = [
            (s, s + len(q))
            for s, q in zip(starts, quotes, strict=True)
            if s is not None
        ]
        prior = spans.setdefault(item["ingredient_ref"], [])
        # A portion listed twice in a step is a portion error, not an overlap.
        overlap = item["portion_id"] not in seen and any(
            a < d and c < b for a, b in mine for c, d in prior
        )
        seen.add(item["portion_id"])
        prior.extend(mine)
        result.append(None in starts or overlap)
    return result


def _output_rule_errors(output: dict[str, Any], case: "Case") -> dict[str, list[str]]:
    """Reference checks for every labelled violation except the schema. They
    check structure only; reading the step text is the model's job."""
    errors: dict[str, list[str]] = {k: [] for k in RULE_LABELS}
    texts = {s["ref"]: s["text"] for s in case.snapshot["steps"]}
    if [s["step_ref"] for s in output["steps"]] != list(texts):
        errors["step_list"].append("steps")
    refs = {i["ref"] for i in case.snapshot["ingredients"]}
    errors["reference"].extend(
        i["ingredient_ref"]
        for s in output["steps"]
        for i in s["items"]
        if i["ingredient_ref"] not in refs
    )
    # Keep checking the known steps and refs, so a fixture labelled step_list
    # or reference can't hide a second violation.
    recorded: list[tuple[str, str]] = []
    declared: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    for step in (s for s in output["steps"] if s["step_ref"] in texts):
        if _state_error(step):
            errors["state"].append(step["step_ref"])
        pids = [i["portion_id"] for i in step["items"]]
        if len(pids) != len(set(pids)):
            errors["portion"].append(step["step_ref"])
        bad = _evidence_failures(step, texts[step["step_ref"]])
        for item, bad_evidence in zip(step["items"], bad, strict=True):
            _check_item(item, bad_evidence, case, declared, recorded, failed, errors)
    return errors


def test_arithmetic_rejects_missing_operands() -> None:
    item: dict[str, Any] = {
        "unit": "cup",
        "quantity": "1/2",
        "provenance": {"basis": "fraction", "fraction": None, "after_portions": []},
    }
    assert _arithmetic_error(item, {"unit": "cup", "quantity": "1"}, {})
    item["provenance"] = {"basis": "total", "fraction": None, "after_portions": []}
    assert _arithmetic_error(item, {"unit": "cup", "quantity": None}, {})
    item["provenance"]["basis"] = "explicit"
    assert _arithmetic_error(item, {"unit": "cup", "quantity": None}, {})


def test_reused_portion_compares_amounts_as_rationals() -> None:
    entry = next(e for e in OUTPUTS["valid"] if e["case"] == "33")
    output = copy.deepcopy(entry["output"])
    reuse = output["steps"][1]["items"][0]
    reuse["quantity"] = "0.5"
    reuse["provenance"]["fraction"] = "2/4"
    errors = _output_rule_errors(output, CASES_BY_ID["33"])
    assert all(v == [] for v in errors.values()), errors


def test_later_allocations_after_an_overflow_are_flagged() -> None:
    entry = next(
        e for e in OUTPUTS["invalid"] if e["id"] == "allocation-after-overflow"
    )
    errors = _output_rule_errors(entry["output"], CASES_BY_ID["35"])
    assert errors["over_allocation"] == ["p2", "p3"]


def test_reusing_a_rejected_portion_fails_the_same_way() -> None:
    entry = next(e for e in OUTPUTS["invalid"] if e["id"] == "reuse-after-overflow")
    errors = _output_rule_errors(entry["output"], CASES_BY_ID["35"])
    assert errors["over_allocation"] == ["p2", "p2"]


@pytest.mark.parametrize(
    ("fixture", "label", "expected"),
    [
        ("reuse-after-bad-evidence", "evidence", ["p1", "p1"]),
        # s3's remainder subtracts the conflicted p1, so it fails as well.
        ("reuse-after-portion-conflict", "portion", ["p1", "p2", "p1"]),
        ("fraction-mismatch", "arithmetic", ["p1", "p2"]),
    ],
)
def test_every_failure_propagates_to_later_uses(
    fixture: str, label: str, expected: list[str]
) -> None:
    entry = next(e for e in OUTPUTS["invalid"] if e["id"] == fixture)
    errors = _output_rule_errors(entry["output"], CASES_BY_ID[entry["case"]])
    assert errors[label] == expected


def test_portion_conflict_outranks_an_earlier_evidence_failure() -> None:
    first = OUTPUTS["valid"][0]["output"]["steps"][0]["items"][0]
    errors: dict[str, list[str]] = {k: [] for k in RULE_LABELS}
    failed = {first["portion_id"]: "evidence"}
    declared = {first["portion_id"]: first}
    _check_reuse({**first, "quantity": "99"}, declared, failed, errors)
    _check_reuse(first, declared, failed, errors)
    assert errors["portion"] == [first["portion_id"]] * 2


def _sugar_case(*texts: str) -> Case:
    ingredient: dict[str, Any] = {"ref": "i1", "name": "sugar", "quantity": "1"}
    ingredient |= {"unit": "cup", "prep": None, "optional": False, "note": None}
    steps = [{"ref": f"s{n}", "text": text} for n, text in enumerate(texts, 1)]
    snapshot = {"servings": None, "ingredients": [ingredient], "steps": steps}
    return CASES_BY_ID["11"].model_copy(update={"snapshot": snapshot})


def _sugar(
    pid: str, quote: str, basis: str = "fraction", **prov: Any
) -> dict[str, Any]:
    quantity = prov.pop("quantity", "1/2")
    fraction = prov.pop("fraction", "1/2" if basis == "fraction" else None)
    return {
        "ingredient_ref": "i1",
        "portion_id": pid,
        "role": "use",
        "stated": False,
        "quantity": quantity,
        "unit": "cup",
        "provenance": {
            "basis": basis,
            "fraction": fraction,
            "after_portions": prov.pop("after", []),
        },
        "evidence": [{"quote": quote}],
    }


def _add_step(ref: str, *items: dict[str, Any]) -> dict[str, Any]:
    return {"step_ref": ref, "state": "add", "warnings": [], "items": list(items)}


def test_overlap_fails_a_later_remainder_in_the_same_step() -> None:
    case = _sugar_case("Add a quarter of the sugar, then the rest.", "Use the rest.")
    rest = _sugar("p3", "the rest", "remainder", after=["p1", "p2"])
    output = {
        "warnings": [],
        "steps": [
            _add_step(
                "s1",
                _sugar("p1", "a quarter of the sugar", quantity="1/4", fraction="1/4"),
                _sugar("p2", "sugar", quantity="1/4", fraction="1/4"),
                rest,
            ),
            _add_step("s2", rest),
        ],
    }
    errors = _output_rule_errors(output, case)
    assert {k: v for k, v in errors.items() if v} == {"evidence": ["p2", "p3", "p3"]}


def test_overlap_on_a_reuse_withholds_only_that_step() -> None:
    case = _sugar_case("Add sugar.", "Add sugar.", "Add sugar.")
    output = {
        "warnings": [],
        "steps": [
            _add_step("s1", _sugar("p1", "sugar")),
            _add_step("s2", _sugar("p2", "sugar"), _sugar("p1", "sugar")),
            _add_step("s3", _sugar("p1", "sugar")),
        ],
    }
    errors = _output_rule_errors(output, case)
    assert {k: v for k, v in errors.items() if v} == {"evidence": ["p1"]}


def test_late_conflict_fails_later_uses_of_earlier_remainders() -> None:
    case = _sugar_case("Add half the sugar.", "Add the rest.", "Add sugar.", "Add it.")
    rest = _sugar("p2", "the rest", "remainder", after=["p1"])
    output = {
        "warnings": [],
        "steps": [
            _add_step("s1", _sugar("p1", "half the sugar")),
            _add_step("s2", rest),
            _add_step("s3", _sugar("p1", "sugar", "total", quantity="1")),
            _add_step("s4", {**rest, "evidence": [{"quote": "it"}]}),
        ],
    }
    errors = _output_rule_errors(output, case)
    # s2 was accepted before the conflict; only later uses fail.
    assert {k: v for k, v in errors.items() if v} == {"portion": ["p1", "p2"]}


def test_found_quotes_still_count_when_another_quote_is_missing() -> None:
    case = _sugar_case("Add sugar.", "Use sugar.")
    first = {**_sugar("p1", "sugar"), "evidence": [{"quote": "sugar"}, {"quote": "x"}]}
    output = {
        "warnings": [],
        "steps": [
            _add_step("s1", first, _sugar("p2", "sugar")),
            _add_step("s2", _sugar("p2", "sugar")),
        ],
    }
    errors = _output_rule_errors(output, case)
    assert {k: v for k, v in errors.items() if v} == {"evidence": ["p1", "p2", "p2"]}


def test_remainder_inherits_a_quantity_failure_over_evidence() -> None:
    case = _sugar_case("Add a quarter.", "Add half.", "Add the rest.")
    output = {
        "warnings": [],
        "steps": [
            _add_step("s1", _sugar("p1", "x", quantity="1/4", fraction="1/4")),
            _add_step("s2", _sugar("p2", "half", quantity="5/8")),
            _add_step(
                "s3",
                _sugar(
                    "p3", "the rest", "remainder", quantity="1/8", after=["p1", "p2"]
                ),
            ),
        ],
    }
    errors = _output_rule_errors(output, case)
    assert {k: v for k, v in errors.items() if v} == {
        "evidence": ["p1"],
        "arithmetic": ["p2", "p3"],
    }


def test_step_level_failure_keeps_its_valid_portions() -> None:
    entry = next(e for e in OUTPUTS["valid"] if e["case"] == "06")
    output = copy.deepcopy(entry["output"])
    output["steps"][0]["state"] = "already_present"
    errors = _output_rule_errors(output, CASES_BY_ID["06"])
    assert {k: v for k, v in errors.items() if v} == {"state": ["s1"]}


def test_different_quotes_may_start_at_the_same_offset() -> None:
    text = "Add the melted butter."
    assert _occurrences(text, ["melted butter", "melted"]) == [8, 8]
    assert _occurrences(text, ["melted", "melted"]) is None


OUTPUTS = _load(OUTPUTS_PATH)
OUTPUT_SCHEMA = _load(SCHEMA_DIR / "output-quantity.v1.schema.json")
CASES_BY_ID = {c.id: c for c in CASES}


@pytest.mark.parametrize("entry", OUTPUTS["valid"], ids=lambda e: e["case"])
def test_valid_model_output_conforms_and_matches_the_expected_result(
    entry: dict[str, Any],
) -> None:
    case = CASES_BY_ID[entry["case"]]
    output = entry["output"]
    assert _validate(output, OUTPUT_SCHEMA) == []
    assert all(v == [] for v in _output_rule_errors(output, case).values())
    assert output["warnings"] == case.expected.case_warnings
    portions = {p.id: p for p in case.expected.portions}
    assert len(output["steps"]) == len(case.expected.steps)
    for step, expected in zip(output["steps"], case.expected.steps, strict=True):
        assert step["step_ref"] == expected.step_ref
        assert step["state"] == expected.state
        assert step["warnings"] == expected.warnings
        assert [
            (
                i["portion_id"],
                i["ingredient_ref"],
                i["role"],
                i["stated"],
                Fraction(i["quantity"]),
                i["unit"],
                i["provenance"]["basis"],
                [e["quote"] for e in i["evidence"]],
            )
            for i in step["items"]
        ] == [
            (
                r.portion_id,
                portions[r.portion_id].ingredient_ref,
                r.role,
                r.stated,
                Fraction(portions[r.portion_id].quantity),
                portions[r.portion_id].unit,
                portions[r.portion_id].source,
                [e.quote for e in r.evidence],
            )
            for r in expected.reminders
        ]


@pytest.mark.parametrize("entry", OUTPUTS["invalid"], ids=lambda e: e["id"])
def test_invalid_model_output_fails_only_where_labelled(entry: dict[str, Any]) -> None:
    # Schema defects must fail the schema; every other defect is valid JSON
    # that the validator (#709) has to reject on its own.
    schema_errors = _validate(entry["output"], OUTPUT_SCHEMA)
    assert bool(schema_errors) == (entry["violation"] == "schema"), schema_errors
    if entry["violation"] != "schema":
        assert entry["violation"] in RULE_LABELS
        rule_errors = _output_rule_errors(entry["output"], CASES_BY_ID[entry["case"]])
        assert rule_errors[entry["violation"]], rule_errors
        others = {k: v for k, v in rule_errors.items() if k != entry["violation"]}
        assert all(v == [] for v in others.values()), rule_errors


# The validator (#709) must agree with the reference checks above on every
# fixture, scenario, and mutation, failure by failure and in the same order.

_DIFF_SCENARIOS: list[tuple[str, dict[str, Any], Case]] = [
    (
        "overlap-then-remainder",
        {
            "warnings": [],
            "steps": [
                _add_step(
                    "s1",
                    _sugar(
                        "p1", "a quarter of the sugar", quantity="1/4", fraction="1/4"
                    ),
                    _sugar("p2", "sugar", quantity="1/4", fraction="1/4"),
                    _sugar("p3", "the rest", "remainder", after=["p1", "p2"]),
                ),
                _add_step(
                    "s2", _sugar("p3", "the rest", "remainder", after=["p1", "p2"])
                ),
            ],
        },
        _sugar_case("Add a quarter of the sugar, then the rest.", "Use the rest."),
    ),
    (
        "overlap-on-reuse",
        {
            "warnings": [],
            "steps": [
                _add_step("s1", _sugar("p1", "sugar")),
                _add_step("s2", _sugar("p2", "sugar"), _sugar("p1", "sugar")),
                _add_step("s3", _sugar("p1", "sugar")),
            ],
        },
        _sugar_case("Add sugar.", "Add sugar.", "Add sugar."),
    ),
    (
        "late-conflict",
        {
            "warnings": [],
            "steps": [
                _add_step("s1", _sugar("p1", "half the sugar")),
                _add_step("s2", _sugar("p2", "the rest", "remainder", after=["p1"])),
                _add_step("s3", _sugar("p1", "sugar", "total", quantity="1")),
                _add_step(
                    "s4",
                    {
                        **_sugar("p2", "the rest", "remainder", after=["p1"]),
                        "evidence": [{"quote": "it"}],
                    },
                ),
            ],
        },
        _sugar_case("Add half the sugar.", "Add the rest.", "Add sugar.", "Add it."),
    ),
    (
        "partial-quotes",
        {
            "warnings": [],
            "steps": [
                _add_step(
                    "s1",
                    {
                        **_sugar("p1", "sugar"),
                        "evidence": [{"quote": "sugar"}, {"quote": "x"}],
                    },
                    _sugar("p2", "sugar"),
                ),
                _add_step("s2", _sugar("p2", "sugar")),
            ],
        },
        _sugar_case("Add sugar.", "Use sugar."),
    ),
    (
        "inherited-quantity-failure",
        {
            "warnings": [],
            "steps": [
                _add_step("s1", _sugar("p1", "x", quantity="1/4", fraction="1/4")),
                _add_step("s2", _sugar("p2", "half", quantity="5/8")),
                _add_step(
                    "s3",
                    _sugar(
                        "p3",
                        "the rest",
                        "remainder",
                        quantity="1/8",
                        after=["p1", "p2"],
                    ),
                ),
            ],
        },
        _sugar_case("Add a quarter.", "Add half.", "Add the rest."),
    ),
]


def _diff_inputs() -> list[tuple[str, dict[str, Any], Case]]:
    inputs = [
        (f"valid-{e['case']}", e["output"], CASES_BY_ID[e["case"]])
        for e in OUTPUTS["valid"]
    ]
    inputs += [
        (e["id"], e["output"], CASES_BY_ID[e["case"]])
        for e in OUTPUTS["invalid"]
        if e["violation"] != "schema"
    ]
    return inputs + _DIFF_SCENARIOS


_QUANTITIES = ["0", "1", "1/2", "1/3", "1/4", "3/4", "2", "0.5", "5/8"]
_BASES = ["total", "explicit", "fraction", "equal_split", "remainder"]
_STATES = ["add", "already_present", "withheld", "none"]


def _set_after(item: dict[str, Any], steps: list[Any], rng: random.Random) -> None:
    pids = sorted({i["portion_id"] for s in steps for i in s["items"]})
    item["provenance"]["after_portions"] = rng.sample(pids, min(len(pids), 2))


def _trim_quote(item: dict[str, Any], steps: list[Any], rng: random.Random) -> None:
    quote = item["evidence"][0]["quote"]
    item["evidence"][0]["quote"] = quote[1:] or "zzz"


def _copy_item(item: dict[str, Any], steps: list[Any], rng: random.Random) -> None:
    rng.choice(steps)["items"].append(copy.deepcopy(item))


_ITEM_EDITS: list[Callable[[dict[str, Any], list[Any], random.Random], None]] = [
    lambda i, _, r: i.update(quantity=r.choice(_QUANTITIES)),
    lambda i, _, r: i["provenance"].update(basis=r.choice(_BASES)),
    lambda i, _, r: i["provenance"].update(
        fraction=r.choice([None, *_QUANTITIES[1:5]])
    ),
    _set_after,
    lambda i, _, r: i.update(stated=not i["stated"]),
    _trim_quote,
    lambda i, _, r: i.update(portion_id=r.choice(["p1", "p2", "p3", "p9"])),
    _copy_item,
    lambda i, _, r: i.update(unit=r.choice([None, "cup", "g", i["unit"]])),
]


def _mutate(output: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    """One random structural edit; callers drop results that fail the schema."""
    output = copy.deepcopy(output)
    if not output["steps"]:
        return output
    step = rng.choice(output["steps"])
    choice = rng.randrange(len(_ITEM_EDITS) + 3)
    if not step["items"] or choice == 0:
        step["state"] = rng.choice(_STATES)
    elif choice == 1:
        step["warnings"] = rng.choice([[], ["quantity_conflict"], ["optional"]])
    elif choice == 2:
        step["items"].remove(rng.choice(step["items"]))
    else:
        _ITEM_EDITS[choice - 3](rng.choice(step["items"]), output["steps"], rng)
    return output


def _mutations() -> list[tuple[str, dict[str, Any], Case]]:
    rng = random.Random(709)
    found = []
    base = _diff_inputs()
    for n in range(600):
        name, output, case = base[n % len(base)]
        mutated = _mutate(output, rng)
        for _ in range(rng.randrange(2)):
            mutated = _mutate(mutated, rng)
        if not _validate(mutated, OUTPUT_SCHEMA):
            found.append((f"{name}-m{n}", mutated, case))
    return found


def _assert_validator_agrees(output: dict[str, Any], case: Case) -> None:
    expected = _output_rule_errors(output, case)
    outcome = validate_step_annotations(parse_snapshot(case.snapshot), output)
    rejected = [k for k in ("step_list", "reference") if expected[k]]
    if rejected:
        assert isinstance(outcome, RejectedOutput), outcome
        assert {r.code for r in outcome.reasons} == set(rejected)
        return
    assert isinstance(outcome, ValidatedAnnotations), outcome
    actual: dict[str, list[str]] = {k: [] for k in RULE_LABELS}
    for failure in outcome.failures:
        actual[failure.rule].append(failure.portion_id or failure.step_ref)
    assert actual == expected


@pytest.mark.parametrize(
    ("output", "case"),
    [pytest.param(o, c, id=n) for n, o, c in _diff_inputs()],
)
def test_validator_agrees_with_the_reference_checks(
    output: dict[str, Any], case: Case
) -> None:
    _assert_validator_agrees(output, case)


def test_validator_agrees_with_the_reference_checks_on_mutations() -> None:
    mutations = _mutations()
    assert len(mutations) > 300
    for name, output, case in mutations:
        try:
            _assert_validator_agrees(output, case)
        except AssertionError as exc:
            raise AssertionError(f"{name}: {exc}") from exc
