"""Build the v1 step annotation source snapshot and its fingerprint.

The snapshot is the exact recipe content a step annotation model sees: servings,
the ordered ingredient list, and the ordered steps. Every field participates in
the fingerprint, so any change to the saved source makes earlier proposals stale.
Association row identifiers never appear in the snapshot, so replacing ingredient
rows with identical content keeps the fingerprint.

The shape mirrors the frozen v1 contract in
``contracts/step-ingredient-annotations``. That folder isn't available inside
the backend container, so this module never reads it at runtime.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.ingredient_names import Ingredient
from models.recipe_ingredients import RecipeIngredient
from models.recipes_names import Recipe


SNAPSHOT_SCHEMA_ID = "pantrypilot.step-ingredient-annotations/snapshot/1"
CONTRACT_VERSION = "1.0.0"
_FLOAT_SIGNIFICANT_DIGITS = 17


@dataclass(frozen=True)
class SourceIngredient:
    """Persisted values of one ingredient row, in saved list order."""

    name: str
    quantity_value: Decimal | float | int | None
    quantity_unit: str | None
    prep: Any
    is_optional: bool | None
    user_notes: str | None


@dataclass(frozen=True)
class CurrentSource:
    """The live source snapshot of a recipe and its fingerprint."""

    snapshot: dict[str, Any]
    fingerprint: str


def _is_float_expansion(number: Decimal) -> bool:
    precision = len(number.as_tuple().digits)
    if precision <= _FLOAT_SIGNIFICANT_DIGITS:
        return False
    with localcontext() as context:
        context.prec = precision
        return +Decimal(float(number)) == number


def format_quantity(value: Decimal | float | int | None) -> str | None:
    """Write a stored quantity exactly, without exponent or trailing zeros.

    Floats go through ``str`` first so request values such as ``0.1`` match the
    same value read back from a ``Numeric`` column. Rows saved before floats
    were stored that way can hold a float's binary expansion, such as
    ``0.1000000000000000055511151231``, which is written as the float.

    Raises:
        ValueError: If the value is infinite or not a number.
    """
    if value is None:
        return None
    number = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not number.is_finite():
        raise ValueError("Quantity must be finite")
    if _is_float_expansion(number):
        number = Decimal(str(float(number)))
    # Strip zeros from the exact fixed-point text. ``normalize()`` would round
    # to the context precision and merge distinct long values.
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _normalize_prep(prep: Any) -> dict[str, str | None] | None:
    if not isinstance(prep, Mapping):
        return None
    method = prep.get("method")
    size_descriptor = prep.get("size_descriptor")
    if size_descriptor is None:
        size_descriptor = prep.get("size_unit")
    if method is None and size_descriptor is None:
        return None
    return {"method": method, "size_descriptor": size_descriptor}


def build_source_snapshot(
    *,
    serving_min: int | None,
    serving_max: int | None,
    ingredients: Sequence[SourceIngredient],
    instructions: Sequence[str] | None,
) -> dict[str, Any]:
    """Return the v1 snapshot for saved recipe values.

    ``ingredients`` must already be in saved list order.
    """
    servings = (
        None
        if serving_min is None and serving_max is None
        else {"min": serving_min, "max": serving_max}
    )
    return {
        "servings": servings,
        "ingredients": [
            {
                "ref": f"i{index}",
                "name": ingredient.name,
                "quantity": format_quantity(ingredient.quantity_value),
                "unit": ingredient.quantity_unit,
                "prep": _normalize_prep(ingredient.prep),
                "optional": bool(ingredient.is_optional),
                "note": ingredient.user_notes,
            }
            for index, ingredient in enumerate(ingredients, 1)
        ],
        "steps": [
            {"ref": f"s{index}", "text": text}
            for index, text in enumerate(instructions or [], 1)
        ],
    }


def fingerprint_source_snapshot(snapshot: Mapping[str, Any]) -> str:
    """Return the lowercase SHA-256 hex fingerprint of a v1 snapshot.

    The schema identifier is hashed with the snapshot, so the result never equals
    a plain hash of the snapshot alone.
    """
    canonical = json.dumps(
        {"schema": SNAPSHOT_SCHEMA_ID, "snapshot": snapshot},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def load_current_source(
    db: AsyncSession, recipe_id: uuid.UUID
) -> CurrentSource | None:
    """Load the saved source of a recipe, or ``None`` when it doesn't exist.

    Pending changes in the session are flushed first. Rows are reloaded from the
    database rather than read from relationship collections, which can be stale
    after a bulk delete and can still hold request floats.
    """
    await db.flush()
    recipe_row = (
        await db.execute(
            select(Recipe.serving_min, Recipe.serving_max, Recipe.instructions).where(
                Recipe.id == recipe_id
            )
        )
    ).first()
    if recipe_row is None:
        return None

    rows: Sequence[Any] = (
        await db.execute(
            select(
                Ingredient.ingredient_name,
                RecipeIngredient.quantity_value,
                RecipeIngredient.quantity_unit,
                RecipeIngredient.prep,
                RecipeIngredient.is_optional,
                RecipeIngredient.user_notes,
            )
            .join(Ingredient, RecipeIngredient.ingredient_id == Ingredient.id)
            .where(RecipeIngredient.recipe_id == recipe_id)
            .order_by(RecipeIngredient.position, RecipeIngredient.id)
        )
    ).all()

    snapshot = build_source_snapshot(
        serving_min=recipe_row.serving_min,
        serving_max=recipe_row.serving_max,
        ingredients=[
            SourceIngredient(
                name=row.ingredient_name,
                quantity_value=row.quantity_value,
                quantity_unit=row.quantity_unit,
                prep=row.prep,
                is_optional=row.is_optional,
                user_notes=row.user_notes,
            )
            for row in rows
        ],
        instructions=recipe_row.instructions,
    )
    return CurrentSource(
        snapshot=snapshot, fingerprint=fingerprint_source_snapshot(snapshot)
    )
