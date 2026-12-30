"""Let people connect Claude or ChatGPT with their IRIS sign-in (OAuth). IRIS Chat does not use this: it sends IRIS
tokens itself (see iris.py). Below, "Claude" stands for whichever of the two apps is connecting.

1. Claude registers itself (only Claude's or ChatGPT's own callback, or a program on the person's computer).
2. Claude sends the browser to /authorize; we send it on to our own page, /connect, which names the app.
3. The person clicks "Continue with IRIS" and IRIS signs them in. No password is ever typed here.
4. IRIS sends the browser to /iris/callback with a one-time code. We swap it for the person's IRIS tokens, keep those
   here, and send the browser back to Claude with a one-time code of our own.
5. Claude swaps that code for our tokens. They are random and only point to the IRIS tokens.
6. On every request we find the person's IRIS token, renew it when needed, and ask IRIS who they are and what they may use.

Step 3's page is not decoration. IRIS asks nothing of someone already signed in, so without it anyone could send a
person a link that silently connects the person's account to an app they never chose. The cookie set there ties the
whole sign-in to one browser, so a link prepared in another browser stops at step 4.

Sign-ins live in this process's memory: run one process, and expect everyone to connect again after a restart.
"""

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from jinja2 import Environment, FileSystemLoader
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

from bundle_mcp.oauth import ASSET_URLS, CODE_SECONDS, EXPIRED, LOGIN_PAGE_SECONDS, add_login_assets, allowed_redirect, security_headers
from portal_mcp.access import TOOL_NEEDS, may_use
from portal_mcp.iris import MAX_ENTRIES, IrisUnavailable, IrisVerifier, json_object, trim

log = logging.getLogger(__name__)

CALLBACK_PATH = "/iris/callback"
SCOPE = "openid email profile"
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 14 * 24 * 3600  # as long as IRIS keeps an unused sign-in
RENEW_BEFORE_SECONDS = 60  # renew an IRIS token this long before it ends
RETRY_SECONDS = 60  # a used refresh token sent again this soon is taken for a repeated request, later for a stolen one
MAX_REQUEST_CHARS = 8_000  # what an app may make this server remember: anyone can register or start a sign-in

# Set while a request to /revoke is handled (server.py). Ending a connection must work without IRIS.
revoking: ContextVar[bool] = ContextVar("revoking", default=False)

_templates = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)


@dataclass(frozen=True)
class ConnectSettings:
    public_url: str  # this server's own address, as people's browsers reach it
    iris_url: str  # IRIS's address, as people's browsers reach it
    client_id: str  # the app in IRIS that people sign in to here; not the one that swaps tokens for passes
    client_secret: str = field(repr=False)

    @classmethod
    def from_env(cls, public_url: str, env: Mapping[str, str] | None = None) -> "ConnectSettings":
        env = os.environ if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise SystemExit(f"Set {name}. See 'Claude and ChatGPT' in README.md.")
            return value

        iris_url = required("IRIS_PUBLIC_URL").rstrip("/")
        parts = urlsplit(iris_url)
        local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")
        if not parts.hostname or parts.path or parts.query or not (parts.scheme == "https" or local):
            raise SystemExit("IRIS_PUBLIC_URL must be IRIS's https:// address without a path (http:// only for localhost).")
        return cls(public_url, iris_url, required("IRIS_CONNECT_CLIENT_ID"), required("IRIS_CONNECT_CLIENT_SECRET"))


class ConnectError(Exception):
    """The sign-in cannot continue. The text is meant for the person."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class _Refused(Exception):
    """IRIS said no: the code or token is used, ended or no longer allowed."""


class _Unavailable(Exception):
    """IRIS could not be asked."""


class ConnectCode(AuthorizationCode):
    grant_id: str


class ConnectRefreshToken(RefreshToken):
    grant_id: str


class ConnectedPerson(AccessToken):
    """Who a request is from. `token` is their IRIS token, which never leaves this server except to IRIS."""

    grant_id: str


@dataclass
class _Pending:
    client_id: str
    client_name: str
    params: AuthorizationParams
    expires_at: float
    browser: str = ""  # hash of the cookie of the browser that clicked Continue
    verifier: str = field(default="", repr=False)  # PKCE, between this server and IRIS


@dataclass
class _Grant:
    """One connected app of one person."""

    client_id: str
    resource: str | None
    access: str = field(repr=False)
    refresh: str = field(repr=False)
    good_until: float
    scopes: list[str] = field(default_factory=list)  # as the app asked for them; they decide nothing here
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class _Issued:
    grant_id: str
    expires_at: float


class IrisConnectProvider:
    """The SDK's OAuthAuthorizationServerProvider."""

    def __init__(
        self, http: httpx.AsyncClient, settings: ConnectSettings, verifier: IrisVerifier,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self.settings = settings
        self._verifier = verifier  # accepts only tokens IRIS issued to settings.client_id
        self._clock = clock
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, _Pending] = {}  # by request id
        self._states: dict[str, str] = {}  # the state sent to IRIS -> request id
        self._codes: dict[str, ConnectCode] = {}
        self._grants: dict[str, _Grant] = {}
        self._access: dict[str, _Issued] = {}
        self._refresh: dict[str, _Issued] = {}
        self._spent: dict[str, _Issued] = {}  # used refresh tokens; expires_at is when a repeat stops being innocent

    # -- step 1: Claude registers itself

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if len(client_info.model_dump_json()) > MAX_REQUEST_CHARS:
            raise RegistrationError("invalid_client_metadata", "The registration is too long.")
        for uri in client_info.redirect_uris or []:
            if not allowed_redirect(str(uri)):
                log.warning("Refused a sign-in registration: redirect URI not allowed: %r", str(uri)[:300])
                raise RegistrationError("invalid_redirect_uri", f"Redirect URI not allowed: {uri}")
        self._clients[client_info.client_id] = client_info
        if len(self._clients) > MAX_ENTRIES:
            # Anyone can register, so a flood must only push out registrations nobody is connected with.
            connected = {grant.client_id for grant in self._grants.values()}
            idle = [client_id for client_id in self._clients if client_id not in connected]
            for client_id in idle[: len(self._clients) - MAX_ENTRIES]:
                del self._clients[client_id]

    # -- step 2: send the browser to our page

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if len(params.model_dump_json()) > MAX_REQUEST_CHARS:
            raise AuthorizeError("invalid_request", "The sign-in request is too long.")
        self._sweep()
        request_id = secrets.token_urlsafe(32)
        self._pending[request_id] = _Pending(
            client.client_id, client.client_name or "An application", params, self._clock() + LOGIN_PAGE_SECONDS
        )
        trim(self._pending)
        return f"{self.settings.public_url}/connect?request={request_id}"

    def pending(self, request_id: str) -> tuple[str, str] | None:
        """Who is asking, and where the browser goes back to. None when the link is unknown, expired or used."""
        pending = self._live(request_id)
        if pending is None:
            return None
        return pending.client_name, urlsplit(str(pending.params.redirect_uri)).netloc

    # -- step 3: the person agreed; send the browser to IRIS

    def continue_to_iris(self, request_id: str, browser: str) -> str:
        pending = self._live(request_id)
        if pending is None:
            raise ConnectError(EXPIRED)
        state = secrets.token_urlsafe(32)
        pending.browser = _sha256(browser)
        pending.verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(pending.verifier.encode()).digest()).rstrip(b"=").decode()
        # Clicking Continue twice leaves only the last attempt usable.
        self._states = {s: r for s, r in self._states.items() if r != request_id}
        self._states[state] = request_id
        return f"{self.settings.iris_url}/api/oidc/authorize?" + urlencode({
            "client_id": self.settings.client_id, "redirect_uri": self._callback, "response_type": "code",
            "scope": SCOPE, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })

    # -- step 4: IRIS sent the browser back

    async def finish(self, state: str, code: str, browser: str) -> str:
        """The URL to send the browser back to Claude."""
        request_id = self._states.get(state, "")
        pending = self._live(request_id)
        if pending is None:
            raise ConnectError(EXPIRED)
        if not browser or not secrets.compare_digest(_sha256(browser), pending.browser):
            log.warning("Refused a sign-in finished in a different browser than it was started in.")
            raise ConnectError("This sign-in was started in another browser. Start again from the app you were connecting.")
        del self._states[state], self._pending[request_id]  # one use only
        if not code:
            raise ConnectError("IRIS did not sign you in. Start again from the app you were connecting.")
        try:
            grant = await self._ask_iris({
                "grant_type": "authorization_code", "code": code, "redirect_uri": self._callback,
                "code_verifier": pending.verifier,
            }, pending.client_id, pending.params.resource)
        except _Refused:
            raise ConnectError("IRIS did not accept this sign-in. Start again from the app you were connecting.") from None
        except _Unavailable:
            raise ConnectError("IRIS could not be reached. Try again in a few minutes.", 502) from None
        try:
            person = await self._verifier.verify_token(grant.access)
        except IrisUnavailable:
            raise ConnectError("IRIS could not be reached. Try again in a few minutes.", 502) from None
        if person is None or not any(may_use(person, tool) for tool in TOOL_NEEDS):
            await self._tell_iris_to_forget(grant)
            if person is None:
                raise ConnectError("IRIS did not confirm who you are. Start again from the app you were connecting.")
            raise ConnectError("Your IRIS account has no Olympia Portal add-on. Ask an IRIS administrator to grant one.", 403)

        grant.scopes = pending.params.scopes or []
        grant_id = secrets.token_urlsafe(16)
        self._grants[grant_id] = grant
        trim(self._grants)
        ours = secrets.token_urlsafe(32)
        self._codes[ours] = ConnectCode(
            code=ours,
            scopes=pending.params.scopes or [],
            expires_at=self._clock() + CODE_SECONDS,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=pending.params.resource,
            subject=person.subject,
            grant_id=grant_id,
        )
        trim(self._codes)
        log.info("IRIS user %s connected %.100r", person.subject, pending.client_name)
        return construct_redirect_uri(str(pending.params.redirect_uri), code=ours, state=pending.params.state)

    # -- step 5: Claude swaps the code, and later its refresh token, for tokens

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> ConnectCode | None:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < self._clock():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: ConnectCode) -> OAuthToken:
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "This code was already used.")
        return self._issue(authorization_code.grant_id)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> ConnectRefreshToken | None:
        now = self._clock()
        spent = self._spent.get(refresh_token)
        if spent is not None and spent.expires_at < now:
            # Someone kept a copy. Whoever holds the newer token may be the thief, so the connection ends for both.
            log.warning("A used refresh token was sent again: ended that connection.")
            await self._end(spent.grant_id)
            return None
        issued = self._refresh.get(refresh_token)
        grant = self._grants.get(issued.grant_id) if issued else None
        if issued is None or grant is None or grant.client_id != client.client_id or issued.expires_at < now:
            return None
        return ConnectRefreshToken(
            token=refresh_token, client_id=grant.client_id, scopes=grant.scopes, expires_at=int(issued.expires_at),
            grant_id=issued.grant_id,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: ConnectRefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if self._refresh.pop(refresh_token.token, None) is None:
            raise TokenError("invalid_grant", "This refresh token was already used.")
        self._spent[refresh_token.token] = _Issued(refresh_token.grant_id, self._clock() + RETRY_SECONDS)
        trim(self._spent)
        return self._issue(refresh_token.grant_id)

    def _issue(self, grant_id: str) -> OAuthToken:
        if grant_id not in self._grants:
            raise TokenError("invalid_grant", "This connection has ended. Connect again.")
        now = self._clock()
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self._access[access] = _Issued(grant_id, now + ACCESS_SECONDS)
        self._refresh[refresh] = _Issued(grant_id, now + REFRESH_SECONDS)
        trim(self._access)
        trim(self._refresh)
        self._sweep()  # after the new tokens are stored: a connection without any is dropped
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_SECONDS, refresh_token=refresh)

    # -- step 6: every request

    async def load_access_token(self, token: str) -> ConnectedPerson | None:
        """The person behind one of our access tokens. Raises IrisUnavailable when IRIS cannot be asked about them."""
        issued = self._access.get(token)
        grant = self._grants.get(issued.grant_id) if issued else None
        if issued is None or grant is None:
            return None
        if revoking.get():  # only to find the connection to end; it opens nothing
            return ConnectedPerson(token=token, client_id=grant.client_id, scopes=[], grant_id=issued.grant_id)
        if issued.expires_at < self._clock():
            return None
        iris_token = await self._iris_token(issued.grant_id, grant)
        person = await self._verifier.verify_token(iris_token) if iris_token else None
        if person is None:
            return None
        return ConnectedPerson(
            token=iris_token, client_id=grant.client_id, subject=person.subject, scopes=person.scopes,
            expires_at=int(issued.expires_at), resource=grant.resource, grant_id=issued.grant_id,
        )

    async def _iris_token(self, grant_id: str, grant: _Grant) -> str | None:
        async with grant.lock:  # IRIS's refresh tokens work once, so requests at the same time share one renewal
            if grant.good_until > self._clock():
                return grant.access
            try:
                fresh = await self._ask_iris(
                    {"grant_type": "refresh_token", "refresh_token": grant.refresh}, grant.client_id, grant.resource
                )
            except _Refused:
                self._grants.pop(grant_id, None)
                return None
            except _Unavailable:
                raise IrisUnavailable from None  # the connection stays, so it works again once IRIS does
            grant.access, grant.refresh, grant.good_until = fresh.access, fresh.refresh, fresh.good_until
            return grant.access

    async def revoke_token(self, token: ConnectedPerson | ConnectRefreshToken) -> None:
        await self._end(token.grant_id)

    # -- IRIS

    @property
    def _callback(self) -> str:
        return self.settings.public_url + CALLBACK_PATH

    async def _ask_iris(self, form: dict[str, str], client_id: str, resource: str | None) -> _Grant:
        started = self._clock()
        try:
            response = await self._http.post("/api/oidc/token", data=form, auth=(self.settings.client_id, self.settings.client_secret))
        except httpx.HTTPError as error:
            log.warning("Could not reach IRIS to sign someone in (%s).", type(error).__name__)
            raise _Unavailable from error
        body = json_object(response)
        access, refresh, seconds = body.get("access_token"), body.get("refresh_token"), body.get("expires_in")
        if (response.status_code == 200 and isinstance(access, str) and access and isinstance(refresh, str) and refresh
                and isinstance(seconds, int)):
            return _Grant(client_id, resource, access, refresh, started + seconds - RENEW_BEFORE_SECONDS)
        # The error's name only: a body that is not as expected may hold a token.
        log.warning("IRIS refused a sign-in: HTTP %s %.40r", response.status_code, body.get("error"))
        if body.get("error") == "invalid_grant":
            raise _Refused
        raise _Unavailable  # for example a wrong client secret, which must not end everyone's connection

    async def _tell_iris_to_forget(self, grant: _Grant) -> None:
        for token in (grant.refresh, grant.access):
            try:
                await self._http.post("/api/oidc/revoke", data={"token": token}, auth=(self.settings.client_id, self.settings.client_secret))
            except httpx.HTTPError as error:
                log.warning("Could not reach IRIS to end a sign-in (%s). It ends by itself.", type(error).__name__)
                return

    async def _end(self, grant_id: str) -> None:
        grant = self._grants.pop(grant_id, None)
        if grant is not None:
            await self._tell_iris_to_forget(grant)

    # -- housekeeping

    def _live(self, request_id: str) -> _Pending | None:
        pending = self._pending.get(request_id)
        return pending if pending is not None and pending.expires_at >= self._clock() else None

    def _sweep(self) -> None:
        """Forget what has expired, and tokens whose connection has ended."""
        now = self._clock()
        self._pending = {k: v for k, v in self._pending.items() if v.expires_at >= now}
        self._states = {k: v for k, v in self._states.items() if v in self._pending}
        self._codes = {k: v for k, v in self._codes.items() if v.expires_at >= now}
        self._access = {k: v for k, v in self._access.items() if v.expires_at >= now and v.grant_id in self._grants}
        self._refresh = {k: v for k, v in self._refresh.items() if v.expires_at >= now and v.grant_id in self._grants}
        self._spent = {k: v for k, v in self._spent.items() if v.grant_id in self._grants}
        in_use = {v.grant_id for table in (self._codes, self._refresh, self._access) for v in table.values()}
        self._grants = {k: v for k, v in self._grants.items() if k in in_use}


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# -- the pages


def add_connect_pages(server: Any, provider: IrisConnectProvider, environment: str) -> None:
    add_login_assets(server)
    secure = provider.settings.public_url.startswith("https://")
    cookie = "__Host-iris-connect" if secure else "iris-connect"

    def page(request_id: str = "", browser: str = "", message: str = "", status: int = 200) -> HTMLResponse:
        asking, returns_to = provider.pending(request_id) or (None, None)
        body = _templates.get_template("connect.html").render(
            environment=environment, assets=ASSET_URLS, message=message, asking=asking, returns_to=returns_to,
            request_id=request_id, proof=_sha256(f"{browser}|{request_id}"),
        )
        # The form posts here and the answer sends the browser to IRIS; browsers apply form-action to both.
        return HTMLResponse(body, status_code=status, headers=security_headers(f"'self' {provider.settings.iris_url}"))

    @server.custom_route("/connect", methods=["GET", "POST"])
    async def connect(request: Request) -> Response:
        browser = request.cookies.get(cookie, "")
        if request.method == "GET":
            request_id = request.query_params.get("request", "")
            if provider.pending(request_id) is None:
                return page(message=EXPIRED, status=400)
            browser = browser or secrets.token_urlsafe(32)
            response = page(request_id, browser)
            response.set_cookie(cookie, browser, max_age=LOGIN_PAGE_SECONDS, path="/", secure=secure, httponly=True, samesite="lax")
            return response

        form = await request.form()
        request_id = str(form.get("request", ""))
        # Only our own page, shown in this browser, can hold this proof: another site cannot click Continue for someone.
        if not browser or not secrets.compare_digest(str(form.get("proof", "")).encode(), _sha256(f"{browser}|{request_id}").encode()):
            return page(message="Your browser did not send its cookie. Allow cookies for this site, then start again from the app you were connecting.", status=400)
        try:
            target = provider.continue_to_iris(request_id, browser)
        except ConnectError as error:
            return page(message=str(error), status=error.status)
        return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})

    @server.custom_route(CALLBACK_PATH, methods=["GET"])
    async def callback(request: Request) -> Response:
        query = request.query_params
        try:
            target = await provider.finish(query.get("state", ""), query.get("code", ""), request.cookies.get(cookie, ""))
        except ConnectError as error:
            return page(message=str(error), status=error.status)
        return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
