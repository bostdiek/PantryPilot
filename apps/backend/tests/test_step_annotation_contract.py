"""Contract tests for the shared step ingredient annotation examples.

The examples live outside the backend package so the frontend can read them too.
"""

import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict


CONTRACT_DIR = (
    Path(__file__).resolve().parents[3] / "contracts" / "step-ingredient-annotations"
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
    if "pattern" in schema and not re.search(schema["pattern"], value):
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
    assert [c.id for c in CASES] == [f"{i:02d}" for i in range(1, 35)]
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
        assert CANONICAL_RATIONAL.match(portion.quantity), portion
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


FRACTION_WORDS = {
    "half": Fraction(1, 2),
    "a third": Fraction(1, 3),
    "a quarter": Fraction(1, 4),
    "two thirds": Fraction(2, 3),
    "three quarters": Fraction(3, 4),
}
SPLIT_COUNTS = {"two": 2, "three": 3, "four": 4}
SPLIT_COUNT = r"(two|three|four|[2-9])"
# Cues that a step uses part of the list amount, so `total` can't be its basis.
PARTIAL_CUE = re.compile(
    r"\d|\b(?:half|third|quarter|thirds|quarters|portions?|remaining|rest)\b"
)


REMAINDER_CUE = re.compile(r"\b(?:remaining|rest)\b")
NUMBER = r"\d+ \d+/\d+|\d+/\d+|\d+(?:\.\d+)?"


def _stated_amounts(
    quotes: list[str], unit: str | None, name: str
) -> list[Fraction] | None:
    """Amounts the quotes state in the listed unit, or as a count before the name
    when the ingredient has no unit. A signed amount isn't an operand: None."""
    target = rf"{re.escape(unit)}s?" if unit else re.escape(name)
    pattern = re.compile(rf"(?<![\w/.])(-?)({NUMBER})\s+{target}\b")
    amounts: list[Fraction] = []
    for quote in quotes:
        for sign, number in pattern.findall(quote):
            if sign:
                return None
            amounts.append(sum((Fraction(n) for n in number.split()), Fraction(0)))
    return amounts


def _proportion_of(quote: str, name: str) -> set[Fraction]:
    """Fractions the quote states as a proportion of this ingredient."""
    words = "|".join([*FRACTION_WORDS, r"\d+/\d+"])
    pattern = rf"\b({words})\s+(?:of\s+)?(?:the\s+)?{re.escape(name)}\b"
    return {
        FRACTION_WORDS.get(m.group(1)) or Fraction(m.group(1))
        for m in re.finditer(pattern, quote)
    }


def _amount_error(item: dict[str, Any], name: str, first: bool) -> str | None:
    """Only a first `explicit` item may state an amount, and it must equal its
    quantity. `stated` is true exactly when the evidence states an amount."""
    quotes = [e["quote"] for e in item["evidence"]]
    amounts = _stated_amounts(quotes, item["unit"], name)
    if amounts is None:
        return "grounding"
    if item["stated"] != bool(amounts):
        return "stated"
    explicit = first and item["provenance"]["basis"] == "explicit"
    if not explicit:
        return "grounding" if amounts else None
    return None if sum(amounts) == Fraction(item["quantity"]) else "grounding"


def _occurrences(text: str, quotes: list[str]) -> list[int] | None:
    """Match each quote to the earliest occurrence the item hasn't used yet."""
    starts: list[int] = []
    for quote in quotes:
        start = text.find(quote)
        while start in starts:
            start = text.find(quote, start + 1)
        if start < 0:
            return None
        starts.append(start)
    return starts


def _provenance_error(
    item: dict[str, Any],
    texts_so_far: list[str],
    name: str,
    recorded: list[tuple[str, str]],
) -> str | None:
    prov = item["provenance"]
    quotes = [e["quote"] for e in item["evidence"]]
    if prov["basis"] == "total" and any(PARTIAL_CUE.search(q) for q in quotes):
        return "grounding"
    if prov["basis"] == "fraction":
        stated = set().union(*(_proportion_of(q, name) for q in quotes))
        if Fraction(prov["fraction"]) not in stated:
            return "grounding"
    if prov["basis"] == "equal_split":
        # The split phrase must name this ingredient, not another one nearby.
        split = re.compile(
            rf"\b{re.escape(name)} into {SPLIT_COUNT} equal (?:portions|parts)\b"
        )
        counts = {
            SPLIT_COUNTS.get(m.group(1)) or int(m.group(1))
            for t in texts_so_far
            for m in split.finditer(t)
        }
        if Fraction(prov["fraction"]) not in {Fraction(1, c) for c in counts}:
            return "grounding"
    if prov["basis"] == "remainder":
        if not any(REMAINDER_CUE.search(q) for q in quotes):
            return "grounding"
        earlier = list(
            dict.fromkeys(p for r, p in recorded if r == item["ingredient_ref"])
        )
        if prov["after_portions"] != earlier:
            return "remainder_dependencies"
    return None


def _output_rule_errors(output: dict[str, Any], case: "Case") -> dict[str, list[str]]:
    """Reference checks for the evidence, grounding, remainder, portion, stated,
    and state rules. Grounding and remainder checks apply where a portion first
    appears."""
    texts = [s["text"] for s in case.snapshot["steps"]]
    names = {i["ref"]: i["name"] for i in case.snapshot["ingredients"]}
    errors: dict[str, list[str]] = {
        "evidence": [],
        "grounding": [],
        "remainder_dependencies": [],
        "state": [],
        "portion": [],
        "stated": [],
    }
    recorded: list[tuple[str, str]] = []
    declared: dict[str, dict[str, Any]] = {}
    for n, step in enumerate(output["steps"]):
        if step["state"] == "none" and step["items"]:
            errors["state"].append(step["step_ref"])
        pids = [i["portion_id"] for i in step["items"]]
        if len(pids) != len(set(pids)):
            errors["portion"].append(step["step_ref"])
        for item in step["items"]:
            ref, pid = item["ingredient_ref"], item["portion_id"]
            if _occurrences(texts[n], [e["quote"] for e in item["evidence"]]) is None:
                errors["evidence"].append(pid)
            amount = _amount_error(item, names[ref], pid not in declared)
            if amount:
                errors[amount].append(pid)
            definition = {
                k: item[k] for k in ("ingredient_ref", "quantity", "unit", "provenance")
            }
            if pid in declared:
                if declared[pid] != definition:
                    errors["portion"].append(pid)
                continue
            rule = _provenance_error(item, texts[: n + 1], names[ref], recorded)
            if rule:
                errors[rule].append(pid)
            declared[pid] = definition
            recorded.append((ref, pid))
    return errors


def test_a_signed_step_amount_is_not_an_operand() -> None:
    item = {
        "stated": True,
        "unit": "cup",
        "quantity": "1",
        "provenance": {"basis": "explicit", "fraction": None, "after_portions": []},
        "evidence": [{"quote": "-1 cup sugar"}],
    }
    assert _amount_error(item, "sugar", first=True) == "grounding"
    item["evidence"] = [{"quote": "1 cup sugar"}]
    assert _amount_error(item, "sugar", first=True) is None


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
                i["quantity"],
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
                portions[r.portion_id].quantity,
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
    if entry["violation"] in (
        "evidence",
        "grounding",
        "remainder_dependencies",
        "state",
        "portion",
        "stated",
    ):
        rule_errors = _output_rule_errors(entry["output"], CASES_BY_ID[entry["case"]])
        assert rule_errors[entry["violation"]], rule_errors
