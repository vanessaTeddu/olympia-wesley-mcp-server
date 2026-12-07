import asyncio
import json

import httpx
import pytest

from bundle_mcp.prompts import BUNDLE_FIELDS
from bundle_mcp.server import create_server
from bundles.draft import BundleSpec
from fake_portal import TOKEN, FakePortal
from portal.client import PortalClient, PortalSettings

SPEC = {
    "title": "ZZ TEST kit", "category_id": 15, "compounding_type": "503A", "sell": 100, "cost": 20, "minimum": 70,
    "components": [{"product_id": 1661, "quantity": 2}, {"product_id": 1127, "quantity": 1}],
}


class Harness:
    def __init__(self, environment="development"):
        self.portal = FakePortal()
        self.token = TOKEN
        http = httpx.AsyncClient(base_url="https://portal.test", transport=self.portal.transport())
        client = PortalClient(PortalSettings(base_url="https://portal.test", environment=environment), http=http)
        self.server = create_server(client, environment, token_for=lambda ctx: self.token)

    async def prompt(self, name, args=None):
        result = await self.server.get_prompt(name, args or {})
        return result.messages[0].content.text

    async def read(self, uri):
        return [content.content for content in await self.server.read_resource(uri)][0]


def run(coro):
    return asyncio.run(coro)


# ---- prompts


def test_prompts_are_listed_with_optional_described_arguments():
    async def check():
        prompts = {p.name: p for p in await Harness().server.list_prompts()}
        assert set(prompts) == {"new_bundle", "review_inactive_bundles"}
        assert prompts["new_bundle"].title == "Create a new bundle"
        args = prompts["new_bundle"].arguments
        assert [a.name for a in args] == [name for name, _, _ in BUNDLE_FIELDS]
        assert all(a.required is False and a.description for a in args)
        assert next(a for a in args if a.name == "products").description.startswith("Required.")

    run(check())


def test_new_bundle_prompt_covers_every_bundle_field():
    # Adding a field to BundleSpec must add it to the prompt too, so the prompt asks for everything a draft takes.
    prompt_to_spec = {"products": "components", "category": "category_id", "storage_instruction": "storage_instruction_id"}
    covered = {prompt_to_spec.get(name, name) for name, _, _ in BUNDLE_FIELDS}
    assert covered == set(BundleSpec.model_fields)


def test_new_bundle_prompt_lists_what_was_given_and_what_is_missing():
    async def check():
        h = Harness(environment="staging")
        text = await h.prompt("new_bundle", {
            "title": "Recovery kit", "products": "2x zinc, 1x B12", "category": "IV Kits", "sell": "100", "vial_count": "2",
        })
        assert "in the STAGING portal" in text
        assert "- Bundle name: Recovery kit" in text and "- Products and quantities: 2x zinc, 1x B12" in text
        assert "- Category: IV Kits" in text and "- Price: 100" in text and "- Vial count: 2" in text
        assert "- Cost: (not given)" in text and "- Storage instruction: (not given)" in text
        assert "ask me for everything still missing in one message" in text
        assert "Do not create the bundle until I approve the exact draft version" in text
        blank = await h.prompt("new_bundle")
        assert blank.count("(not given)") == len(BUNDLE_FIELDS)
        assert h.portal.requests == []  # a prompt only fills in the chat

    run(check())


def test_review_prompt_only_reads():
    async def check():
        text = await Harness().prompt("review_inactive_bundles", {"name_contains": "wellness"})
        assert 'inactive bundles in the DEVELOPMENT portal whose name contains "wellness"' in text
        assert "Do not create or change anything" in text

    run(check())


def test_prompt_arguments_are_limited_in_length():
    async def check():
        with pytest.raises(Exception, match="Error rendering prompt new_bundle"):
            await Harness().prompt("new_bundle", {"products": "x" * 501})

    run(check())


# ---- resources


def test_resources_are_listed():
    async def check():
        server = Harness().server
        assert [str(r.uri) for r in await server.list_resources()] == ["bundles://guide"]
        assert [t.uri_template for t in await server.list_resource_templates()] == ["bundles://bundle/{product_id}"]

    run(check())


def test_guide_resource_needs_no_portal_call():
    async def check():
        h = Harness(environment="production")
        guide = await h.read("bundles://guide")
        assert guide.startswith("# How product bundles work (PRODUCTION portal)")
        assert "Filled from the components" in guide and "Saved as 0" in guide and "saved inactive" in guide
        assert h.portal.requests == []

    run(check())


def test_bundle_resource_reads_a_created_bundle_as_the_user():
    async def check():
        h = Harness()
        draft = (await h.server.call_tool("create_bundle_draft", {"bundle": SPEC})).structured_content
        confirmed = (await h.server.call_tool(
            "confirm_bundle", {"draft_id": draft["draft_id"], "version": draft["version"]})).structured_content
        bundle = json.loads(await h.read(f"bundles://bundle/{confirmed['product_id']}"))
        assert bundle["product_id"] == confirmed["product_id"] and bundle["name"] == "ZZ TEST kit"
        assert {(c["product_id"], c["quantity"]) for c in bundle["components"]} == {(1661, 2), (1127, 1)}
        last = h.portal.requests[-1]
        assert last.url.path == f"/mcp/bundles/{confirmed['product_id']}"
        assert last.headers["Authorization"] == f"Bearer {TOKEN}"

    run(check())


def test_bundle_resource_reports_an_unknown_bundle():
    async def check():
        with pytest.raises(Exception, match="Bundle not found"):
            await Harness().read("bundles://bundle/99999")

    run(check())


@pytest.mark.parametrize("product_id", ["0", "abc", "-5"])
def test_bundle_resource_rejects_bad_ids_without_calling_the_portal(product_id):
    async def check():
        h = Harness()
        with pytest.raises(Exception):
            await h.read(f"bundles://bundle/{product_id}")
        assert h.portal.requests == []

    run(check())


def test_bundle_resource_with_an_expired_token_says_so():
    async def check():
        h = Harness()
        h.portal.revoked.add(TOKEN)
        with pytest.raises(Exception, match="session is missing, invalid or expired"):
            await h.read("bundles://bundle/2000")

    run(check())
