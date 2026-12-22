"""What the bundle server and the reports server share: the caller's token, the sign-in settings read from the
environment, the failure messages, the log file and how the server is started."""

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

from portal.client import PortalAuthError, PortalError

traffic_log = logging.getLogger("bundle_mcp.traffic")
traffic_log.propagate = False

TokenProvider = Callable[[Context], str]
BEARER = re.compile(r"Bearer\s+(\S+)", re.IGNORECASE)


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


def extra_hosts(public_url: str | None = None) -> tuple[list[str], list[str]]:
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


def public_url_from_env() -> str | None:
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


def extra_redirects_from_env() -> tuple[str, ...]:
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


def make_failure(environment: str, log_in_again: str) -> Callable[[Exception], ToolError]:
    """The function a server uses to turn a portal error into a message the model can read."""

    def failure(error: Exception) -> ToolError:
        if isinstance(error, PortalAuthError):
            return ToolError(f"Your {environment} portal session is missing, invalid or expired. {log_in_again}")
        if isinstance(error, PortalError) and error.code == "rules_changed":
            # The rules the user approved are out of date. The model must show them these before anything runs.
            return ToolError(f"{error} Nothing was done. The current saved rules are: {json.dumps(error.details)}")
        return ToolError(str(error))

    return failure


def start_logging() -> None:
    """Send the MCP traffic log to logs/mcp-traffic.jsonl and the normal log to the console."""
    log_path = Path("logs/mcp-traffic.jsonl")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=2, encoding="utf-8")
    traffic_log.setLevel(logging.INFO)
    traffic_log.addHandler(handler)
    logging.basicConfig(level=logging.INFO)


def serve(server: MCPServer, public_url: str | None) -> None:
    """Start the server over Streamable HTTP, accepting only the hosts and origins this deployment allows."""
    hosts, origins = extra_hosts(public_url)
    server.run(
        transport="streamable-http",
        host=os.environ.get("MCP_HOST", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", "8000")),
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *hosts],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*", *origins],
        ),
    )