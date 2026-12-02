import asyncio

import pytest

from mcp.server.mcpserver.exceptions import ToolError

from bundle_mcp.server import server


def test_mcp_tool_discovery_and_structured_results():
    async def check():
        tools = await server.list_tools()
        assert {tool.name for tool in tools} == {
            "resolve_products", "create_bundle_draft", "get_bundle_draft",
            "update_bundle_draft", "confirm_bundle",
        }
        assert all(tool.output_schema is not None for tool in tools)

        result = await server.call_tool("resolve_products", {"products": [
            {"name": "Large Product C", "quantity": 2},
            {"name": "Product C", "quantity": 1},
            {"name": "Product B", "quantity": 2},
        ]})

        matched, ambiguous, short = result.structured_content["results"]
        assert matched["status"] == "RESOLVED"
        assert matched["candidates"][0]["product_id"] == "C-003"
        assert ambiguous["status"] == "AMBIGUOUS"
        assert short["status"] == "INSUFFICIENT_STOCK"

    asyncio.run(check())


def test_mcp_updates_draft_and_confirms_only_the_current_version():
    async def check():
        original_items = [{"product_id": "B-002", "quantity": 1}]
        created = await server.call_tool("create_bundle_draft", {"items": original_items})
        original = created.structured_content
        identity = {"draft_id": original["draft_id"]}
        prior = {**identity, "version": original["version"]}
        retrieved = await server.call_tool("get_bundle_draft", identity)
        assert retrieved.structured_content == original

        with pytest.raises(ToolError, match="bundle requests 2"):
            await server.call_tool("update_bundle_draft", {**prior, "items": original_items * 2})
        retrieved = await server.call_tool("get_bundle_draft", identity)
        assert retrieved.structured_content == original

        replacement = [{"product_id": "A-001", "quantity": 3}]
        updated = await server.call_tool("update_bundle_draft", {**prior, "items": replacement})
        draft = updated.structured_content
        assert draft == {
            **identity,
            "version": 2,
            "items": [{**replacement[0], "name": "Product A"}],
        }
        retrieved = await server.call_tool("get_bundle_draft", identity)
        assert retrieved.structured_content == draft

        with pytest.raises(ToolError, match="version mismatch"):
            await server.call_tool("update_bundle_draft", {**prior, "items": original_items})
        with pytest.raises(ToolError, match="version mismatch"):
            await server.call_tool("confirm_bundle", prior)

        current = {**identity, "version": draft["version"]}
        confirmed = await server.call_tool("confirm_bundle", current)
        assert confirmed.structured_content["items"] == draft["items"]
        with pytest.raises(ToolError, match="already confirmed"):
            await server.call_tool("update_bundle_draft", {**current, "items": original_items})

    asyncio.run(check())


@pytest.mark.parametrize("products", [[], [{"name": "Product A", "quantity": "2"}]])
def test_mcp_tool_rejects_invalid_requests(products):
    async def check():
        with pytest.raises(ToolError, match="validation error"):
            await server.call_tool("resolve_products", {"products": products})

    asyncio.run(check())


def test_mcp_creates_draft_from_lookup_ids():
    async def check():
        lookup = await server.call_tool("resolve_products", {
            "products": [{"name": "Large Product C", "quantity": 2}],
        })
        product_id = lookup.structured_content["results"][0]["candidates"][0]["product_id"]

        result = await server.call_tool("create_bundle_draft", {"items": [
            {"product_id": product_id, "quantity": 2},
            {"product_id": product_id, "quantity": 3},
        ]})

        draft = result.structured_content
        assert draft["draft_id"]
        assert draft["version"] == 1
        assert draft["items"] == [
            {"product_id": "C-003", "name": "Large Product C", "quantity": 5},
        ]

    asyncio.run(check())


@pytest.mark.parametrize(("items", "error"), [
    ([], "validation error"),
    ([{"product_id": "missing", "quantity": 1}], "Unknown product ID"),
    ([{"product_id": "A-001", "quantity": 0}], "validation error"),
    ([{"product_id": "B-002", "quantity": 1}] * 2, "bundle requests 2"),
])
def test_mcp_rejects_invalid_drafts(items, error):
    async def check():
        with pytest.raises(ToolError, match=error):
            await server.call_tool("create_bundle_draft", {"items": items})

    asyncio.run(check())


def test_mcp_confirms_reviewed_version_and_retries_idempotently(monkeypatch):
    from uuid import uuid4

    from inventory import mock_lookup

    async def check():
        created = await server.call_tool("create_bundle_draft", {
            "items": [{"product_id": "B-002", "quantity": 1}],
        })
        draft = created.structured_content
        args = {"draft_id": draft["draft_id"], "version": draft["version"]}

        with pytest.raises(ToolError, match="Draft not found"):
            await server.call_tool("confirm_bundle", {**args, "draft_id": str(uuid4())})
        with pytest.raises(ToolError, match="version mismatch"):
            await server.call_tool("confirm_bundle", {**args, "version": 2})

        catalog = mock_lookup.CATALOG
        with monkeypatch.context() as patch:
            patch.setattr(mock_lookup, "CATALOG", tuple(
                product.model_copy(update={"available_quantity": 0}) for product in catalog
            ))
            with pytest.raises(ToolError, match="has 0 available"):
                await server.call_tool("confirm_bundle", args)

        confirmed = await server.call_tool("confirm_bundle", args)
        bundle = confirmed.structured_content
        assert bundle["status"] == "CONFIRMED"
        assert bundle["bundle_id"] != draft["draft_id"]
        assert bundle["draft_id"] == draft["draft_id"]
        assert bundle["items"] == draft["items"]

        repeat = await server.call_tool("confirm_bundle", args)
        assert repeat.structured_content == bundle

    asyncio.run(check())
