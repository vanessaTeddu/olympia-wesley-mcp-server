"""Expose product lookup and bundle drafts over MCP Streamable HTTP."""

import json
import logging
import os
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from bundles.draft import BundleDraft, DraftItemRequest
from bundles.service import BundleService, ConfirmedBundle
from client.product_extraction import ProductRequest
from inventory.mock_lookup import LookupResult, lookup_products

traffic_log = logging.getLogger("bundle_mcp.traffic")
traffic_log.propagate = False


async def log_mcp_message(
    context: ServerRequestContext[Any, Any], call_next: CallNext
) -> HandlerResult:
    """Record each processed MCP message and its result or raised exception."""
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


server = MCPServer("Product Bundle Builder", middleware=[log_mcp_message])
# Drafts live in this process and are addressed by ID across stateless HTTP calls.
bundle_service = BundleService()


class ResolveProductsResult(BaseModel):
    results: list[LookupResult]


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def resolve_products(
    products: Annotated[list[ProductRequest], Field(min_length=1)],
) -> ResolveProductsResult:
    """Find matching products and check stock for each requested quantity."""
    return ResolveProductsResult(results=lookup_products(products))


@server.tool()
def create_bundle_draft(
    items: Annotated[list[DraftItemRequest], Field(min_length=1)],
) -> BundleDraft:
    """Build a draft for review from selected inventory IDs and quantities.

    Use IDs returned by resolve_products after the user settles any product
    choices and quantity changes. Present the returned draft for review.
    """
    try:
        return bundle_service.create_draft(items)
    except ValueError as error:
        raise ToolError(str(error)) from error


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_bundle_draft(draft_id: UUID) -> BundleDraft:
    """Retrieve a draft's current version and complete item list by ID."""
    try:
        return bundle_service.get_draft(draft_id)
    except ValueError as error:
        raise ToolError(str(error)) from error


@server.tool()
def update_bundle_draft(
    draft_id: UUID,
    version: Annotated[int, Field(strict=True, gt=0)],
    items: Annotated[list[DraftItemRequest], Field(min_length=1)],
) -> BundleDraft:
    """Replace all items in an unconfirmed draft using its current version.

    Include every item the user wants to keep. Present the returned items and
    new version for explicit approval before confirming. On a version
    mismatch, retrieve the latest draft and review it before editing again.
    """
    try:
        return bundle_service.update_draft(draft_id, version, items)
    except ValueError as error:
        raise ToolError(str(error)) from error


@server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True))
def confirm_bundle(
    draft_id: UUID,
    version: Annotated[int, Field(strict=True, gt=0)],
) -> ConfirmedBundle:
    """Confirm a demo bundle only after the user explicitly approves this draft version.

    Use the draft ID and version shown to the user. A repeat returns the same
    confirmation. This records confirmation in memory.
    """
    try:
        return bundle_service.confirm(draft_id, version)
    except ValueError as error:
        raise ToolError(str(error)) from error


def main() -> None:
    log_path = Path("logs/mcp-traffic.jsonl")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=2, encoding="utf-8")
    traffic_log.setLevel(logging.INFO)
    traffic_log.addHandler(handler)
    server.run(
        transport="streamable-http",
        host=os.environ.get("MCP_HOST", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", "8000")),
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        ),
    )


if __name__ == "__main__":
    main()
