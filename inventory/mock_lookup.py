"""Local inventory fixture for testing the product lookup handoff."""

from collections.abc import Iterable
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from client.product_extraction import ProductRequest


class CatalogProduct(BaseModel):
    model_config = ConfigDict(frozen=True)

    product_id: str
    name: str
    available_quantity: Annotated[int, Field(ge=0)]


class LookupResult(BaseModel):
    request: ProductRequest
    status: Literal["RESOLVED", "AMBIGUOUS", "NOT_FOUND", "INSUFFICIENT_STOCK"]
    candidates: tuple[CatalogProduct, ...]


CATALOG = (
    CatalogProduct(product_id="A-001", name="Product A", available_quantity=12),
    CatalogProduct(product_id="B-002", name="Product B", available_quantity=1),
    CatalogProduct(product_id="C-001", name="Small Product C", available_quantity=0),
    CatalogProduct(product_id="C-003", name="Large Product C", available_quantity=5),
)


def find_product_by_id(product_id: str) -> CatalogProduct | None:
    return next((product for product in CATALOG if product.product_id == product_id), None)


def lookup_products(products: Iterable[ProductRequest]) -> list[LookupResult]:
    """Look up each request in order using exact or partial catalog names."""
    results = []
    for request in products:
        name = request.name.casefold()
        exact = tuple(product for product in CATALOG if product.name.casefold() == name)
        candidates = exact or tuple(
            product for product in CATALOG if name in product.name.casefold()
        )

        if not candidates:
            status = "NOT_FOUND"
        elif len(candidates) > 1:
            status = "AMBIGUOUS"
        elif candidates[0].available_quantity < request.quantity:
            status = "INSUFFICIENT_STOCK"
        else:
            status = "RESOLVED"
        results.append(LookupResult(request=request, status=status, candidates=candidates))
    return results
