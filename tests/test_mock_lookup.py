from inventory.mock_lookup import ProductRequest, lookup_products


def test_lookup_handles_a_batch_in_order():
    products = [
        ProductRequest(name="large Product C", quantity=2),
        ProductRequest(name="Product C", quantity=1),
        ProductRequest(name="Product B", quantity=2),
        ProductRequest(name="Small Product C", quantity=1),
        ProductRequest(name="Unknown", quantity=1),
    ]

    resolved, ambiguous, limited, empty, missing = lookup_products(products)
    assert resolved.status == "RESOLVED"
    assert resolved.candidates[0].product_id == "C-003"
    assert resolved.request.quantity == 2
    assert ambiguous.status == "AMBIGUOUS"
    assert [item.product_id for item in ambiguous.candidates] == ["C-001", "C-003"]
    assert limited.status == empty.status == "INSUFFICIENT_STOCK"
    assert limited.candidates[0].available_quantity == 1
    assert empty.candidates[0].available_quantity == 0
    assert missing.status == "NOT_FOUND"
    assert missing.candidates == ()
