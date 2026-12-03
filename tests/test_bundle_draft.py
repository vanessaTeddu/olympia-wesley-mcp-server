import pytest
from pydantic import ValidationError

from bundles.draft import BundleSpec


def spec(**fields):
    return BundleSpec(**{"title": "Kit", "category_id": 15, "components": [{"product_id": 1661, "quantity": 2}], **fields})


def test_portal_body_names_fields_the_way_the_portal_expects():
    body = spec(sell=100, cost=20, minimum=70, vial_count=2, storage_instruction_id=3, concentration="5mg").to_portal()
    assert body == {
        "title": "Kit", "category": 15, "components": [{"product_id": 1661, "quantity": 2}],
        "sell": 100, "cost": 20, "minimum": 70, "vial_count": 2, "storage_instruction": 3, "concentration": "5mg",
    }


def test_fields_the_user_left_out_stay_out_of_the_portal_body():
    assert set(spec().to_portal()) == {"title", "category", "components"}


def test_zero_is_a_value_not_a_missing_field():
    assert spec(sell=0, cost=0).to_portal()["sell"] == 0


@pytest.mark.parametrize("fields", [
    {"title": "   "}, {"components": []}, {"category_id": 0}, {"category_id": "15"},
    {"components": [{"product_id": 1, "quantity": 0}]}, {"components": [{"product_id": "x", "quantity": 1}]},
    {"sell": -1}, {"sell": float("nan")}, {"vial_count": 0}, {"vial_count": 101}, {"unknown": 1},
])
def test_invalid_shapes_are_rejected(fields):
    with pytest.raises(ValidationError):
        spec(**fields)
