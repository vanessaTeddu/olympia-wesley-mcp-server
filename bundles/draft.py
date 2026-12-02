"""Build an in-memory draft from resolved inventory results."""

from collections.abc import Iterable
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from inventory.mock_lookup import CatalogProduct, find_product_by_id


class DraftItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    quantity: Annotated[int, Field(strict=True, gt=0)]


class BundleItem(BaseModel):
    product_id: str
    name: str
    quantity: int


class BundleDraft(BaseModel):
    draft_id: UUID
    version: int = 1
    items: list[BundleItem]


def build_bundle_draft_from_ids(items: Iterable[DraftItemRequest]) -> BundleDraft:
    """Load selected products by ID before validating their requested quantities."""
    return BundleDraft(draft_id=uuid4(), items=validate_items_from_ids(items))


def validate_items_from_ids(items: Iterable[DraftItemRequest]) -> list[BundleItem]:
    matched = []
    for item in items:
        product = find_product_by_id(item.product_id)
        if product is None:
            raise ValueError(f"Unknown product ID {item.product_id!r}. Use an ID from inventory lookup.")
        matched.append((product, item.quantity))
    return _validate_items(matched)


def _validate_items(matched: Iterable[tuple[CatalogProduct, int]]) -> list[BundleItem]:
    # Aggregate by product ID first so duplicate rows share the same stock limit.
    products: dict[str, CatalogProduct] = {}
    quantities: dict[str, int] = {}
    for product, quantity in matched:
        product_id = product.product_id
        if product_id in products and products[product_id] != product:
            raise ValueError(f"Inventory results disagree for {product_id}. Run lookup again.")
        products[product_id] = product
        quantities[product_id] = quantities.get(product_id, 0) + quantity

    if not quantities:
        raise ValueError("A bundle requires at least one product.")

    items = []
    for product_id, quantity in quantities.items():
        product = products[product_id]
        if quantity > product.available_quantity:
            raise ValueError(
                f"{product.name} ({product_id}) has {product.available_quantity} available, "
                f"but the bundle requests {quantity}."
            )
        items.append(BundleItem(product_id=product_id, name=product.name, quantity=quantity))

    return items
