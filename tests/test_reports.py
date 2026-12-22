import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from fake_portal import TOKEN
from reports_mcp.server import create_server as create_reports_server
from test_mcp_server import Harness, run

RANGE = {"from_date": "2026-12-10", "to_date": "2026-12-17"}


class ReportsHarness(Harness):
    """The fake portal behind the reports server (the bundle server no longer has the report tools)."""

    def __init__(self, transport=None, environment="development"):
        super().__init__(transport, environment, factory=create_reports_server)


def test_list_resellers_returns_every_reseller_to_pick_from():
    async def check():
        harness = ReportsHarness()
        result = await harness.call("list_resellers")
        assert result["total"] == 2 and [r["id"] for r in result["resellers"]] == [41, 42]
        assert "q" not in harness.portal.requests[-1].url.params
        assert harness.portal.requests[-1].headers["Authorization"] == f"Bearer {TOKEN}"

    run(check())


def test_list_resellers_searches_by_name():
    async def check():
        harness = ReportsHarness()
        result = await harness.call("list_resellers", {"search": " wilbert "})
        assert [r["name"] for r in result["resellers"]] == ["Brian Wilbert"]
        assert harness.portal.requests[-1].url.params["q"] == "wilbert"

    run(check())


def test_commission_report_gives_totals_and_a_portal_excel_link_but_no_rows():
    async def check():
        harness = ReportsHarness()
        result = await harness.call("get_commission_report", {"reseller_id": 41, **RANGE})
        assert result["reseller"]["name"] == "Brian Wilbert" and result["row_count"] == 240
        assert result["totals"] == {"sold": 1000.5, "cost": 1200.0, "difference": -199.5}
        assert result["excel_url"] == "https://portal.test/reports/commission_report/41/2026-12-10/2026-12-17/xlsx"
        assert "rows" not in result
        assert dict(harness.portal.requests[-1].url.params) == {"reseller_id": "41", "from": "2026-12-10", "to": "2026-12-17"}

    run(check())


def test_commission_report_keeps_withheld_totals_empty():
    async def check():
        harness = ReportsHarness()
        harness.portal.hide_totals = True
        result = await harness.call("get_commission_report", {"reseller_id": 41, **RANGE})
        assert result["totals"] is None

    run(check())


def test_commission_report_passes_the_promo_summary_through():
    async def check():
        harness = ReportsHarness()
        result = await harness.call("get_commission_report", {"reseller_id": 41, **RANGE})
        assert result["promo"] == {
            "order_count": 3, "code_count": 2, "estimated_orders": 1, "total_discount": 50.25, "total_after_promo": 950.25,
        }

    run(check())


def test_commission_report_keeps_withheld_promo_money_empty():
    async def check():
        harness = ReportsHarness()
        harness.portal.hide_totals = True
        result = await harness.call("get_commission_report", {"reseller_id": 41, **RANGE})
        assert result["totals"] is None
        assert result["promo"]["total_discount"] is None and result["promo"]["total_after_promo"] is None
        assert result["promo"]["order_count"] == 3  # counts are not money

    run(check())


def test_commission_report_works_with_a_portal_that_sends_no_promo():
    async def check():
        harness = ReportsHarness()
        harness.portal.promo = None
        result = await harness.call("get_commission_report", {"reseller_id": 41, **RANGE})
        assert result["promo"] is None and result["totals"]["sold"] == 1000.5

    run(check())


@pytest.mark.parametrize("args", [
    {"reseller_id": 41, "from_date": "2026-12-17", "to_date": "2026-12-10"},
    {"reseller_id": 41, "from_date": "12/10/2026", "to_date": "2026-12-17"},
    {"reseller_id": 0, **RANGE},
    {"reseller_id": "41", **RANGE},
])
def test_commission_report_bad_input_never_reaches_the_portal(args):
    async def check():
        harness = ReportsHarness()
        with pytest.raises(ToolError):
            await harness.call("get_commission_report", args)
        assert harness.portal.requests == []

    run(check())


@pytest.mark.parametrize("status,code", [(403, "missing_permission"), (503, "reports_unavailable"), (503, "report_failed")])
def test_report_refusals_reach_the_model_with_the_portal_message(status, code):
    async def check():
        harness = ReportsHarness()
        harness.portal.report_error = (status, code)
        for name, args in (("list_resellers", {}), ("get_commission_report", {"reseller_id": 41, **RANGE})):
            with pytest.raises(ToolError, match=code):
                await harness.call(name, args)

    run(check())


def test_an_expired_session_says_to_sign_in_again():
    async def check():
        harness = ReportsHarness()
        harness.portal.revoked.add(TOKEN)
        with pytest.raises(ToolError, match="session is missing"):
            await harness.call("list_resellers")

    run(check())


@pytest.mark.parametrize("path", ["https://elsewhere.example/file", "@elsewhere.example/file", "//elsewhere.example/file"])
def test_a_download_path_that_leaves_the_portal_is_refused(path):
    async def check():
        harness = ReportsHarness()
        harness.portal.download_path = path
        with pytest.raises(ToolError, match="download path"):
            await harness.call("get_commission_report", {"reseller_id": 41, **RANGE})

    run(check())


# ---- calculate_commission (the portal does the arithmetic; the server checks the rules before asking)

PAYOUT = {"reseller_id": 41, "default_rate_pct": 10, **RANGE}


def test_calculate_commission_sends_the_rules_and_gives_a_portal_excel_link():
    async def check():
        harness = ReportsHarness()
        rates = [{"match": "Liraglutide", "rate_pct": 12.5}]
        result = await harness.call(
            "calculate_commission", {**PAYOUT, "product_rates": rates, "extra_excluded_categories": ["Third Party Supplies"]}
        )
        params = harness.portal.requests[-1].url.params
        assert harness.portal.requests[-1].url.path == "/mcp/reports/reseller-commission-payout"
        assert params["default_rate_pct"] == "10"
        assert json.loads(params["product_rates"]) == [{"match": "Liraglutide", "rate_pct": 12.5}]
        assert json.loads(params["extra_excluded_categories"]) == ["Third Party Supplies"]
        assert result["totals"]["commission"] == 90.0 and result["excluded_categories"] == ["OTC", "Supplies", "DrugZone Supplies", "Third Party IV Supplies", "Third Party Supplies"]
        assert result["overrides"][0]["match"] == "Liraglutide"
        assert result["excel_url"].startswith("https://portal.test/reports/commission_report/41/2026-12-10/2026-12-17/payout-xlsx?")
        assert result["promo_codes_applied"] is False
        assert "rows" not in result

    run(check())


def test_calculate_commission_sends_a_plain_rate_without_extra_zeros():
    async def check():
        harness = ReportsHarness()
        await harness.call("calculate_commission", {**PAYOUT, "default_rate_pct": 7.5})
        params = harness.portal.requests[-1].url.params
        assert params["default_rate_pct"] == "7.5"
        assert "product_rates" not in params and "extra_excluded_categories" not in params

    run(check())


@pytest.mark.parametrize("change", [
    {"default_rate_pct": 100.5},
    {"default_rate_pct": -1},
    {"default_rate_pct": "10"},
    {"product_rates": [{"match": "", "rate_pct": 5}]},
    {"product_rates": [{"match": "A", "rate_pct": 101}]},
    {"product_rates": [{"match": "A", "rate_pct": 5}] * 51},
    {"extra_excluded_categories": [""]},
    {"from_date": "2026-12-17", "to_date": "2026-12-10"},
])
def test_calculate_commission_bad_rules_never_reach_the_portal(change):
    async def check():
        harness = ReportsHarness()
        with pytest.raises(ToolError):
            await harness.call("calculate_commission", {**PAYOUT, **change})
        assert harness.portal.requests == []

    run(check())


def test_calculate_commission_requires_the_rate_so_it_is_never_guessed():
    async def check():
        harness = ReportsHarness()
        args = {k: v for k, v in PAYOUT.items() if k != "default_rate_pct"}
        with pytest.raises(ToolError):
            await harness.call("calculate_commission", args)
        assert harness.portal.requests == []

    run(check())


def test_calculate_commission_keeps_withheld_totals_empty():
    async def check():
        harness = ReportsHarness()
        harness.portal.hide_totals = True
        result = await harness.call("calculate_commission", PAYOUT)
        assert result["totals"] is None and result["by_category"][0]["sold"] is None

    run(check())


@pytest.mark.parametrize("status,code", [(403, "missing_permission"), (400, "invalid_input"), (503, "reports_unavailable")])
def test_calculate_commission_refusals_reach_the_model(status, code):
    async def check():
        harness = ReportsHarness()
        harness.portal.report_error = (status, code)
        with pytest.raises(ToolError, match=code):
            await harness.call("calculate_commission", PAYOUT)

    run(check())


def test_calculate_commission_refuses_a_download_path_that_leaves_the_portal():
    async def check():
        harness = ReportsHarness()
        harness.portal.download_path = "https://elsewhere.example/file"
        with pytest.raises(ToolError, match="download path"):
            await harness.call("calculate_commission", PAYOUT)

    run(check())


# ---- saved rules: the user is asked "apply as saved, change for this run, or change and save"

SAVE = {"reseller_id": 41, "expected_version": 0, "default_rate_pct": 10}
ASCORBIC = [{"match": "Ascorbic Acid", "rate_pct": 15}]


def test_get_commission_rules_says_nothing_is_saved_and_lists_the_always_excluded_categories():
    async def check():
        harness = ReportsHarness()
        result = (await harness.call("get_commission_rules", {"reseller_id": 41}))["rules"]
        assert result["version"] is None and result["default_rate_pct"] is None
        assert result["always_excluded"] == ["OTC", "Supplies", "DrugZone Supplies", "Third Party IV Supplies"]
        assert result["reseller"]["name"] == "Brian Wilbert"

    run(check())


async def propose_and_approve(harness, **change):
    """Propose through the MCP tool, then stand in for the administrator's click in the portal."""
    await harness.call("propose_commission_rules", {**SAVE, **change})
    harness.portal.approve(len(harness.portal.proposals))


def test_proposing_rules_saves_nothing_and_gives_the_approval_link():
    async def check():
        harness = ReportsHarness()
        result = await harness.call("propose_commission_rules", {**SAVE, "product_rates": ASCORBIC, "note": " Dec 2026 deal "})
        assert result["approve_url"].startswith("http") and result["approve_url"].endswith("/reports/commission_rule_proposal/1")
        assert result["expires_at"]
        assert harness.portal.requests[-1].url.path == "/mcp/reports/commission-rules/proposals"
        body = json.loads(harness.portal.requests[-1].content)
        assert body == {"reseller_id": 41, "expected_version": 0, "default_rate_pct": "10",
                        "product_rates": ASCORBIC, "note": "Dec 2026 deal"}
        shown = (await harness.call("get_commission_rules", {"reseller_id": 41}))["rules"]
        assert shown["version"] is None and 41 not in harness.portal.saved_rules

    run(check())


def test_rules_show_up_only_after_an_administrator_approves():
    async def check():
        harness = ReportsHarness()
        await propose_and_approve(harness, product_rates=ASCORBIC)
        shown = (await harness.call("get_commission_rules", {"reseller_id": 41}))["rules"]
        assert shown["version"] == 1 and shown["product_rates"] == ASCORBIC

    run(check())


def test_proposing_on_top_of_a_newer_version_proposes_nothing_and_shows_the_current_rules():
    async def check():
        harness = ReportsHarness()
        await propose_and_approve(harness)  # version 1
        with pytest.raises(ToolError, match="Nothing was done") as error:
            await harness.call("propose_commission_rules", {**SAVE, "default_rate_pct": 20})  # still expects 0
        assert '"version": 1' in str(error.value) and '"default_rate_pct": 10.0' in str(error.value)
        assert len(harness.portal.proposals) == 1

    run(check())


def test_an_approval_link_that_leaves_the_portal_is_refused():
    async def check():
        harness = ReportsHarness()
        harness.portal.approve_path = "https://elsewhere.example/approve/"
        with pytest.raises(ToolError):
            await harness.call("propose_commission_rules", SAVE)

    run(check())


def test_calculate_commission_with_saved_rules_sends_only_the_version():
    async def check():
        harness = ReportsHarness()
        await propose_and_approve(harness, product_rates=ASCORBIC)
        result = await harness.call("calculate_commission", {"reseller_id": 41, **RANGE, "rules_version": 1})
        params = harness.portal.requests[-1].url.params
        assert dict(params) == {"reseller_id": "41", "from": "2026-12-10", "to": "2026-12-17", "rules_version": "1"}
        assert result["rules_source"]["type"] == "saved" and result["rules_source"]["version"] == 1
        assert result["default_rate_pct"] == 10.0 and result["overrides"][0]["match"] == "Ascorbic Acid"
        assert result["excel_url"].endswith("/payout-xlsx?rules_version=1")

    run(check())


def test_a_one_off_run_says_it_was_not_saved():
    async def check():
        harness = ReportsHarness()
        result = await harness.call("calculate_commission", {"reseller_id": 41, **RANGE, "default_rate_pct": 12})
        assert result["rules_source"] == {"type": "one_off", "version": None, "saved_by": None, "saved_at": None}
        assert 41 not in harness.portal.saved_rules

    run(check())


def test_calculate_commission_with_an_out_of_date_version_shows_the_current_rules():
    async def check():
        harness = ReportsHarness()
        await propose_and_approve(harness)
        await propose_and_approve(harness, expected_version=1, default_rate_pct=8)  # version 2
        with pytest.raises(ToolError, match="current saved rules") as error:
            await harness.call("calculate_commission", {"reseller_id": 41, **RANGE, "rules_version": 1})
        assert '"version": 2' in str(error.value) and '"default_rate_pct": 8.0' in str(error.value)

    run(check())


@pytest.mark.parametrize("args", [
    {"rules_version": 1, "default_rate_pct": 10},
    {"rules_version": 1, "product_rates": ASCORBIC},
    {"rules_version": 1, "extra_excluded_categories": ["Dental"]},
    {},
    {"product_rates": ASCORBIC},
    {"rules_version": 0},
])
def test_calculate_commission_needs_exactly_one_way_to_give_the_rules(args):
    async def check():
        harness = ReportsHarness()
        with pytest.raises(ToolError):
            await harness.call("calculate_commission", {"reseller_id": 41, **RANGE, **args})
        assert harness.portal.requests == []

    run(check())


def test_calculate_commission_with_a_version_but_nothing_saved_is_refused_by_the_portal():
    async def check():
        harness = ReportsHarness()
        with pytest.raises(ToolError, match="no saved commission rules"):
            await harness.call("calculate_commission", {"reseller_id": 41, **RANGE, "rules_version": 1})

    run(check())


@pytest.mark.parametrize("change", [
    {"expected_version": -1},
    {"expected_version": "0"},
    {"default_rate_pct": 100.5},
    {"default_rate_pct": -1},
    {"product_rates": [{"match": "", "rate_pct": 5}]},
    {"product_rates": [{"match": "A", "rate_pct": 101}]},
    {"note": "x" * 256},
    {"reseller_id": 0},
])
def test_proposing_bad_rules_never_reaches_the_portal(change):
    async def check():
        harness = ReportsHarness()
        with pytest.raises(ToolError):
            await harness.call("propose_commission_rules", {**SAVE, **change})
        assert harness.portal.requests == []

    run(check())


def test_the_propose_tool_is_marked_as_a_write_and_nothing_can_save():
    async def check():
        tools = {tool.name: tool for tool in await ReportsHarness().server.list_tools()}
        assert not tools["propose_commission_rules"].annotations.read_only_hint
        assert "save_commission_rules" not in tools
        for name in ("get_commission_rules", "calculate_commission", "list_resellers", "get_commission_report"):
            assert tools[name].annotations.read_only_hint

    run(check())


@pytest.mark.parametrize("name,args", [("get_commission_rules", {"reseller_id": 41}), ("propose_commission_rules", SAVE)])
def test_rules_refusals_reach_the_model(name, args):
    async def check():
        harness = ReportsHarness()
        harness.portal.report_error = (403, "missing_permission")
        with pytest.raises(ToolError, match="missing_permission"):
            await harness.call(name, args)

    run(check())
