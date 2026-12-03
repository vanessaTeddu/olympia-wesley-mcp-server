"""What a bundle draft holds: the bundle as requested, plus the portal's latest validation of it."""

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

NonBlankText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Money = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class DraftComponent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: Annotated[int, Field(strict=True, gt=0)]
    quantity: Annotated[int, Field(strict=True, gt=0)]


class BundleSpec(BaseModel):
    """The bundle the user wants. The portal decides whether it is allowed; this only checks the shapes."""

    model_config = ConfigDict(extra="forbid")

    title: NonBlankText
    category_id: Annotated[int, Field(strict=True, gt=0, description="An id from get_bundle_options.")]
    components: Annotated[list[DraftComponent], Field(min_length=1)]
    sell: Money | None = Field(None, description="Price. Saved as 0 when omitted.")
    cost: Money | None = Field(None, description="Cost. Saved as 0 when omitted.")
    minimum: Money | None = Field(None, description="Minimum price. Saved as 0 when omitted; never worked out automatically.")
    dispense_size: NonBlankText | None = Field(None, description="Free text. Saved as '1 Kit' when omitted.")
    concentration: NonBlankText | None = Field(None, description="Free text. Saved empty when omitted.")
    vial_count: Annotated[int, Field(strict=True, ge=1, le=100)] | None = Field(
        None, description="Whole number of vials that ship. Saved as 1 when omitted."
    )
    storage_instruction_id: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        None, description="An id from get_bundle_options. Needed in practice when any component ships cold."
    )

    def to_portal(self) -> dict[str, Any]:
        """The request body the portal's validate and create endpoints take. Fields the user left out stay out."""
        body: dict[str, Any] = {
            "title": self.title,
            "category": self.category_id,
            "components": [component.model_dump() for component in self.components],
        }
        optional = {
            "sell": self.sell, "cost": self.cost, "minimum": self.minimum,
            "dispense_size": self.dispense_size, "concentration": self.concentration,
            "vial_count": self.vial_count, "storage_instruction": self.storage_instruction_id,
        }
        body.update({key: value for key, value in optional.items() if value is not None})
        return body


class BundleDraft(BaseModel):
    """A draft as the model sees it. The portal's validation hash stays on the server."""

    draft_id: UUID
    version: int
    environment: str
    status: Literal["DRAFT", "CREATED"] = "DRAFT"
    bundle: BundleSpec
    valid: bool
    errors: list[dict[str, Any]]
    warnings: list[dict[str, Any]]
    duplicates: list[dict[str, Any]]
    summary: dict[str, Any] | None
    next_step: str


class ConfirmedBundle(BaseModel):
    draft_id: UUID
    version: int
    environment: str
    status: Literal["CREATED"] = "CREATED"
    product_id: int
    name: str
    active: bool
    replayed: bool
    warnings: list[dict[str, Any]]
    bundle: dict[str, Any]
    note: str
