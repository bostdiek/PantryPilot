import uuid
from decimal import Decimal

from sqlalchemy import (
    UUID,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from .base import Base


class RecipeIngredient(Base):
    __tablename__ = "recipe_ingredients"

    id = Column(UUID(as_uuid=True), primary_key=True, index=True, default=uuid.uuid4)
    recipe_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("recipe_names.id"), nullable=False
    )
    ingredient_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ingredient_names.id"), nullable=False
    )  # noqa: E501
    # Long SQLAlchemy column definition above is clearer on one line; E501
    # (line-length) is suppressed intentionally to avoid awkward wrapping.
    quantity_value: Mapped[Decimal | None] = mapped_column(Numeric, nullable=True)
    quantity_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prep = Column(JSONB, nullable=False, server_default="{}")
    is_optional: Mapped[bool | None] = mapped_column(Boolean, default=False)
    user_notes = Column(Text, nullable=True)
    # Zero-based order in the saved ingredient list; the source snapshot numbers
    # ingredients by this order.
    position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    recipe = relationship("Recipe", back_populates="recipeingredients")
    ingredient = relationship("Ingredient", back_populates="recipeingredients")

    @validates("quantity_value")
    def _store_float_as_written(
        self, _key: str, value: Decimal | float | None
    ) -> Decimal | float | None:
        # The driver binds floats at full binary precision, so 0.1 would be
        # stored as 0.1000000000000000055511151231.
        if isinstance(value, float):
            return Decimal(str(value))
        return value
