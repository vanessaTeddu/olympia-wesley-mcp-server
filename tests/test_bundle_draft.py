import pytest

from bundles.draft import DraftItemRequest, build_bundle_draft_from_ids


def test_draft_combines_repeated_ids():
    items = [
        DraftItemRequest(product_id="C-003", quantity=2),
        DraftItemRequest(product_id="A-001", quantity=1),
        DraftItemRequest(product_id="C-003", quantity=3),
    ]

    draft = build_bundle_draft_from_ids(items)

    assert draft.version == 1
    assert draft.draft_id != build_bundle_draft_from_ids(items).draft_id
    assert [item.model_dump() for item in draft.items] == [
        {"product_id": "C-003", "name": "Large Product C", "quantity": 5},
        {"product_id": "A-001", "name": "Product A", "quantity": 1},
    ]


def test_draft_rejects_combined_quantity_above_stock():
    items = [DraftItemRequest(product_id="B-002", quantity=1)] * 2

    with pytest.raises(ValueError, match="has 1 available, but the bundle requests 2"):
        build_bundle_draft_from_ids(items)


def test_draft_requires_items():
    with pytest.raises(ValueError, match="at least one product"):
        build_bundle_draft_from_ids([])
