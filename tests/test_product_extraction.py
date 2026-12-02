import asyncio

import pytest
from pydantic import ValidationError

from client.product_extraction import EXTRACTION_INSTRUCTIONS, extract_products


def test_extract_products_passes_prompt_to_model_and_validates_result():
    prompt = "Two of Product A and a large Product C"

    async def model(instructions, user_text, schema):
        assert instructions == EXTRACTION_INSTRUCTIONS
        assert user_text == prompt
        assert set(schema["$defs"]["ProductRequest"]["properties"]) == {"name", "quantity"}
        return '{"products":[{"name":"Product A","quantity":2},{"name":"large Product C","quantity":1}]}'

    result = asyncio.run(extract_products(prompt, model))
    assert result.model_dump(exclude_none=True) == {
        "products": [
            {"name": "Product A", "quantity": 2},
            {"name": "large Product C", "quantity": 1},
        ]
    }


def test_extract_products_rejects_invalid_model_output():
    async def model(instructions, user_text, schema):
        return '{"products":[{"name":"Product A","quantity":0}]}'

    with pytest.raises(ValidationError):
        asyncio.run(extract_products("Product A", model))


def test_extract_products_can_return_a_clarification():
    async def model(instructions, user_text, schema):
        return '{"products":[],"clarification":"Which mug did you mean?"}'

    result = asyncio.run(extract_products("The usual mug", model))
    assert result.products == []
    assert result.clarification == "Which mug did you mean?"
