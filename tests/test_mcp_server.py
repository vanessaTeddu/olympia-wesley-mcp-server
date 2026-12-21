import asyncio
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from bundle_mcp.server import bearer_token, create_server
from fake_portal import OTHER_TOKEN, TOKEN, FakePortal
from portal.client import PortalAuthError, PortalClient, PortalSettings

SPEC = {
    "title": "ZZ TEST kit", "category_id": 15, "compounding_type": "503A", "sell": 100, "cost": 20, "minimum": 70,
    "components": [{"product_id": 1661, "quantity": 2}, {"product_id": 1127, "quantity": 1}],
}


class Harness:
    """A server wired to the fake portal. `token` is the caller's token, changeable between calls."""

    def __init__(self, transport=None, environment="development"):
        self.portal = FakePortal()
        self.token = TOKEN
        http = httpx.AsyncClient(base_url="https://portal.test", transport=transport or self.portal.transport())
        client = PortalClient(PortalSettings(base_url="https://portal.test", environment=environment), http=http)
        self.server = create_server(client, environment, token_for=lambda ctx: self.token)

    async def call(self, name, args=None):
        return (await self.server.call_tool(name, args or {})).structured_content

    def creates(self):
        return [r for r in self.portal.requests if r.method == "POST" and r.url.path == "/mcp/bundles"]


def run(coro):
    return asyncio.run(coro)


def test_tool_discovery_and_structured_results():
    async def check():
        tools = await Harness().server.list_tools()
        assert {tool.name for tool in tools} == {
            "get_bundle_options", "resolve_products", "list_products", "list_bundles", "get_bundle",
            "create_bundle_draft", "get_bundle_draft", "update_bundle_draft", "confirm_bundle",
            "list_resellers", "get_commission_report", "calculate_commission", "get_commission_rules", "save_commission_rules",
        }
        assert all(tool.output_schema is not None for tool in tools)
        # The context argument is injected by the server, never asked of the model.
        assert all("ctx" not in tool.input_schema.get("properties", {}) for tool in tools)

    run(check())


def test_get_bundle_options_names_the_environment():
    async def check():
        result = await Harness(environment="staging").call("get_bundle_options")
        assert result["environment"] == "staging"
        assert {"id": 15, "name": "IV Kits"} in result["options"]["categories"]

    run(check())


def test_resolve_products_retries_only_when_the_active_name_search_misses():
    async def check():
        harness = Harness()
        result = await harness.call("resolve_products", {"products": [
            {"name": "Alpha - Lipoic Acid 25mg/ml", "quantity": 2},
            {"name": "Anastrozole", "quantity": 1},
            {"name": "alcohol swabs (100ct) box", "quantity": 1},
            {"name": "Retired Thing", "quantity": 1},
            {"name": "Imaginary", "quantity": 1},
        ]})
        exact, ambiguous, case_insensitive, retired, missing = result["results"]
        assert exact["status"] == "RESOLVED" and exact["candidates"][0]["product_id"] == 1661
        assert exact["candidates"][0]["cold_ship"] is True and exact["request"]["quantity"] == 2
        assert ambiguous["status"] == "AMBIGUOUS" and {c["product_id"] for c in ambiguous["candidates"]} == {1153, 608}
        assert case_insensitive["status"] == "RESOLVED" and case_insensitive["candidates"][0]["product_id"] == 1127
        assert retired["status"] == "INACTIVE" and retired["total_matches"] == 1
        assert [c["product_id"] for c in retired["candidates"]] == [9002]
        assert missing["status"] == "NOT_FOUND" and missing["total_matches"] == 0
        searches = {}
        for request in harness.portal.requests:
            assert request.url.path == "/mcp/products"
            params = request.url.params
            searches.setdefault(params["q"], []).append(params.get("include_inactive"))
        assert searches == {
            "Alpha - Lipoic Acid 25mg/ml": [None],
            "Anastrozole": [None],
            "alcohol swabs (100ct) box": [None],
            "Retired Thing": [None, "1"],
            "Imaginary": [None, "1"],
        }

    run(check())


def test_a_single_partial_match_is_resolved():
    async def check():
        result = await Harness().call("resolve_products", {"products": [{"name": "Lipoic", "quantity": 1}]})
        assert result["results"][0]["status"] == "RESOLVED"

    run(check())


def test_a_bare_number_is_looked_up_by_product_id():
    async def check():
        harness = Harness()
        result = await harness.call("resolve_products", {"products": [
            {"name": "1661", "quantity": 2},
            {"name": "9001", "quantity": 1},
            {"name": "9002", "quantity": 1},
            {"name": "9003", "quantity": 1},
            {"name": "424242", "quantity": 1},
        ]})
        by_id, controlled, inactive, kit, unknown = result["results"]
        assert by_id["status"] == "RESOLVED" and by_id["total_matches"] == 1 and by_id["request"]["quantity"] == 2
        assert [c["product_id"] for c in by_id["candidates"]] == [1661] and by_id["candidates"][0]["cold_ship"] is True
        # Eligibility is the portal's call at validation: a controlled product is still shown, with its flag.
        assert controlled["status"] == "RESOLVED" and controlled["candidates"][0]["controlled"] == 2
        assert inactive["status"] == "INACTIVE" and inactive["candidates"][0]["product_id"] == 9002
        assert kit["status"] == "NOT_FOUND" and unknown["status"] == "NOT_FOUND"
        paths = [r.url.path for r in harness.portal.requests]
        assert paths.count("/mcp/products") == 0, "an id is not searched as text"
        assert sorted(paths) == sorted(f"/mcp/products/{i}" for i in (1661, 9001, 9002, 9003, 424242))

    run(check())


def test_numbers_that_are_not_product_ids_are_searched_as_names():
    async def check():
        harness = Harness()
        names = ["007", "15 mg", "1.5", "12345678901", "-3"]
        result = await harness.call("resolve_products", {"products": [{"name": n, "quantity": 1} for n in names]})
        assert [r["status"] for r in result["results"]] == ["NOT_FOUND"] * 5
        searches = [r.url.params["q"] for r in harness.portal.requests if r.url.path == "/mcp/products"]
        assert sorted(searches) == sorted(names * 2)
        assert not [r for r in harness.portal.requests if r.url.path.startswith("/mcp/products/")]

    run(check())


def test_ids_and_names_can_be_mixed_and_keep_their_order():
    async def check():
        result = await Harness().call("resolve_products", {"products": [
            {"name": "1127", "quantity": 1}, {"name": "Anastrozole", "quantity": 1}, {"name": "1661", "quantity": 3},
        ]})
        first, second, third = result["results"]
        assert first["status"] == "RESOLVED" and first["candidates"][0]["product_id"] == 1127
        assert second["status"] == "AMBIGUOUS"
        assert third["status"] == "RESOLVED" and third["candidates"][0]["product_id"] == 1661 and third["request"]["quantity"] == 3

    run(check())


def test_an_expired_token_on_an_id_lookup_asks_for_a_new_login():
    async def check():
        harness = Harness()
        harness.portal.revoked.add(TOKEN)
        with pytest.raises(ToolError, match="Log in again"):
            await harness.call("resolve_products", {"products": [{"name": "1661", "quantity": 1}]})

    run(check())


def test_list_products_pages_through_active_products():
    async def check():
        h = Harness()
        first = await h.call("list_products", {"limit": 3})
        assert first["environment"] == "development"
        assert first["total"] == 5 and first["offset"] == 0 and first["next_offset"] == 3
        assert [p["product_id"] for p in first["products"]] == [1661, 1127, 1153]
        assert first["products"][0]["cold_ship"] is True

        last = await h.call("list_products", {"limit": 3, "offset": 3})
        assert [p["product_id"] for p in last["products"]] == [608, 9001] and last["next_offset"] is None
        assert 9002 not in {p["product_id"] for p in first["products"] + last["products"]}  # inactive

        search = h.portal.requests[-1]
        assert search.url.path == "/mcp/products" and "include_inactive" not in search.url.params
        assert search.headers["Authorization"] == f"Bearer {TOKEN}"

    run(check())


def test_list_products_filters_by_name_and_category():
    async def check():
        h = Harness()
        by_name = await h.call("list_products", {"query": "anastrozole"})
        assert {p["product_id"] for p in by_name["products"]} == {1153, 608} and by_name["next_offset"] is None
        by_category = await h.call("list_products", {"category_id": 10})
        assert [p["product_id"] for p in by_category["products"]] == [1127] and by_category["total"] == 1
        empty = await h.call("list_products", {"query": "imaginary"})
        assert empty["products"] == [] and empty["total"] == 0 and empty["next_offset"] is None

    run(check())


@pytest.mark.parametrize("args", [{"limit": 0}, {"limit": 51}, {"offset": -1}, {"query": " "}, {"category_id": 0}, {"limit": "5"}])
def test_list_products_rejects_invalid_arguments(args):
    async def check():
        h = Harness()
        with pytest.raises(ToolError, match="validation error"):
            await h.call("list_products", args)
        assert h.portal.requests == []

    run(check())


def test_list_products_with_an_expired_token_asks_for_a_new_login():
    async def check():
        h = Harness()
        h.portal.revoked.add(TOKEN)
        with pytest.raises(ToolError, match="Log in again"):
            await h.call("list_products")

    run(check())


def _bundle_harness():
    """A portal holding five bundles (higher ids are newer)."""
    h = Harness()
    h.portal.existing_bundles = [
        {"product_id": 3000 + n, "name": f"{name} kit", "active": active, "component_count": 2, "created_at": "2026-11-01 09:30:00"}
        for n, (name, active) in enumerate(
            [("Recovery", True), ("Wellness", True), ("Wellness plus", False), ("IV", False), ("Travel", False)]
        )
    ]
    return h


def test_list_bundles_pages_newest_first():
    async def check():
        h = _bundle_harness()
        first = await h.call("list_bundles", {"limit": 2})
        assert first["environment"] == "development" and first["total"] == 5
        assert [b["product_id"] for b in first["bundles"]] == [3004, 3003] and first["next_offset"] == 2
        last = await h.call("list_bundles", {"limit": 2, "offset": 4})
        assert [b["product_id"] for b in last["bundles"]] == [3000] and last["next_offset"] is None
        sent = h.portal.requests[-1]
        assert sent.headers["Authorization"] == f"Bearer {TOKEN}" and "created_from" not in sent.url.params

    run(check())


def test_list_bundles_by_name_and_status():
    async def check():
        h = _bundle_harness()
        wellness = await h.call("list_bundles", {"query": "wellness"})
        assert [b["product_id"] for b in wellness["bundles"]] == [3002, 3001]
        inactive = await h.call("list_bundles", {"query": "wellness", "status": "inactive"})
        assert [b["product_id"] for b in inactive["bundles"]] == [3002] and inactive["total"] == 1
        active = await h.call("list_bundles", {"status": "active"})
        assert [b["product_id"] for b in active["bundles"]] == [3001, 3000]

    run(check())


def test_list_bundles_works_with_a_portal_that_sends_no_dates():
    async def check():
        h = _bundle_harness()
        h.portal.bundle_dates = False
        everything = await h.call("list_bundles")
        assert everything["total"] == 5 and everything["bundles"][0]["created_at"] is None

    run(check())


def test_list_bundles_includes_bundles_confirmed_here():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": draft["version"]})
        listed = await h.call("list_bundles", {"status": "inactive"})
        assert listed["total"] == 1 and listed["bundles"][0]["name"] == "ZZ TEST kit"

    run(check())


@pytest.mark.parametrize("args", [
    {"limit": 0}, {"limit": 51}, {"offset": -1}, {"query": " "}, {"status": "pending"}, {"limit": "5"},
])
def test_list_bundles_rejects_invalid_arguments(args):
    async def check():
        h = Harness()
        with pytest.raises(ToolError, match="validation error"):
            await h.call("list_bundles", args)
        assert h.portal.requests == []

    run(check())


def test_list_bundles_with_an_expired_token_asks_for_a_new_login():
    async def check():
        h = Harness()
        h.portal.revoked.add(TOKEN)
        with pytest.raises(ToolError, match="Log in again"):
            await h.call("list_bundles")

    run(check())


def test_get_bundle_finds_a_confirmed_bundle_by_name_then_id():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        confirmed = await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": draft["version"]})
        found = await h.call("list_bundles", {"query": "zz test"})
        product_id = found["bundles"][0]["product_id"]
        assert product_id == confirmed["product_id"]

        details = await h.call("get_bundle", {"product_id": product_id})
        assert details["environment"] == "development"
        bundle = details["bundle"]
        assert bundle["product_id"] == product_id and bundle["name"] == "ZZ TEST kit" and bundle["active"] is False
        assert {(c["product_id"], c["quantity"]) for c in bundle["components"]} == {(1661, 2), (1127, 1)}
        assert bundle["is_bundle"] is True  # fields the tool does not name are passed through
        assert h.portal.requests[-1].url.path == f"/mcp/bundles/{product_id}"

    run(check())


def test_get_bundle_reports_an_unknown_id():
    async def check():
        with pytest.raises(ToolError, match="Bundle not found"):
            await Harness().call("get_bundle", {"product_id": 99999})

    run(check())


@pytest.mark.parametrize("args", [{}, {"product_id": 0}, {"product_id": "2000"}, {"product_id": True}])
def test_get_bundle_rejects_invalid_ids(args):
    async def check():
        h = Harness()
        with pytest.raises(ToolError, match="validation error"):
            await h.call("get_bundle", args)
        assert h.portal.requests == []

    run(check())


def test_get_bundle_refuses_an_answer_that_is_not_a_bundle():
    async def check():
        h = Harness(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"status": True})))
        with pytest.raises(ToolError, match="did not answer with a bundle"):
            await h.call("get_bundle", {"product_id": 5})

    run(check())


def test_get_bundle_with_an_expired_token_asks_for_a_new_login():
    async def check():
        h = Harness()
        h.portal.revoked.add(TOKEN)
        with pytest.raises(ToolError, match="Log in again"):
            await h.call("get_bundle", {"product_id": 2000})

    run(check())


@pytest.mark.parametrize("products", [[], [{"name": "Product A", "quantity": "2"}], [{"name": "x", "quantity": 1}] * 21])
def test_resolve_rejects_invalid_requests(products):
    async def check():
        with pytest.raises(ToolError, match="validation error"):
            await Harness().call("resolve_products", {"products": products})

    run(check())


def test_draft_lifecycle_from_draft_to_created_bundle():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        identity = {"draft_id": draft["draft_id"]}
        assert draft["version"] == 1 and draft["valid"] and draft["status"] == "DRAFT"
        assert draft["environment"] == "development"
        assert {w["code"] for w in draft["warnings"]} == {"storage_instruction_missing", "state_restricted"}
        assert "validation_hash" not in str(draft)  # the hash stays on the server
        assert "version 1" in draft["next_step"]
        assert await h.call("get_bundle_draft", identity) == draft

        updated = await h.call("update_bundle_draft", {**identity, "version": 1, "bundle": {**SPEC, "vial_count": 2, "storage_instruction_id": 3}})
        assert updated["version"] == 2 and updated["bundle"]["vial_count"] == 2
        assert [w["code"] for w in updated["warnings"]] == ["state_restricted"]  # the one warning nothing can clear

        with pytest.raises(ToolError, match="version mismatch"):
            await h.call("update_bundle_draft", {**identity, "version": 1, "bundle": SPEC})
        with pytest.raises(ToolError, match="version mismatch"):
            await h.call("confirm_bundle", {**identity, "version": 1})
        assert h.creates() == []  # nothing is written until the current version is confirmed

        created = await h.call("confirm_bundle", {**identity, "version": 2})
        assert created["status"] == "CREATED" and created["product_id"] == 2000 and created["active"] is False
        assert created["environment"] == "development" and "inactive" in created["note"]

        request = h.creates()[0]
        body = __import__("json").loads(request.content)
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["Idempotency-Key"] == hashlib.sha256(body["validation_hash"].encode()).hexdigest()
        assert body["title"] == "ZZ TEST kit" and body["category"] == 15 and body["vial_count"] == 2

        repeat = await h.call("confirm_bundle", {**identity, "version": 2})
        assert repeat["product_id"] == 2000 and repeat["replayed"] is True
        assert len(h.portal.created) == 1 and len(h.creates()) == 1
        assert (await h.call("get_bundle_draft", identity))["status"] == "CREATED"
        with pytest.raises(ToolError, match="already created"):
            await h.call("update_bundle_draft", {**identity, "version": 2, "bundle": SPEC})

    run(check())


@pytest.mark.parametrize("bundle_type,other", [("503B", "503A"), ("503A", "503B")])
def test_a_bundle_takes_products_of_its_own_type_and_supplies_only(bundle_type, other):
    async def check():
        h = Harness()
        wanted = {**SPEC, "compounding_type": bundle_type}  # 1661 is a drug, 1127 is a supply (alcohol swabs)
        h.portal.catalog[1661]["compounding_type"] = other
        h.portal.catalog[1127]["compounding_type"] = other  # a supply is allowed whatever its flag says
        draft = await h.call("create_bundle_draft", {"bundle": wanted})
        assert draft["valid"] is False
        assert [(e["field"], e["code"]) for e in draft["errors"]] == [("components.0", f"component_not_{bundle_type.lower()}")]

        h.portal.catalog[1661]["compounding_type"] = bundle_type
        fixed = await h.call("update_bundle_draft", {"draft_id": draft["draft_id"], "version": 1, "bundle": wanted})
        assert fixed["valid"] is True and fixed["summary"]["compounding_type"] == bundle_type
        created = await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": 2})
        assert created["bundle"]["compounding_type"] == bundle_type

    run(check())


def test_a_bundle_with_no_answer_is_503b_and_still_checked():
    async def check():
        h = Harness()
        unanswered = {key: value for key, value in SPEC.items() if key != "compounding_type"}
        refused = await h.call("create_bundle_draft", {"bundle": unanswered})  # 1661 is 503A
        assert [e["code"] for e in refused["errors"]] == ["component_not_503b"]

        h.portal.catalog[1661]["compounding_type"] = "503B"
        draft = await h.call("create_bundle_draft", {"bundle": unanswered})
        assert draft["valid"] is True and draft["summary"]["compounding_type"] == "503B"
        assert "compounding_type_not_set" in {w["code"] for w in draft["warnings"]}

    run(check())


def test_the_user_is_told_a_new_bundle_is_blocked_in_california():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        warning = next(w for w in draft["warnings"] if w["code"] == "state_restricted")
        assert "California" in warning["message"] and draft["summary"]["restricted_states"] == ["CA"]

        created = await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": 1})
        assert created["bundle"]["restricted_states"] == ["CA"]
        found = await h.call("get_bundle", {"product_id": created["product_id"]})
        assert "CA" in str(found)

    run(check())


@pytest.mark.parametrize("given,expected", [({}, 2), ({"vial_count": 0}, 0), ({"vial_count": 5}, 5)])
def test_vials_are_counted_unless_the_user_gives_a_number(given, expected):
    async def check():
        h = Harness()  # SPEC holds sterile 1661 (the vial) and 1127, a supply
        spec = {key: value for key, value in SPEC.items() if key != "vial_count"}
        draft = await h.call("create_bundle_draft", {"bundle": {**spec, **given}})
        assert draft["valid"] and draft["summary"]["vial_count"] == expected

    run(check())


def test_a_portal_without_the_new_rules_cannot_create_a_bundle():
    async def check():
        h = Harness()
        h.portal.reports_rules = False
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        assert draft["valid"] is False and [e["code"] for e in draft["errors"]] == ["portal_out_of_date"]
        with pytest.raises(ToolError, match="validation errors"):
            await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": 1})
        assert h.creates() == [] and h.portal.created == []

    run(check())


def test_a_portal_rolled_back_after_review_creates_nothing():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        identity = {"draft_id": draft["draft_id"]}
        h.portal.reports_rules = False
        with pytest.raises(ToolError, match="no longer passes validation"):
            await h.call("confirm_bundle", {**identity, "version": 1})
        updated = await h.call("get_bundle_draft", identity)
        assert updated["version"] == 2 and updated["valid"] is False
        assert h.portal.created == []

    run(check())


def test_lookups_show_503a_or_503b_and_supplies():
    async def check():
        h = Harness()
        h.portal.catalog[1661]["compounding_type"] = "503B"
        products = {p["product_id"]: p for p in (await h.call("list_products", {"limit": 50}))["products"]}
        assert (products[1661]["compounding_type"], products[1661]["is_supply"]) == ("503B", False)
        assert (products[1127]["compounding_type"], products[1127]["is_supply"]) == ("503A", True)

    run(check())


def test_an_invalid_draft_shows_errors_and_cannot_be_confirmed():
    async def check():
        h = Harness()
        bad = {**SPEC, "components": [{"product_id": 9001, "quantity": 1}, {"product_id": 1127, "quantity": 1}]}
        draft = await h.call("create_bundle_draft", {"bundle": bad})
        assert draft["valid"] is False and draft["summary"] is None
        assert draft["errors"][0]["code"] == "controlled" and "errors" in draft["next_step"]
        with pytest.raises(ToolError, match="validation errors"):
            await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": 1})
        assert h.creates() == []

        fixed = await h.call("update_bundle_draft", {"draft_id": draft["draft_id"], "version": 1, "bundle": SPEC})
        assert fixed["valid"] is True and fixed["version"] == 2

    run(check())


def test_changed_catalog_after_review_forces_a_new_review():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        args = {"draft_id": draft["draft_id"], "version": 1}
        h.portal.sell_markup = 5  # the portal now describes the bundle differently

        with pytest.raises(ToolError, match="changed since it was reviewed.*version 2"):
            await h.call("confirm_bundle", args)
        assert h.portal.created == []
        current = await h.call("get_bundle_draft", {"draft_id": draft["draft_id"]})
        assert current["version"] == 2 and current["summary"]["sell"] == 105
        with pytest.raises(ToolError, match="version mismatch"):
            await h.call("confirm_bundle", args)  # the old approval cannot be reused

        created = await h.call("confirm_bundle", {**args, "version": 2})
        assert created["product_id"] == 2000 and len(h.portal.created) == 1

    run(check())


def test_a_product_that_stops_qualifying_after_review_is_reported():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        h.portal.catalog[1127]["active"] = False
        with pytest.raises(ToolError, match="no longer passes validation.*version 2"):
            await h.call("confirm_bundle", {"draft_id": draft["draft_id"], "version": 1})
        current = await h.call("get_bundle_draft", {"draft_id": draft["draft_id"]})
        assert current["version"] == 2 and current["valid"] is False and current["errors"]
        assert h.portal.created == []

    run(check())


def test_drafts_belong_to_the_person_who_made_them():
    async def check():
        h = Harness()
        draft = await h.call("create_bundle_draft", {"bundle": SPEC})
        args = {"draft_id": draft["draft_id"], "version": 1}
        h.token = OTHER_TOKEN
        for name, payload in [
            ("get_bundle_draft", {"draft_id": draft["draft_id"]}),
            ("update_bundle_draft", {**args, "bundle": SPEC}),
            ("confirm_bundle", args),
        ]:
            with pytest.raises(ToolError, match="Draft not found"):
                await h.call(name, payload)
        assert h.creates() == []
        h.token = TOKEN
        assert (await h.call("get_bundle_draft", {"draft_id": draft["draft_id"]}))["version"] == 1

    run(check())


def test_unknown_draft_id():
    async def check():
        with pytest.raises(ToolError, match="Draft not found"):
            await Harness().call("get_bundle_draft", {"draft_id": str(uuid4())})

    run(check())


def test_expired_token_tells_the_user_to_log_in_again_without_echoing_the_token():
    async def check():
        h = Harness()
        h.token = "c3" * 32  # well formed, but the portal does not know it
        with pytest.raises(ToolError, match="(?i)log in again") as raised:
            await h.call("create_bundle_draft", {"bundle": SPEC})
        assert "c3c3" not in str(raised.value) and "development" in str(raised.value)

    run(check())


def test_portal_outage_is_a_clear_tool_error():
    def down(request):
        raise httpx.ConnectError("refused", request=request)

    async def check():
        with pytest.raises(ToolError, match="Could not reach the portal"):
            await Harness(transport=httpx.MockTransport(down)).call("get_bundle_options")

    run(check())


@pytest.mark.parametrize("bundle", [
    {**SPEC, "components": []}, {**SPEC, "title": " "}, {**SPEC, "category_id": 0}, {**SPEC, "vial_count": -1},
])
def test_invalid_shapes_never_reach_the_portal(bundle):
    async def check():
        h = Harness()
        with pytest.raises(ToolError, match="validation error"):
            await h.call("create_bundle_draft", {"bundle": bundle})
        assert h.portal.requests == []

    run(check())


# -- the token comes from the request header

def test_bearer_token_reads_the_authorization_header():
    ctx = lambda headers: SimpleNamespace(headers=headers)  # noqa: E731
    assert bearer_token(ctx({"Authorization": f"Bearer {TOKEN}"})) == TOKEN
    assert bearer_token(ctx({"authorization": f"bearer  {TOKEN} "})) == TOKEN
    for headers in ({}, None, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"}, {"X-Token": TOKEN}):
        with pytest.raises(PortalAuthError):
            bearer_token(ctx(headers))


def mcp_post(client, body, token=TOKEN):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", json=body, headers=headers)


def test_token_travels_from_the_http_header_to_the_portal():
    """Through the real transport: the Authorization header of the MCP request is the token the portal sees."""
    from starlette.testclient import TestClient

    portal = FakePortal()
    http = httpx.AsyncClient(base_url="https://portal.test", transport=portal.transport())
    server = create_server(PortalClient(PortalSettings(base_url="https://portal.test", environment="staging"), http=http), "staging")
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_bundle_options", "arguments": {}}}

    with TestClient(server.streamable_http_app(stateless_http=True, json_response=True), base_url="http://127.0.0.1:8000") as client:
        ok = mcp_post(client, call, token=OTHER_TOKEN)
        assert ok.status_code == 200, ok.text
        assert ok.json()["result"]["structuredContent"]["environment"] == "staging"
        assert portal.requests[-1].headers["Authorization"] == f"Bearer {OTHER_TOKEN}"

        missing = mcp_post(client, call, token=None).json()["result"]
        assert missing["isError"] is True and "log in again" in missing["content"][0]["text"].lower()
