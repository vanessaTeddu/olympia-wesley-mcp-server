"""Which tools each person gets, from the tool groups an IRIS administrator gave them.

One rule applies twice: tools a person may not use are left out of the list, and refused if called anyway. A tool that
is missing from TOOL_NEEDS is refused for everyone, so a new tool stays closed until someone decides who may use it.
This is IRIS's half of the decision; the portal still applies its own roles to the linked account.
"""

import logging
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS
from pydantic import BaseModel

from portal.client import PortalAuthError, PortalError
from portal_mcp.iris import PortalSessions

log = logging.getLogger(__name__)

BUNDLES = "bundles"
BUNDLES_CREATE = "bundles_create"
REPORTS = "reports"
COMMISSION = "commission"

# What IRIS offers on its Users screen, under "External MCP tools". This server sends the list when it starts, so a new
# group needs no change in IRIS. A grant without a limit covers new groups at once: give a sensitive tool its own check
# in the portal too. Keep an id once it is in use, because grants name it.
TOOL_GROUPS: list[dict[str, str]] = [
    {"id": BUNDLES, "label": "Look up bundles", "note": "Products and existing bundles"},
    {"id": BUNDLES_CREATE, "label": "Create bundles", "note": "Includes looking them up. Needs a portal administrator account"},
    {"id": REPORTS, "label": "Reseller reports", "note": "Sales reports by reseller"},
    {"id": COMMISSION, "label": "Commission", "note": "Calculate it and propose rules. Needs a portal administrator account"},
]

_LOOK_UP = frozenset({BUNDLES, BUNDLES_CREATE})
_CREATE = frozenset({BUNDLES_CREATE})

# Tool name -> the tool groups that open it. Holding any one of them is enough.
TOOL_NEEDS: dict[str, frozenset[str]] = {
    "get_bundle_options": _LOOK_UP,
    "resolve_products": _LOOK_UP,
    "list_products": _LOOK_UP,
    "list_bundles": _LOOK_UP,
    "get_bundle": _LOOK_UP,
    "create_bundle_draft": _CREATE,
    "get_bundle_draft": _CREATE,
    "update_bundle_draft": _CREATE,
    "confirm_bundle": _CREATE,
    "list_resellers": frozenset({REPORTS, COMMISSION}),  # the commission tools need a reseller id
    "get_commission_report": frozenset({REPORTS}),
    "get_commission_rules": frozenset({COMMISSION}),
    "propose_commission_rules": frozenset({COMMISSION}),
    "calculate_commission": frozenset({COMMISSION}),
}

# The portal token for the tool call being handled, or why there is none. Each request has its own.
_portal_session: ContextVar[str | PortalError | None] = ContextVar("portal_session", default=None)


def may_use(person: AccessToken | None, tool: Any) -> bool:
    needs = TOOL_NEEDS.get(tool) if isinstance(tool, str) else None
    return person is not None and needs is not None and not needs.isdisjoint(person.scopes)


def portal_token(_ctx: Any = None) -> str:
    """The caller's portal token. The tools' token_for."""
    session = _portal_session.get()
    if isinstance(session, PortalError):
        raise session
    if session is None:
        raise PortalAuthError("invalid_credentials", "Not signed in.")
    return session


def draft_owner(_ctx: Any = None) -> str:
    """Whose drafts these are. The portal token changes every few minutes, so the IRIS user id is used instead."""
    person = get_access_token()
    if person is None or not person.subject:
        raise PortalAuthError("invalid_credentials", "Not signed in.")
    return f"iris:{person.subject}"


def access_control(sessions: PortalSessions, instructions_for: Callable[[AccessToken | None], str | None]) -> Any:
    """The middleware that applies TOOL_NEEDS and gets the portal token before a tool runs."""

    async def middleware(context: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        person = get_access_token()
        if context.method == "tools/call":
            tool = (context.params or {}).get("name")
            if not may_use(person, tool):
                # The same answer as for a tool that does not exist.
                log.warning("Refused tool %.100r for IRIS user %s", tool, person.subject if person else None)
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {str(tool)[:100]}")
            assert person is not None
            log.info("IRIS user %s calls %s", person.subject, tool)
            try:
                _portal_session.set(await sessions.token_for(person))
            except PortalError as error:
                _portal_session.set(error)  # the tool raises it, so the person gets it as the tool's answer
        result = _as_dict(await call_next(context))
        if isinstance(result, dict):
            if context.method == "tools/list":
                result = {**result, "tools": [t for t in result.get("tools", []) if may_use(person, _name(t))]}
            if "instructions" in result:  # what the model is told on connecting, only for the tools this person has
                result = {key: value for key, value in result.items() if key != "instructions"}
                if text := instructions_for(person):
                    result["instructions"] = text
        return result

    return middleware


def _as_dict(result: HandlerResult) -> HandlerResult:
    return result.model_dump(mode="json", by_alias=True, exclude_none=True) if isinstance(result, BaseModel) else result


def _name(tool: Any) -> Any:
    return tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", None)
