"""Expose product lookup and bundle drafts over MCP Streamable HTTP, backed by one portal environment."""

import logging
from collections.abc import Callable
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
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
from mcp_common import TokenProvider, bearer_token, log_mcp_message, make_failure, serve, start_logging

# The names the tests (and older code) use for the shared settings readers.
from mcp_common import extra_hosts as _extra_hosts  # noqa: F401
from mcp_common import extra_redirects_from_env as _extra_redirects
from mcp_common import public_url_from_env as _public_url
from portal.client import (
    BundleDetail,
    BundleListItem,
    PortalClient,
    PortalError,
    PortalSettings,
    ProductOptions,
)

MAX_PRODUCTS_PER_LOOKUP = 20
MAX_PRODUCTS_PER_PAGE = 50
MAX_BUNDLES_PER_PAGE = 50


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

    add_bundle_tools(server, portal, environment, token_for, make_failure(environment, log_in_again))
    return server


def add_bundle_tools(
    server: MCPServer, portal: PortalClient, environment: str, token_for: TokenProvider,
    failure: Callable[[Exception], ToolError], owner_for: Callable[[Context], str | None] = lambda _ctx: None,
) -> None:
    """The nine bundle tools. owner_for says whose drafts these are; without it a draft belongs to its token."""
    service = BundleService(portal, environment)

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
            return await service.create_draft(token_for(ctx), bundle, owner=owner_for(ctx))
        except (PortalError, ValueError) as error:
            raise failure(error) from error

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def get_bundle_draft(draft_id: UUID, ctx: Context) -> BundleDraft:
        """Retrieve one of your drafts: its current version, validation result and summary."""
        try:
            return await service.get_draft(token_for(ctx), draft_id, owner=owner_for(ctx))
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
            return await service.update_draft(token_for(ctx), draft_id, version, bundle, owner=owner_for(ctx))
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
            return await service.confirm(token_for(ctx), draft_id, version, owner=owner_for(ctx))
        except (PortalError, ValueError) as error:
            raise failure(error) from error


def main() -> None:
    settings = PortalSettings.from_env()
    start_logging()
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
    serve(server, public_url)


if __name__ == "__main__":
    main()
