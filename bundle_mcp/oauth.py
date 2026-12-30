"""Let each person connect from Claude or ChatGPT with their own portal account (OAuth), served by this MCP server.
Below, "Claude" stands for whichever of the two apps is connecting; both follow the same steps.

How it works:
1. Claude registers itself (only Claude's or ChatGPT's own callback, or a program on the person's computer, is accepted).
2. Claude sends the person's browser to /authorize; we send it on to our own login page.
3. The person types their portal username and password there, never into the chat. We exchange them for a portal
   token with the portal's existing /mcp/auth/login and send the browser back to Claude with a one-time code.
4. Claude swaps the code for an access token. It is random and only points to the portal token, which stays here.
5. On every MCP request the tools look up the portal token for that access token and act as that person.

The portal cannot renew a token without the password, so there are no refresh tokens: when the portal token expires
(about 8 hours), Claude asks the person to sign in again. Everything lives in this process's memory, so run one
process and expect everyone to sign in again after a restart.
"""

import functools
import hashlib
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from bundle_app.sessions import RateLimiter
from portal.client import PortalAuthError, PortalClient, PortalError, PortalUnavailable

log = logging.getLogger(__name__)

# Claude's callback for connectors added on claude.ai (also used by Claude Desktop and mobile).
CLAUDE_REDIRECTS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")
# ChatGPT's callbacks for a custom MCP server (developer mode). It uses one address per connector,
# connector/oauth/<callback id>, because this server does not support RFC 9207 (the "iss" parameter); servers that do
# get the fixed address instead. Both are accepted. Only chatgpt.com itself matches: fullmatch rejects anything
# before or after the pattern, such as chatgpt.com.evil.example, a query string or a longer path.
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CHATGPT_CALLBACK = re.compile(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,128}")
LOGIN_PAGE_SECONDS = 600  # how long a login page stays usable
CODE_SECONDS = 300  # how long Claude has to swap the one-time code for an access token
LOGINS_PER_WINDOW = 20  # sign-in attempts per address, before they reach the portal (whose own lockout still applies)
LOGIN_WINDOW_SECONDS = 600
MAX_ENTRIES = 10_000  # per table; oldest are dropped first, so memory cannot grow without limit


class PortalCode(AuthorizationCode):
    portal_token: str
    portal_expires_at: float


class PortalAccessToken(AccessToken):
    portal_token: str  # never sent to Claude


@dataclass
class _PendingLogin:
    client_id: str
    client_name: str
    params: AuthorizationParams
    expires_at: float


def allowed_redirect(uri: str, extra: tuple[str, ...] = ()) -> bool:
    """Claude's or ChatGPT's own callback, a program on the person's own computer (Claude Code listens on localhost),
    or one of the exact addresses this deployment lists in MCP_EXTRA_REDIRECTS (a company's own Open WebUI)."""
    parts = urlsplit(uri)
    local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")
    chatgpt = uri == CHATGPT_REDIRECT or CHATGPT_CALLBACK.fullmatch(uri) is not None
    return uri in CLAUDE_REDIRECTS or uri in extra or chatgpt or local


class PortalOAuthProvider:
    def __init__(
        self, portal: PortalClient, public_url: str, clock: Callable[[], float] = time.time,
        extra_redirects: tuple[str, ...] = (),
    ) -> None:
        self._portal = portal
        self._public_url = public_url.rstrip("/")
        self._clock = clock
        self._extra_redirects = extra_redirects
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, _PendingLogin] = {}
        self._codes: dict[str, PortalCode] = {}
        self._tokens: dict[str, PortalAccessToken] = {}
        self.login_limiter = RateLimiter(LOGINS_PER_WINDOW, LOGIN_WINDOW_SECONDS, clock)

    # -- step 1: Claude registers itself

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Without this check anyone could register their own site and use our real login page to phish:
        # the person would sign in here and the code would go to that site.
        for uri in client_info.redirect_uris or []:
            if not allowed_redirect(str(uri), self._extra_redirects):
                log.warning("Refused a sign-in registration: redirect URI not allowed: %r", str(uri)[:300])
                raise RegistrationError("invalid_redirect_uri", f"Redirect URI not allowed: {uri}")
        self._clients[client_info.client_id] = client_info
        _trim(self._clients)

    # -- step 2: send the browser to our login page

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._sweep()
        request_id = secrets.token_urlsafe(32)
        self._pending[request_id] = _PendingLogin(
            client_id=client.client_id,
            client_name=client.client_name or "An application",
            params=params,
            expires_at=self._clock() + LOGIN_PAGE_SECONDS,
        )
        _trim(self._pending)
        return f"{self._public_url}/login?request={request_id}"

    def pending_login(self, request_id: str) -> tuple[str, str] | None:
        """Who is asking, and the origin the browser goes back to after signing in, for the login page.
        None when the link is unknown, expired or already used."""
        pending = self._pending.get(request_id)
        if pending is None or pending.expires_at < self._clock():
            return None
        target = urlsplit(str(pending.params.redirect_uri))
        return pending.client_name, f"{target.scheme}://{target.netloc}"

    # -- step 3: the person signs in; we ask the portal, then send the browser back to Claude with a code

    async def complete_login(self, request_id: str, username: str, password: str) -> str:
        """The URL to send the browser back to. Raises AuthorizeError for an expired link, PortalAuthError for a
        wrong username or password, PortalError when the portal cannot be reached."""
        pending = self._pending.get(request_id)
        if pending is None or pending.expires_at < self._clock():
            raise AuthorizeError("access_denied", "This sign-in link has expired. Start again from the app you were connecting.")
        login = await self._portal.login(username, password)
        if self._pending.pop(request_id, None) is None:  # one use only, even if two submits race
            raise AuthorizeError("access_denied", "This sign-in link has already been used. Start again from the app you were connecting.")
        now = self._clock()
        code = secrets.token_urlsafe(32)
        self._codes[code] = PortalCode(
            code=code,
            scopes=pending.params.scopes or [],
            expires_at=now + CODE_SECONDS,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=pending.params.resource,
            subject=str(login.user.get("id", "")) or None,
            portal_token=login.access_token,
            portal_expires_at=now + login.expires_in,
        )
        _trim(self._codes)
        return construct_redirect_uri(str(pending.params.redirect_uri), code=code, state=pending.params.state)

    # -- step 4: Claude swaps the code for an access token

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> PortalCode | None:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < self._clock():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: PortalCode) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "This code was already used.")
        token = secrets.token_urlsafe(32)
        expires_at = int(authorization_code.portal_expires_at)  # never outlives the portal token
        self._tokens[token] = PortalAccessToken(
            token=token,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            expires_at=expires_at,
            resource=authorization_code.resource,
            subject=authorization_code.subject,
            portal_token=authorization_code.portal_token,
        )
        _trim(self._tokens)
        return OAuthToken(access_token=token, token_type="Bearer", expires_in=max(0, expires_at - int(self._clock())))

    # -- step 5: every MCP request

    async def load_access_token(self, token: str) -> PortalAccessToken | None:
        found = self._tokens.get(token)
        if found is None or (found.expires_at is not None and found.expires_at < self._clock()):
            self._tokens.pop(token, None)
            return None
        return found

    def portal_token_for_request(self, _ctx: Any = None) -> str:
        """The signed-in person's portal token, for the MCP request being handled. Used as create_server's token_for."""
        access = get_access_token()
        found = self._tokens.get(access.token) if access else None
        if found is None or (found.expires_at is not None and found.expires_at < self._clock()):
            raise PortalAuthError("invalid_credentials", "Not signed in.")
        return found.portal_token

    # -- no refresh tokens: the portal token cannot be renewed without the password

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        return None

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        raise TokenError("invalid_grant", "Sign in again.")

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._tokens.pop(token.token, None)

    # -- housekeeping

    def _sweep(self) -> None:
        """Forget expired login links, codes and tokens."""
        now = self._clock()
        for table in (self._pending, self._codes):
            for key in [k for k, v in table.items() if v.expires_at < now]:
                del table[key]
        for key in [k for k, v in self._tokens.items() if v.expires_at is not None and v.expires_at < now]:
            del self._tokens[key]


def _trim(table: dict) -> None:
    while len(table) > MAX_ENTRIES:
        del table[next(iter(table))]


# -- the login page


EXPIRED = "This sign-in link has expired or was already used. Start again from the app you were connecting."

# Loaded once at startup. autoescape=True: every {{ value }} in a template is HTML-escaped, so text from outside
# (an error message, the name a client registered with) can never become HTML on the login page.
_HERE = Path(__file__).parent
_templates = Environment(loader=FileSystemLoader(_HERE / "templates"), autoescape=True)
_LOGIN_CSS = (_HERE / "static" / "login.css").read_text(encoding="utf-8")
_LOGIN_JS = (_HERE / "static" / "login.js").read_text(encoding="utf-8")
_LOGIN_LOGO = (_HERE / "static" / "icons" / "logo.png").read_bytes()


def _fingerprint(content: str | bytes) -> str:
    """A short hash of a file's contents. Cloudflare and browsers keep a copy of each file per URL, so putting this in
    the URL (?v=...) gives a changed file a new URL and they fetch it fresh after a deploy instead of serving the old one."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()[:12]


# The URLs the login page links to, worked out once at startup from the files this image contains.
ASSET_URLS = {
    "css": f"/login.css?v={_fingerprint(_LOGIN_CSS)}",
    "js": f"/login.js?v={_fingerprint(_LOGIN_JS)}",
    "logo": f"/login-logo.png?v={_fingerprint(_LOGIN_LOGO)}",
}


def security_headers(form_action: str) -> dict[str, str]:
    """Headers for every login page.

    Styles, scripts, and images must come from this server. Fonts and framing are blocked.
    The form posts here, and a successful sign-in redirects the browser back to the client (Claude or ChatGPT). Browsers apply
    form-action to that redirect too, so the client's origin must be listed or the browser blocks the return.
    """
    return {
        "Cache-Control": "no-store",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": f"default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; form-action {form_action}; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
    }


def _page(
    environment: str, request_id: str, pending: tuple[str, str] | None, message: str = "", status: int = 200,
    purpose: str = "create product bundles",
) -> HTMLResponse:
    """The login page. With `pending` (who is asking, and where the browser goes back to) it shows the form;
    without it, only the message. `purpose` completes the sentence "<app> wants to ... as you"."""
    asking, return_origin = pending if pending else (None, None)
    body = _templates.get_template("login.html").render(
        environment=environment, request_id=request_id, asking=asking, message=message, assets=ASSET_URLS,
        purpose=purpose,
    )
    form_action = f"'self' {return_origin}" if return_origin else "'self'"
    return HTMLResponse(body, status_code=status, headers=security_headers(form_action))


def add_login_assets(server: Any) -> None:
    """The files the sign-in pages link to (ASSET_URLS)."""

    @server.custom_route("/login.css", methods=["GET"])
    async def login_css(request: Request) -> Response:
        return Response(_LOGIN_CSS, media_type="text/css", headers={"Cache-Control": "public, max-age=3600"})

    @server.custom_route("/login.js", methods=["GET"])
    async def login_js(request: Request) -> Response:
        return Response(_LOGIN_JS, media_type="text/javascript", headers={"Cache-Control": "public, max-age=3600"})

    @server.custom_route("/login-logo.png", methods=["GET"])
    async def login_logo(request: Request) -> Response:
        return Response(_LOGIN_LOGO, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


def add_login_page(
    server: Any, provider: PortalOAuthProvider, environment: str, purpose: str = "create product bundles"
) -> None:
    add_login_assets(server)
    render = functools.partial(_page, purpose=purpose)

    @server.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            pending = provider.pending_login(request_id)
            if pending is None:
                return render(environment, "", None, EXPIRED, 400)
            return render(environment, request_id, pending)

        form = await request.form()
        request_id = str(form.get("request", ""))
        pending = provider.pending_login(request_id)
        if pending is None:
            return render(environment, "", None, EXPIRED, 400)
        address = request.client.host if request.client else "unknown"
        if not provider.login_limiter.allow(address):
            return render(environment, request_id, pending, "Too many sign-in attempts. Try again later.", 429)
        try:
            target = await provider.complete_login(request_id, str(form.get("username", "")), str(form.get("password", "")))
        except PortalAuthError:
            return render(environment, request_id, pending, "Wrong username or password.", 401)
        except AuthorizeError as error:
            return render(environment, "", None, error.error_description or EXPIRED, 400)
        except PortalUnavailable:
            return render(environment, request_id, pending, "The portal could not be reached. Try again.", 502)
        except PortalError as error:  # for example a locked account; the portal's message is meant for people
            return render(environment, request_id, pending, error.message, 400)
        return RedirectResponse(target, status_code=302)
