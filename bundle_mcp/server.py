"""Expose product lookup and bundle drafts over MCP Streamable HTTP, backed by one portal environment."""

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, StringConstraints

from bundles.draft import BundleDraft, BundleSpec, ConfirmedBundle
from bundles.lookup import Candidate, LookupResult, lookup_products, to_candidate
from bundles.service import BundleService
from client.product_extraction import ProductRequest
from portal.client import PortalAuthError, PortalClient, PortalError, PortalSettings, ProductOptions

traffic_log = logging.getLogger("bundle_mcp.traffic")
traffic_log.propagate = False

TokenProvider = Callable[[Context], str]
BEARER = re.compile(r"Bearer\s+(\S+)", re.IGNORECASE)
MAX_PRODUCTS_PER_LOOKUP = 20
MAX_PRODUCTS_PER_PAGE = 50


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


def create_server(portal: PortalClient, environment: str, token_for: TokenProvider = bearer_token) -> MCPServer:
    """Build the server for one portal environment. Every tool acts as the person whose token the request carries."""
    service = BundleService(portal, environment)
    server = MCPServer(
        f"Product Bundle Builder ({environment})",
        instructions=(
            f"This server works on the {environment.upper()} portal. Bundles are saved there as inactive products. "
            "Look up components with resolve_products, browse the catalog with list_products, and get the category "
            "and storage ids with get_bundle_options. "
            "Create a draft, show the user its summary and warnings, and call confirm_bundle only after the user "
            "explicitly approves that draft version."
        ),
        middleware=[log_mcp_message],
    )

    def failure(error: Exception) -> ToolError:
        if isinstance(error, PortalAuthError):
            return ToolError(f"Your {environment} portal session is missing, invalid or expired. Log in again to get a new token.")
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
        """Find active catalog products by name, or by id when the name is just a number. Returns candidates with ids; the user settles any AMBIGUOUS match."""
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


def _extra_hosts() -> tuple[list[str], list[str]]:
    """Gateway hostnames to accept besides loopback, from MCP_ALLOWED_HOSTS (comma separated, without a scheme)."""
    hosts = [host.strip() for host in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if host.strip()]
    return [f"{host}:*" if ":" not in host else host for host in hosts], [f"https://{host}" for host in hosts]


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

    server = create_server(PortalClient(settings), settings.environment)
    extra_hosts, extra_origins = _extra_hosts()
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
