import pytest
from pydantic import ValidationError

from bundles.draft import BundleSpec


def spec(**fields):
    return BundleSpec(**{"title": "Kit", "category_id": 15, "compounding_type": "503A",
                         "components": [{"product_id": 1661, "quantity": 2}], **fields})


def test_portal_body_names_fields_the_way_the_portal_expects():
    body = spec(sell=100, cost=20, minimum=70, vial_count=2, storage_instruction_id=3, concentration="5mg").to_portal()
    assert body == {
        "title": "Kit", "category": 15, "components": [{"product_id": 1661, "quantity": 2}], "compounding_type": "503A",
        "sell": 100, "cost": 20, "minimum": 70, "vial_count": 2, "storage_instruction": 3, "concentration": "5mg",
    }


def test_fields_the_user_left_out_stay_out_of_the_portal_body():
    assert set(spec().to_portal()) == {"title", "category", "components", "compounding_type"}  # spec() sets it


def test_503a_or_503b_may_be_left_out():
    # The portal chooses (503B) when the user does not answer, so nothing is sent.
    bare = BundleSpec(title="Kit", category_id=15, components=[{"product_id": 1661, "quantity": 2}])
    assert set(bare.to_portal()) == {"title", "category", "components"}
    assert spec(compounding_type="503B").to_portal()["compounding_type"] == "503B"


def test_zero_is_a_value_not_a_missing_field():
    assert spec(sell=0, cost=0).to_portal()["sell"] == 0
    assert spec(vial_count=0).to_portal()["vial_count"] == 0  # a capsule-only bundle


@pytest.mark.parametrize("fields", [
    {"title": "   "}, {"components": []}, {"category_id": 0}, {"category_id": "15"},
    {"components": [{"product_id": 1, "quantity": 0}]}, {"components": [{"product_id": "x", "quantity": 1}]},
    {"sell": -1}, {"sell": float("nan")}, {"vial_count": -1}, {"vial_count": 101}, {"unknown": 1},
    {"compounding_type": "503C"}, {"compounding_type": "503b"},
])
def test_invalid_shapes_are_rejected(fields):
    with pytest.raises(ValidationError):
        spec(**fields)
