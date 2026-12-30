"""The Olympia Portal server: the bundle and report tools behind one address.

People are signed in by IRIS (see iris.py) and each gets only the tools their IRIS tool groups open (see access.py).
One process serves one kind of app, chosen with MCP_AUTH:

- token (default): IRIS Chat, which sends each person's IRIS token. Private: only IRIS's docker network reaches it.
- oauth: Claude and ChatGPT, where people click Connect and sign in with IRIS (see connect.py). Public, so it does not
  accept Chat's tokens: one that leaked is of no use from the internet.

The separate bundle and reports servers, with the portal's own sign-in, are unchanged.

It offers tools only. The bundle server's prompts and resources are left out: every task works through the tools, and
each extra way in would need the same access rule.
"""

import logging
import threading
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from bundle_mcp.server import add_bundle_tools
from mcp_common import log_mcp_message, make_failure, public_url_from_env, serve, start_logging
from portal.client import PortalAuthError, PortalClient, PortalError, PortalSettings
from portal_mcp.access import TOOL_GROUPS, access_control, draft_owner, portal_token
from portal_mcp.connect import ConnectSettings, IrisConnectProvider, add_connect_pages, revoking
from portal_mcp.instructions import instructions_for
from portal_mcp.iris import SIGN_IN_AGAIN, IrisSettings, IrisUnavailable, IrisVerifier, PortalSessions, iris_http, send_tool_groups
from reports_mcp.server import add_report_tools


class _AroundSignIn:
    """What the SDK's sign-in check cannot do itself: answer 503 when IRIS cannot be asked who someone is, and tell the
    check that a request only ends a connection."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        ending = revoking.set(scope["type"] == "http" and scope["path"] == "/revoke")
        try:
            await self._app(scope, receive, send)
        except IrisUnavailable:  # raised before anything was sent
            answer = JSONResponse(
                {"error": "temporarily_unavailable", "error_description": "IRIS could not be reached. Try again in a minute."},
                status_code=503, headers={"Retry-After": "30"},
            )
            await answer(scope, receive, send)
        finally:
            revoking.reset(ending)


class PortalServer(MCPServer):
    def streamable_http_app(self, **options: Any) -> Starlette:
        app = super().streamable_http_app(**options)
        app.add_middleware(_AroundSignIn)  # outermost, so around the sign-in check
        return app


def create_server(
    portal: PortalClient, environment: str, iris: IrisSettings, http: httpx.AsyncClient | None = None,
    connect: ConnectSettings | None = None,
) -> MCPServer:
    """Build the server for one portal environment: for Claude and ChatGPT with `connect`, for IRIS Chat without it.
    Pass an httpx client with a mock transport in tests."""
    http = http or iris_http(iris)
    # Each kind of app has its own app in IRIS, and only tokens issued to that one are accepted.
    verifier = IrisVerifier(http, replace(iris, chat_client_id=connect.client_id) if connect else iris)
    again = "Reconnect this connector." if connect else SIGN_IN_AGAIN
    sessions = PortalSessions(http, iris, portal, sign_in_again=again)
    provider = IrisConnectProvider(http, connect, verifier) if connect else None
    server = PortalServer(
        f"Olympia Portal ({environment})",
        middleware=[
            log_mcp_message,  # outermost, so refused calls are recorded too
            access_control(sessions, lambda person: instructions_for(environment, person.scopes if person else ())),
        ],
        # A text must be set for the SDK to send one; access_control replaces it with the person's own.
        instructions=f"Tools for the {environment} portal.",
        **_auth(iris, verifier, provider),
    )
    if provider is not None:
        add_connect_pages(server, provider, environment)
    explain = make_failure(environment, f"Try once more. If it happens again: {again}")

    def failure(error: Exception) -> ToolError:
        person = get_access_token()
        if isinstance(error, PortalAuthError):
            sessions.forget(person.subject if person else None)
        if person and isinstance(error, PortalError) and error.code == "iris_session_ended":
            verifier.forget(person.token)
        if isinstance(error, PortalError) and error.code == "not_linked":
            return ToolError(
                f"This IRIS account is not linked to a {environment} portal account. Ask a portal administrator to link it."
            )
        return explain(error)

    add_bundle_tools(server, portal, environment, portal_token, failure, owner_for=draft_owner)
    add_report_tools(server, portal, environment, portal_token, failure)
    return server


def _auth(iris: IrisSettings, verifier: IrisVerifier, provider: IrisConnectProvider | None) -> dict[str, Any]:
    if provider is None:
        # No resource_server_url: people do not sign in through this server, so it has no sign-in details to publish.
        # IrisVerifier itself checks which app a token was issued to.
        return {"token_verifier": verifier, "auth": AuthSettings(issuer_url=f"{iris.base_url}/api/oidc", resource_server_url=None)}
    url = provider.settings.public_url
    return {
        "auth_server_provider": provider,
        "auth": AuthSettings(
            issuer_url=url,
            resource_server_url=f"{url}/mcp",
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=True,
        ),
    }


def main() -> None:
    settings = PortalSettings.from_env()
    iris = IrisSettings.from_env(settings.environment)
    public_url = public_url_from_env()
    connect = ConnectSettings.from_env(public_url) if public_url else None
    start_logging()
    log = logging.getLogger(__name__)
    log.info("Portal environment: %s (%s)", settings.environment, urlsplit(settings.base_url).netloc)
    log.info("Sign-in: IRIS at %s, as %s, for %s", iris.base_url, iris.client_id, iris.audience)
    if connect:
        log.info("Claude and ChatGPT: people connect at %s and sign in at %s, as %s", public_url, connect.iris_url, connect.client_id)
    # Beside the server, not before it: people can work while IRIS is still starting or has no such address yet.
    threading.Thread(target=send_tool_groups, args=(iris, TOOL_GROUPS), name="tool-groups", daemon=True).start()
    serve(create_server(PortalClient(settings), settings.environment, iris, connect=connect), public_url)


if __name__ == "__main__":
    main()
