"""Find portal products for the names a user typed."""

import asyncio
import re
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel

from client.product_extraction import ProductRequest
from portal.client import PortalClient, PortalProduct

CANDIDATE_LIMIT = 10
# A name that is only a product id (no leading zero, at most 10 digits) is looked up by id, not searched as text.
PRODUCT_ID = re.compile(r"[1-9][0-9]{0,9}")


class Candidate(BaseModel):
    product_id: int
    name: str
    label_name: str
    location_id: int
    dispense_size: str
    concentration: str
    category_id: int
    cold_ship: bool
    controlled: int
    sell: str | float | None
    compounding_type: str = ""
    is_supply: bool = False


class LookupResult(BaseModel):
    request: ProductRequest
    status: Literal["RESOLVED", "AMBIGUOUS", "INACTIVE", "NOT_FOUND"]
    candidates: list[Candidate]
    total_matches: int


async def lookup_products(portal: PortalClient, token: str, requests: Sequence[ProductRequest]) -> list[LookupResult]:
    """Find catalog products for each request, preferring active matches, in order.

    A name that is a bare number is a product id and is looked up directly; anything else is searched by name.
    The portal decides eligibility when the draft is validated.
    """
    found = await asyncio.gather(*(_find(portal, token, request) for request in requests))
    return [_result(request, items, total) for request, (items, total) in zip(requests, found, strict=True)]


async def _find(portal: PortalClient, token: str, request: ProductRequest) -> tuple[list[PortalProduct], int]:
    if PRODUCT_ID.fullmatch(request.name):
        product = await portal.get_product(token, int(request.name))
        items = [product] if product is not None else []
        return items, len(items)
    page = await portal.search_products(token, q=request.name, limit=CANDIDATE_LIMIT)
    if page.total == 0:
        page = await portal.search_products(token, q=request.name, include_inactive=True, limit=CANDIDATE_LIMIT)
    return page.items, page.total


def _result(request: ProductRequest, items: list[PortalProduct], total: int) -> LookupResult:
    name = request.name.casefold()
    exact = [product for product in items if product.name.casefold() == name]
    # One exact name wins even when the search also matched longer names.
    candidates = exact if len(exact) == 1 else items
    if not candidates:
        status = "NOT_FOUND"
    elif all(not product.active for product in candidates):
        status = "INACTIVE"
    elif len(candidates) == 1 and (exact or total == 1):
        status = "RESOLVED"
    else:
        status = "AMBIGUOUS"
    return LookupResult(
        request=request,
        status=status,
        candidates=[to_candidate(product) for product in candidates],
        total_matches=total,
    )


def to_candidate(product: PortalProduct) -> Candidate:
    """The fields of a portal product that the model needs to pick a component."""
    return Candidate(**product.model_dump(include=set(Candidate.model_fields)))
