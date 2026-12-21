"""Expose product lookup and bundle drafts over MCP Streamable HTTP, backed by one portal environment."""

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, StringConstraints

from bundle_mcp.instructions import server_instructions
from bundle_mcp.oauth import PortalOAuthProvider, add_login_page
from bundle_mcp.prompts import add_prompts
from bundle_mcp.resources import add_resources
from bundles.draft import BundleDraft, BundleSpec, ConfirmedBundle
from bundles.lookup import Candidate, LookupResult, lookup_products, to_candidate
from bundles.service import BundleService
from client.product_extraction import ProductRequest
from portal.client import (
    BundleDetail,
    BundleListItem,
    PortalAuthError,
    CategoryTotal,
    CommissionRules,
    PayoutSummary,
    PayoutTotals,
    PortalClient,
    PortalError,
    PortalSettings,
    ProductOptions,
    RateGroup,
    RateOverride,
    Reseller,
    ReportTotals,
    RulesSource,
    SavedRates,
)

traffic_log = logging.getLogger("bundle_mcp.traffic")
traffic_log.propagate = False

TokenProvider = Callable[[Context], str]
BEARER = re.compile(r"Bearer\s+(\S+)", re.IGNORECASE)
MAX_PRODUCTS_PER_LOOKUP = 20
MAX_PRODUCTS_PER_PAGE = 50
MAX_BUNDLES_PER_PAGE = 50
MAX_PRODUCT_RATES = 50
MAX_EXTRA_CATEGORIES = 20


async def log_mcp_message(
    context: ServerRequestContext[Any, Any], call_next: CallNext
) -> HandlerResult:
    """Record each processed MCP message and its result or raised exception. Request headers, and so the token, are not logged."""
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "method": context.method,
        "request_id": context.request_id,
        "params": context.params,
    }
    try:
        result = await call_next(context)
    except Exception as error:
        entry["error"] = {"type": type(error).__name__, "message": str(error)}
        raise
    else:
        entry["result"] = result.model_dump(mode="json", by_alias=True) if isinstance(result, BaseModel) else result
        return result
    finally:
        traffic_log.info("%s", json.dumps(entry, default=str))


def bearer_token(context: Context) -> str:
    """The caller's portal token from the `Authorization: Bearer <token>` request header."""
    for name, value in (context.headers or {}).items():
        if name.lower() == "authorization":
            match = BEARER.fullmatch(value.strip())
            if match:
                return match.group(1)
    raise PortalAuthError("invalid_credentials", "No portal token was sent. Send it as 'Authorization: Bearer <token>'.")


class BundleOptions(BaseModel):
    environment: str
    options: ProductOptions


class ResolveProductsResult(BaseModel):
    environment: str
    results: list[LookupResult]


class ProductList(BaseModel):
    environment: str
    products: list[Candidate]
    total: int = Field(description="How many active products match, across all pages.")
    offset: int
    next_offset: int | None = Field(description="Pass this as offset to get the next page. None on the last page.")


class BundleDetails(BaseModel):
    environment: str
    bundle: BundleDetail


class BundleList(BaseModel):
    environment: str
    bundles: list[BundleListItem] = Field(description="Newest first.")
    total: int = Field(description="How many bundles match, across all pages.")
    offset: int
    next_offset: int | None = Field(description="Pass this as offset to get the next page. None on the last page.")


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


class RulesSaved(BaseModel):
    environment: str
    rules: SavedRates = Field(description="The new saved version. Use its version for calculate_commission.")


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
    """Build the server for one portal environment. Every tool acts as the person whose token the request carries.

    Without public_url, each request carries a portal token in `Authorization: Bearer <token>`. With public_url
    (the address people's browsers reach this server at), people sign in through Claude with OAuth instead,
    and the server keeps their portal token. extra_redirects are further exact sign-in return addresses to accept
    besides Claude's, ChatGPT's and localhost.
    """
    service = BundleService(portal, environment)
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
        f"Product Bundle Builder ({environment})",
        instructions=server_instructions(environment, oauth=provider is not None),
        middleware=[log_mcp_message],
        **oauth,
    )
    if provider is not None:
        add_login_page(server, provider, environment)
    add_prompts(server, environment)
    add_resources(server, portal, environment, token_for)
    log_in_again = "Reconnect the connector to sign in again." if provider else "Log in again to get a new token."

    def failure(error: Exception) -> ToolError:
        if isinstance(error, PortalAuthError):
            return ToolError(f"Your {environment} portal session is missing, invalid or expired. {log_in_again}")
        if isinstance(error, PortalError) and error.code == "rules_changed":
            # The rules the user approved are out of date. The model must show them these before anything runs.
            return ToolError(f"{error} Nothing was done. The current saved rules are: {json.dumps(error.details)}")
        return ToolError(str(error))

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_bundle_options(ctx: Context) -> BundleOptions:
        """List the categories, locations, units and storage instructions (with ids) a bundle can use."""
        try:
            return BundleOptions(environment=environment, options=await portal.product_options(token_for(ctx)))
        except PortalError as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def resolve_products(
        products: Annotated[list[ProductRequest], Field(min_length=1, max_length=MAX_PRODUCTS_PER_LOOKUP)],
        ctx: Context,
    ) -> ResolveProductsResult:
        """Find catalog products by name or numeric id. Ask the user to settle AMBIGUOUS matches. Explain INACTIVE matches to the user and use RESOLVED products as components."""
        try:
            results = await lookup_products(portal, token_for(ctx), products)
        except PortalError as error:
            raise failure(error) from error
        return ResolveProductsResult(environment=environment, results=results)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_products(
        ctx: Context,
        query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None,
        category_id: Annotated[int, Field(strict=True, gt=0, description="An id from get_bundle_options.")] | None = None,
        location_id: Annotated[int, Field(strict=True, gt=0, description="An id from get_bundle_options.")] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=MAX_PRODUCTS_PER_PAGE)] = 25,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
    ) -> ProductList:
        """Browse the active catalog products that can be tried as bundle components, one page at a time.

        Use it when the user asks what products exist or wants to browse, optionally narrowed by part of a name
        or by category or location ids from get_bundle_options. To check specific names the user gave, use
        resolve_products instead. Being listed does not guarantee a product is allowed in a bundle: the portal
        decides that when the draft is validated. Say how many products match in total, and fetch the next page
        with next_offset only if the user wants more.
        """
        try:
            page = await portal.search_products(
                token_for(ctx), q=query, category_id=category_id, location_id=location_id, limit=limit, offset=offset
            )
        except PortalError as error:
            raise failure(error) from error
        end = page.offset + len(page.items)
        return ProductList(
            environment=environment,
            products=[to_candidate(product) for product in page.items],
            total=page.total,
            offset=page.offset,
            next_offset=end if page.items and end < page.total else None,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_bundles(
        ctx: Context,
        query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None,
        status: Literal["all", "active", "inactive"] = "all",
        limit: Annotated[int, Field(strict=True, ge=1, le=MAX_BUNDLES_PER_PAGE)] = 25,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
    ) -> BundleList:
        """List the bundles that already exist in the portal, newest first, one page at a time.

        Use it when the user asks which bundles exist. Narrow by part of a name or by status (bundles made
        here start inactive). Say how many bundles match in total. When the user asks for all bundles, keep
        calling with next_offset until it is None; otherwise fetch more only if the user wants more.
        """
        try:
            page = await portal.list_bundles(token_for(ctx), q=query, status=status, limit=limit, offset=offset)
        except PortalError as error:
            raise failure(error) from error
        end = page.offset + len(page.items)
        return BundleList(
            environment=environment,
            bundles=page.items,
            total=page.total,
            offset=page.offset,
            next_offset=end if page.items and end < page.total else None,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_bundle(
        product_id: Annotated[int, Field(strict=True, gt=0, description="The bundle's product id.")],
        ctx: Context,
    ) -> BundleDetails:
        """Show one existing bundle from the portal: its components with quantities, price, cost, category,
        location and whether it is active.

        Use the product_id from list_bundles (search by name there first) or from confirm_bundle. Drafts that
        were never confirmed are not in the portal; use get_bundle_draft for those.
        """
        try:
            raw = await portal.get_bundle(token_for(ctx), product_id)
        except PortalError as error:
            raise failure(error) from error
        try:
            return BundleDetails(environment=environment, bundle=BundleDetail.model_validate(raw))
        except ValueError as error:
            raise ToolError("The portal did not answer with a bundle.") from error

    @server.tool()
    async def create_bundle_draft(bundle: BundleSpec, ctx: Context) -> BundleDraft:
        """Validate a bundle with the portal and keep it as a draft for review. Nothing is saved in the portal yet.

        Use product ids from resolve_products and ids from get_bundle_options. Present the summary and warnings,
        or the errors, to the user.
        """
        try:
            return await service.create_draft(token_for(ctx), bundle)
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_bundle_draft(draft_id: UUID, ctx: Context) -> BundleDraft:
        """Retrieve one of your drafts: its current version, validation result and summary."""
        try:
            return await service.get_draft(token_for(ctx), draft_id)
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool()
    async def update_bundle_draft(
        draft_id: UUID,
        version: Annotated[int, Field(strict=True, gt=0)],
        bundle: BundleSpec,
        ctx: Context,
    ) -> BundleDraft:
        """Replace the whole bundle in an unconfirmed draft using its current version, and validate it again.

        Send every field the user wants to keep. Present the new summary or errors to the user. On a version
        mismatch, retrieve the latest draft and review it before editing again.
        """
        try:
            return await service.update_draft(token_for(ctx), draft_id, version, bundle)
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True))
    async def confirm_bundle(
        draft_id: UUID,
        version: Annotated[int, Field(strict=True, gt=0)],
        ctx: Context,
    ) -> ConfirmedBundle:
        """Create the bundle in the portal, only after the user explicitly approves this draft version.

        Use the draft ID and version shown to the user. The bundle is saved inactive. A repeat returns the same
        result. If the bundle changed since review, nothing is created and a new version is returned for review.
        """
        try:
            return await service.confirm(token_for(ctx), draft_id, version)
        except (PortalError, ValueError) as error:
            raise failure(error) from error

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

        Gives the row count, money totals when allowed, and a link to the Excel file with every line. The
        rows are not returned here. Dates are YYYY-MM-DD, at most 366 days apart.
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
    async def save_commission_rules(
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
    ) -> RulesSaved:
        """Save new commission rules for a reseller as the next version. Only after the user approved these exact rules.

        Show the user the full rules first and wait for a clear yes. If the saved rules changed in the meantime
        nothing is saved and the current rules come back: show them and ask again.
        """
        try:
            saved = await portal.save_commission_rules(
                token_for(ctx),
                reseller_id,
                expected_version,
                _rate_text(default_rate_pct),
                [rate.model_dump() for rate in product_rates or []],
                note,
            )
            return RulesSaved(environment=environment, rules=saved)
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

        Commission is a percent of each line's Total $ Sold. OTC, Supplies, DrugZone Supplies and Third Party IV Supplies products earn
        none, always. Give EITHER rules_version (the saved rules the user approved) OR default_rate_pct, with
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

    return server


def _extra_hosts(public_url: str | None = None) -> tuple[list[str], list[str]]:
    """Hostnames to accept besides loopback: MCP_ALLOWED_HOSTS (comma separated, without a scheme) and, in OAuth
    mode, the public URL's host. A host without a port is accepted as sent on the default port (no port in the Host
    header, as over HTTPS on 443) and on any port."""
    hosts = [host.strip() for host in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if host.strip()]
    if public_url:
        hosts.append(urlsplit(public_url).netloc)
    allowed_hosts: list[str] = []
    allowed_origins: list[str] = []
    for host in dict.fromkeys(hosts):  # without duplicates, in order
        if ":" in host:
            allowed_hosts.append(host)
            allowed_origins.append(f"https://{host}")
        else:
            allowed_hosts += [host, f"{host}:*"]
            allowed_origins += [f"https://{host}", f"https://{host}:*"]
    return allowed_hosts, allowed_origins


def _public_url() -> str | None:
    """With MCP_AUTH=oauth, the address people's browsers reach this server at (MCP_PUBLIC_URL). None with MCP_AUTH=token."""
    mode = os.environ.get("MCP_AUTH", "token").strip().lower()
    if mode == "token":
        return None
    if mode != "oauth":
        raise SystemExit("MCP_AUTH must be 'token' or 'oauth'.")
    url = os.environ.get("MCP_PUBLIC_URL", "").strip().rstrip("/")
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if not parts.hostname or parts.path or parts.query or (parts.scheme != "https" and not (local and parts.scheme == "http")):
        raise SystemExit("With MCP_AUTH=oauth, set MCP_PUBLIC_URL to the server's https:// address, without a path "
                         "(http:// only for localhost), for example https://bundles.example.com.")
    return url


def _extra_redirects() -> tuple[str, ...]:
    """MCP_EXTRA_REDIRECTS: exact https:// sign-in return addresses of apps this company runs, comma separated, for
    example Open WebUI's https://chat.example.com/oauth/clients/mcp:<Connection ID>/callback. No wildcards."""
    uris = [uri.strip() for uri in os.environ.get("MCP_EXTRA_REDIRECTS", "").split(",") if uri.strip()]
    for uri in uris:
        parts = urlsplit(uri)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query
                or parts.fragment or parts.path in ("", "/") or "*" in uri):
            raise SystemExit(f"MCP_EXTRA_REDIRECTS: '{uri}' must be a full https:// address with a path, exactly as "
                             "the app sends it, without wildcards, a query or a fragment.")
    return tuple(dict.fromkeys(uris))


def main() -> None:
    settings = PortalSettings.from_env()
    log_path = Path("logs/mcp-traffic.jsonl")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=2, encoding="utf-8")
    traffic_log.setLevel(logging.INFO)
    traffic_log.addHandler(handler)
    logging.basicConfig(level=logging.INFO)
    logging.getLogger(__name__).info(
        "Portal environment: %s (%s)", settings.environment, urlsplit(settings.base_url).netloc
    )

    public_url = _public_url()
    logging.getLogger(__name__).info("Sign-in: %s", f"OAuth at {public_url}" if public_url else "portal token in the request header")
    extra_redirects = _extra_redirects()
    if extra_redirects:
        logging.getLogger(__name__).info("Extra sign-in return addresses allowed: %s", ", ".join(extra_redirects))
    server = create_server(
        PortalClient(settings), settings.environment, public_url=public_url, extra_redirects=extra_redirects
    )
    extra_hosts, extra_origins = _extra_hosts(public_url)
    server.run(
        transport="streamable-http",
        host=os.environ.get("MCP_HOST", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", "8000")),
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *extra_hosts],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*", *extra_origins],
        ),
    )


if __name__ == "__main__":
    main()
