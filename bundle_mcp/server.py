"""Expose product lookup and bundle drafts over MCP Streamable HTTP, backed by one portal environment."""

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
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
    PortalClient,
    PortalError,
    PortalSettings,
    ProductOptions,
)

traffic_log = logging.getLogger("bundle_mcp.traffic")
traffic_log.propagate = False

TokenProvider = Callable[[Context], str]
BEARER = re.compile(r"Bearer\s+(\S+)", re.IGNORECASE)
MAX_PRODUCTS_PER_LOOKUP = 20
MAX_PRODUCTS_PER_PAGE = 50
MAX_BUNDLES_PER_PAGE = 50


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


def create_server(
    portal: PortalClient, environment: str, token_for: TokenProvider = bearer_token, public_url: str | None = None
) -> MCPServer:
    """Build the server for one portal environment. Every tool acts as the person whose token the request carries.

    Without public_url, each request carries a portal token in `Authorization: Bearer <token>`. With public_url
    (the address people's browsers reach this server at), people sign in through Claude with OAuth instead,
    and the server keeps their portal token.
    """
    service = BundleService(portal, environment)
    oauth: dict[str, Any] = {}
    provider: PortalOAuthProvider | None = None
    if public_url is not None:
        public_url = public_url.rstrip("/")
        provider = PortalOAuthProvider(portal, public_url)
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
    server = create_server(PortalClient(settings), settings.environment, public_url=public_url)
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
