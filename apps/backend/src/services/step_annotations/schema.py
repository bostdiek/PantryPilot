"""Embedded copies of the step ingredient annotation v1 JSON schemas.

The backend image is built from ``apps/backend`` alone, so it can't read the shared
contract folder at runtime. These dictionaries must equal
``contracts/step-ingredient-annotations/schemas/*.v1.schema.json``; a backend test
fails when they drift. The output schema describes one target step, not a set of
allocations across the recipe.

``schema_errors`` checks the JSON Schema subset those schemas use. Its errors carry
a JSON path and an error kind only, never the offending value or an unexpected
property name, so they are safe to log.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from typing import Any


_NONNEGATIVE_AMOUNT = "^(0|[1-9][0-9]*)(\\.[0-9]+)?$|^[1-9][0-9]*/[1-9][0-9]*$"
_SIGNED_AMOUNT = "^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$|^-?[1-9][0-9]*/[1-9][0-9]*$"

OUTPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "pantrypilot.step-ingredient-annotations/output-quantity/1",
    "title": "Target-step ingredient amounts and recipe-total references",
    "type": "object",
    "properties": {
        "step_ref": {"type": "string", "pattern": "^s[1-9][0-9]*$"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ingredient_ref": {
                        "type": "string",
                        "pattern": "^i[1-9][0-9]*$",
                    },
                    "quantity": {
                        "type": "string",
                        "pattern": _NONNEGATIVE_AMOUNT,
                    },
                    "unit": {"type": ["string", "null"]},
                    "reference_type": {
                        "type": "string",
                        "enum": ["step_amount", "recipe_total_reference"],
                    },
                    "role": {"type": "string", "enum": ["prepare", "use"]},
                    "provenance": {
                        "type": "object",
                        "properties": {
                            "basis": {
                                "type": "string",
                                "enum": [
                                    "total",
                                    "explicit",
                                    "fraction",
                                    "equal_split",
                                    "remainder",
                                ],
                            },
                            "fraction": {
                                "type": ["string", "null"],
                                "pattern": _NONNEGATIVE_AMOUNT,
                            },
                            "basis_evidence": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "step_ref": {
                                            "type": "string",
                                            "pattern": "^s[1-9][0-9]*$",
                                        },
                                        "quote": {"type": "string", "minLength": 1},
                                    },
                                    "required": ["step_ref", "quote"],
                                    "additionalProperties": False,
                                },
                            },
                            "source_amounts": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "step_ref": {
                                            "type": "string",
                                            "pattern": "^s[1-9][0-9]*$",
                                        },
                                        "basis": {
                                            "type": "string",
                                            "enum": [
                                                "explicit",
                                                "fraction",
                                                "equal_split",
                                            ],
                                        },
                                        "quantity": {
                                            "type": "string",
                                            "pattern": _NONNEGATIVE_AMOUNT,
                                        },
                                        "fraction": {
                                            "type": ["string", "null"],
                                            "pattern": _NONNEGATIVE_AMOUNT,
                                        },
                                        "quote": {"type": "string", "minLength": 1},
                                    },
                                    "required": [
                                        "step_ref",
                                        "basis",
                                        "quantity",
                                        "fraction",
                                        "quote",
                                    ],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": [
                            "basis",
                            "fraction",
                            "basis_evidence",
                            "source_amounts",
                        ],
                        "additionalProperties": False,
                    },
                    "evidence": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {"quote": {"type": "string", "minLength": 1}},
                            "required": ["quote"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": [
                    "ingredient_ref",
                    "quantity",
                    "unit",
                    "reference_type",
                    "role",
                    "provenance",
                    "evidence",
                ],
                "additionalProperties": False,
            },
        },
        "warnings": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": [
                    "ambiguous_identity",
                    "missing_quantity",
                    "unsupported_ingredient",
                    "invalid_input",
                    "prepared_mixture",
                    "ignored_instruction",
                    "inferred_group",
                ],
            },
        },
    },
    "required": ["step_ref", "items", "warnings"],
    "additionalProperties": False,
}

SNAPSHOT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "pantrypilot.step-ingredient-annotations/snapshot/1",
    "title": "Step annotation source snapshot v1",
    "type": "object",
    "properties": {
        "servings": {
            "type": ["object", "null"],
            "properties": {
                "min": {"type": ["integer", "null"]},
                "max": {"type": ["integer", "null"]},
            },
            "required": ["min", "max"],
            "additionalProperties": False,
        },
        "ingredients": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "pattern": "^i[1-9][0-9]*$"},
                    "name": {"type": "string", "minLength": 1},
                    "quantity": {
                        "type": ["string", "null"],
                        "pattern": _SIGNED_AMOUNT,
                    },
                    "unit": {"type": ["string", "null"]},
                    "prep": {
                        "type": ["object", "null"],
                        "properties": {
                            "method": {"type": ["string", "null"]},
                            "size_descriptor": {"type": ["string", "null"]},
                        },
                        "required": ["method", "size_descriptor"],
                        "additionalProperties": False,
                    },
                    "optional": {"type": "boolean"},
                    "note": {"type": ["string", "null"]},
                },
                "required": [
                    "ref",
                    "name",
                    "quantity",
                    "unit",
                    "prep",
                    "optional",
                    "note",
                ],
                "additionalProperties": False,
            },
        },
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "pattern": "^s[1-9][0-9]*$"},
                    "text": {"type": "string"},
                },
                "required": ["ref", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["servings", "ingredients", "steps"],
    "additionalProperties": False,
}


class SchemaErrorKind(StrEnum):
    """Why a value fails the schema."""

    TYPE = "type"
    ENUM = "enum"
    PATTERN = "pattern"
    MIN_LENGTH = "min_length"
    MIN_ITEMS = "min_items"
    MISSING_PROPERTY = "missing_property"
    UNEXPECTED_PROPERTY = "unexpected_property"


@dataclass(frozen=True, slots=True)
class SchemaError:
    """One schema violation. ``path`` uses only schema-defined keys and indexes."""

    path: str
    kind: SchemaErrorKind


_TYPE_CHECKS: dict[str, type | tuple[type, ...]] = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "boolean": bool,
}


def _has_type(value: Any, name: str) -> bool:
    if name == "null":
        return value is None
    if name == "integer" and isinstance(value, bool):
        return False
    return isinstance(value, _TYPE_CHECKS[name])


@cache
def _compiled(pattern: str) -> re.Pattern[str]:
    # ECMAScript `$` never matches before a trailing newline; Python's does.
    return re.compile(pattern.replace("$", r"\Z"))


def _string_errors(value: str, schema: dict[str, Any], path: str) -> list[SchemaError]:
    errors = []
    pattern = schema.get("pattern")
    if pattern is not None and not _compiled(pattern).search(value):
        errors.append(SchemaError(path, SchemaErrorKind.PATTERN))
    if len(value) < schema.get("minLength", 0):
        errors.append(SchemaError(path, SchemaErrorKind.MIN_LENGTH))
    return errors


def _array_errors(
    value: list[Any], schema: dict[str, Any], path: str
) -> list[SchemaError]:
    errors = []
    if len(value) < schema.get("minItems", 0):
        errors.append(SchemaError(path, SchemaErrorKind.MIN_ITEMS))
    for index, item in enumerate(value):
        errors += schema_errors(item, schema.get("items", {}), f"{path}[{index}]")
    return errors


def _object_errors(
    value: dict[Any, Any], schema: dict[str, Any], path: str
) -> list[SchemaError]:
    props: dict[str, Any] = schema.get("properties", {})
    errors = [
        SchemaError(f"{path}.{key}", SchemaErrorKind.MISSING_PROPERTY)
        for key in schema.get("required", [])
        if key not in value
    ]
    if schema.get("additionalProperties") is False and any(
        key not in props for key in value
    ):
        errors.append(SchemaError(path, SchemaErrorKind.UNEXPECTED_PROPERTY))
    for key, sub in props.items():
        if key in value:
            errors += schema_errors(value[key], sub, f"{path}.{key}")
    return errors


def schema_errors(
    instance: Any, schema: dict[str, Any], path: str = "$"
) -> list[SchemaError]:
    """Validate ``instance`` against the JSON Schema subset the contract uses."""
    types = schema.get("type")
    if types is not None:
        allowed = types if isinstance(types, list) else [types]
        if not any(_has_type(instance, t) for t in allowed):
            return [SchemaError(path, SchemaErrorKind.TYPE)]
    errors = []
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(SchemaError(path, SchemaErrorKind.ENUM))
    if isinstance(instance, str):
        errors += _string_errors(instance, schema, path)
    elif isinstance(instance, list):
        errors += _array_errors(instance, schema, path)
    elif isinstance(instance, dict):
        errors += _object_errors(instance, schema, path)
    return errors
