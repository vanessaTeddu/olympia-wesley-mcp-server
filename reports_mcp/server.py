"""Expose commission reports over MCP Streamable HTTP, backed by one portal environment."""

import logging
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any
from urllib.parse import urlsplit

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, StringConstraints

from bundle_mcp.oauth import PortalOAuthProvider, add_login_page
from mcp_common import (
    TokenProvider,
    bearer_token,
    extra_redirects_from_env,
    log_mcp_message,
    make_failure,
    public_url_from_env,
    serve,
    start_logging,
)
from portal.client import (
    CategoryTotal,
    CommissionRules,
    PayoutSummary,
    PayoutTotals,
    PortalClient,
    PortalError,
    PortalSettings,
    PromoSummary,
    RateGroup,
    RateOverride,
    Reseller,
    ReportTotals,
    RulesSource,
)
from reports_mcp.instructions import server_instructions

MAX_PRODUCT_RATES = 50
MAX_EXTRA_CATEGORIES = 20


class ResellerChoices(BaseModel):
    environment: str
    resellers: list[Reseller]
    total: int = Field(description="How many resellers match. If it is more than listed, ask the user to narrow the search.")


class CommissionReportResult(BaseModel):
    environment: str
    reseller: Reseller
    from_date: date
    to_date: date
    row_count: int
    totals: ReportTotals | None = Field(description="None when the portal does not show this user money totals.")
    promo: PromoSummary | None = Field(
        default=None,
        description=(
            "Promo discounts on this report's orders. None when the portal could not work them out or does not send "
            "them: then tell the user promo discounts are unavailable for this report. Otherwise tell the user the "
            "promo total and the total after promo. If estimated_orders is above 0, say that many orders are approximate."
        ),
    )
    excel_url: str = Field(description="Give this link to the user. It opens the Excel report in the portal.")


class ProductRate(BaseModel):
    match: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] = Field(
        description="Text in the product name, as the user said it, such as 'Liraglutide'. It applies to every product whose name contains it."
    )
    rate_pct: Annotated[float, Field(strict=True, ge=0, le=100)] = Field(description="Commission percent for those products.")


class SavedRulesResult(BaseModel):
    environment: str
    rules: CommissionRules = Field(
        description="version is null when nothing is saved yet. Show these to the user before any run, and always_excluded too."
    )


class RulesProposed(BaseModel):
    environment: str
    approve_url: str = Field(description="Give this link to the user. Nothing is saved until an admin approves it there.")
    expires_at: str


class CommissionResult(BaseModel):
    environment: str
    reseller: Reseller
    from_date: date
    to_date: date
    default_rate_pct: float
    rules_source: RulesSource = Field(description="Saved rules (with version) or one-off rules. Tell the user which.")
    excluded_categories: list[str] = Field(description="Categories that earn no commission.")
    summary: PayoutSummary
    totals: PayoutTotals | None = Field(description="None when the portal does not show this user money totals.")
    by_category: list[CategoryTotal]
    rate_groups: list[RateGroup]
    overrides: list[RateOverride] = Field(description="For each product-specific rate, the products it matched.")
    warnings: list[str] = Field(description="Tell the user every one of these.")
    excel_url: str = Field(description="Give this link to the user. It opens the Excel with each line's commission.")
    promo_codes_applied: bool = Field(default=False, description="Always false. Promo code deductions are not done yet.")


def _rate_text(rate: float) -> str:
    """A percent as the portal wants it: '10', '7.5', '12.25'."""
    return f"{rate:.2f}".rstrip("0").rstrip(".")


def create_server(
    portal: PortalClient, environment: str, token_for: TokenProvider = bearer_token, public_url: str | None = None,
    extra_redirects: tuple[str, ...] = (),
) -> MCPServer:
    """Build the reports server for one portal environment. Every tool acts as the person whose token the request
    carries.

    Without public_url, each request carries a portal token in `Authorization: Bearer <token>`. With public_url
    (the address people's browsers reach this server at), people sign in through the chat app with OAuth instead,
    and the server keeps their portal token. extra_redirects are further exact sign-in return addresses to accept
    besides Claude's, ChatGPT's and localhost.
    """
    oauth: dict[str, Any] = {}
    provider: PortalOAuthProvider | None = None
    if public_url is not None:
        public_url = public_url.rstrip("/")
        provider = PortalOAuthProvider(portal, public_url, extra_redirects=extra_redirects)
        token_for = provider.portal_token_for_request
        oauth = {
            "auth_server_provider": provider,
            "auth": AuthSettings(
                issuer_url=public_url,
                resource_server_url=f"{public_url}/mcp",
                client_registration_options=ClientRegistrationOptions(enabled=True),
                validate_token_resource=True,
            ),
        }
    server = MCPServer(
        f"Reports ({environment})",
        instructions=server_instructions(environment, oauth=provider is not None),
        middleware=[log_mcp_message],
        **oauth,
    )
    if provider is not None:
        add_login_page(server, provider, environment, purpose="pull commission reports")
    log_in_again = "Reconnect the connector to sign in again." if provider else "Log in again to get a new token."
    add_report_tools(server, portal, environment, token_for, make_failure(environment, log_in_again))
    return server


def add_report_tools(
    server: MCPServer, portal: PortalClient, environment: str, token_for: TokenProvider,
    failure: Callable[[Exception], ToolError],
) -> None:
    """The five commission report tools."""

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_resellers(
        ctx: Context, search: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    ) -> ResellerChoices:
        """List the active resellers (id, name, clinic), optionally filtered by name or clinic.

        Use it to find the reseller_id for a report. If several match, let the user pick; never choose for them.
        """
        try:
            found = await portal.list_resellers(token_for(ctx), q=search or None)
            return ResellerChoices(environment=environment, resellers=found.items, total=found.total)
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_commission_report(
        reseller_id: Annotated[int, Field(strict=True, gt=0, description="From list_resellers.")],
        from_date: date,
        to_date: date,
        ctx: Context,
    ) -> CommissionReportResult:
        """Run the Reseller Commission Report for one reseller and date range. Reads only.

        Gives the row count, money totals when allowed, the promo discounts on the report's orders when the portal
        sends them, and a link to the Excel file with every line. The rows are not returned here. Dates are
        YYYY-MM-DD, at most 366 days apart.
        """
        if from_date > to_date:
            raise ToolError("from_date must not be after to_date.")
        try:
            report = await portal.commission_report(token_for(ctx), reseller_id, from_date, to_date)
            return CommissionReportResult(
                environment=environment,
                reseller=report.reseller,
                from_date=report.from_date,
                to_date=report.to_date,
                row_count=report.row_count,
                totals=report.totals,
                promo=report.promo,
                excel_url=portal.page_url(report.download_path),
            )
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_commission_rules(
        reseller_id: Annotated[int, Field(strict=True, gt=0, description="From list_resellers.")], ctx: Context
    ) -> SavedRulesResult:
        """Get the commission rules saved for a reseller. Reads only.

        Call this before calculate_commission. Show the user the rules (rates, products with their own rate, the
        always-excluded categories, version) and ask: apply as saved, change for this run only, or change and save.
        """
        try:
            rules = await portal.commission_rules(token_for(ctx), reseller_id)
            return SavedRulesResult(environment=environment, rules=rules)
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    async def propose_commission_rules(
        reseller_id: Annotated[int, Field(strict=True, gt=0, description="From list_resellers.")],
        expected_version: Annotated[
            int,
            Field(strict=True, ge=0, description="The version get_commission_rules showed the user. 0 if none was saved."),
        ],
        default_rate_pct: Annotated[
            float, Field(strict=True, ge=0, le=100, description="Percent paid on every commissionable product.")
        ],
        ctx: Context,
        product_rates: Annotated[list[ProductRate], Field(max_length=MAX_PRODUCT_RATES)] | None = None,
        note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] | None = None,
    ) -> RulesProposed:
        """Propose new commission rules for a reseller. This does NOT save them: an admin must approve on a portal page.

        Show the user the full rules, call this, then give them the approval link and say nothing is saved yet. If the
        saved rules changed in the meantime nothing is proposed and the current rules come back: show them and ask again.
        """
        try:
            proposal = await portal.propose_commission_rules(
                token_for(ctx),
                reseller_id,
                expected_version,
                _rate_text(default_rate_pct),
                [rate.model_dump() for rate in product_rates or []],
                note,
            )
            return RulesProposed(
                environment=environment,
                approve_url=portal.page_url(proposal.approve_url),
                expires_at=proposal.expires_at,
            )
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def calculate_commission(
        reseller_id: Annotated[int, Field(strict=True, gt=0, description="From list_resellers.")],
        from_date: date,
        to_date: date,
        ctx: Context,
        rules_version: Annotated[
            int,
            Field(strict=True, gt=0, description="The saved rules version the user approved (from get_commission_rules)."),
        ] | None = None,
        default_rate_pct: Annotated[
            float,
            Field(strict=True, ge=0, le=100, description="Percent for this run only. Ask the user; never guess."),
        ] | None = None,
        product_rates: Annotated[list[ProductRate], Field(max_length=MAX_PRODUCT_RATES)] | None = None,
        extra_excluded_categories: Annotated[
            list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]],
            Field(max_length=MAX_EXTRA_CATEGORIES),
        ] | None = None,
    ) -> CommissionResult:
        """Work out a reseller's commission on the Reseller Commission Report. Reads only.

        Commission is a percent of each line's Total $ Sold. Products in the always-excluded categories (set in the
        portal; get_commission_rules lists them) earn none. Give EITHER rules_version (the saved rules the user approved) OR default_rate_pct, with
        optional product_rates and extra_excluded_categories, for this run only. Never both. Promo codes are NOT
        taken off yet. Gives totals, which products got which rate or none, warnings, and an Excel link.
        """
        if from_date > to_date:
            raise ToolError("from_date must not be after to_date.")
        one_off = default_rate_pct is not None or product_rates or extra_excluded_categories
        if rules_version is not None and one_off:
            raise ToolError("Give rules_version (the saved rules) or the rates for this run only, not both.")
        if rules_version is None and default_rate_pct is None:
            raise ToolError(
                "Give rules_version (call get_commission_rules and ask the user to approve the saved rules) "
                "or default_rate_pct for this run only."
            )
        try:
            payout = await portal.commission_payout(
                token_for(ctx),
                reseller_id,
                from_date,
                to_date,
                rules_version=rules_version,
                default_rate_pct=None if default_rate_pct is None else _rate_text(default_rate_pct),
                product_rates=[rate.model_dump() for rate in product_rates or []],
                extra_excluded_categories=extra_excluded_categories or [],
            )
            return CommissionResult(
                environment=environment,
                reseller=payout.reseller,
                from_date=payout.from_date,
                to_date=payout.to_date,
                default_rate_pct=payout.rules.default_rate_pct,
                rules_source=payout.rules_source,
                excluded_categories=payout.rules.excluded_categories,
                summary=payout.summary,
                totals=payout.totals,
                by_category=payout.by_category,
                rate_groups=payout.rate_groups,
                overrides=payout.overrides,
                warnings=payout.warnings,
                excel_url=portal.page_url(payout.download_path),
            )
        except (PortalError, ValueError) as error:
            raise failure(error) from error


def main() -> None:
    settings = PortalSettings.from_env()
    start_logging()
    log = logging.getLogger(__name__)
    log.info("Portal environment: %s (%s)", settings.environment, urlsplit(settings.base_url).netloc)
    public_url = public_url_from_env()
    log.info("Sign-in: %s", f"OAuth at {public_url}" if public_url else "portal token in the request header")
    redirects = extra_redirects_from_env()
    if redirects:
        log.info("Extra sign-in return addresses allowed: %s", ", ".join(redirects))
    serve(
        create_server(PortalClient(settings), settings.environment, public_url=public_url, extra_redirects=redirects),
        public_url,
    )


if __name__ == "__main__":
    main()
