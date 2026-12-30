"""Who is calling, and their portal session: IRIS signs people in, so this server never sees a password.

IRIS Chat sends each person's IRIS access token with every request. Then:

1. IrisVerifier asks IRIS whose token it is and which tool groups they may use (GET /api/oidc/userinfo).
2. When a tool runs, PortalSessions swaps that token for a pass: a JWT IRIS signs for one portal, valid for about a
   minute (POST /api/oidc/token, RFC 8693 token exchange). This server proves itself with its own client secret.
3. The portal checks the pass, finds the account linked to that person and answers with a short portal token
   (POST /mcp/auth/exchange). Only that token is used on the portal's API: the IRIS token never goes there.

When the server starts, send_tool_groups tells IRIS which groups exist, so an administrator can give them to people.
"""

import asyncio
import hashlib
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.provider import AccessToken

from portal.client import PortalClient, PortalError, PortalUnavailable

log = logging.getLogger(__name__)

VERIFY_SECONDS = 60  # how long IRIS's answer is reused, so also how long a removed tool group can linger
RENEW_BEFORE_SECONDS = 60  # stop using a portal token this long before it ends
MAX_ENTRIES = 5_000  # per table; oldest are dropped first, so memory cannot grow without limit
TIMEOUT_SECONDS = 10.0
RETRY_SECONDS = (5, 15, 60, 300)  # between attempts to send the tool groups; the last one repeats
SIGN_IN_AGAIN = "Sign out of IRIS Chat and sign in again."
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
JWT_TYPE = "urn:ietf:params:oauth:token-type:jwt"


@dataclass(frozen=True)
class IrisSettings:
    base_url: str  # IRIS's API, for example http://iris-net-1:8000 on its docker network
    client_id: str  # this server's own app in IRIS
    client_secret: str = field(repr=False)
    audience: str = ""  # the portal the pass is for, for example portal-staging
    chat_client_id: str = "open-webui"  # only tokens IRIS issued to this app are accepted (connect.py sets its own app)

    @classmethod
    def from_env(cls, environment: str, env: Mapping[str, str] | None = None) -> "IrisSettings":
        env = os.environ if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise SystemExit(f"Set {name}. See 'Olympia Portal server' in README.md.")
            return value

        url = required("IRIS_INTERNAL_URL").rstrip("/")
        parts = urlsplit(url)
        # People's tokens cross this connection. A name without a dot only resolves on this machine or its docker network.
        internal = parts.scheme == "http" and ("." not in (parts.hostname or ".") or parts.hostname == "127.0.0.1")
        if not parts.hostname or parts.path or parts.query or not (parts.scheme == "https" or internal):
            raise SystemExit("IRIS_INTERNAL_URL must be https://, or http:// to a docker container name, without a path.")
        return cls(
            base_url=url,
            client_id=required("IRIS_CLIENT_ID"),
            client_secret=required("IRIS_CLIENT_SECRET"),
            audience=env.get("IRIS_AUDIENCE", "").strip() or f"portal-{environment}",
            chat_client_id=env.get("IRIS_CHAT_CLIENT_ID", "").strip() or "open-webui",
        )


def iris_http(settings: IrisSettings) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=settings.base_url, timeout=TIMEOUT_SECONDS, follow_redirects=False)


def send_tool_groups(
    settings: IrisSettings, groups: list[dict[str, str]], http: httpx.Client | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> None:
    """Tell IRIS which tool groups this server offers. Tries until IRIS takes them, so run it beside the server: IRIS keeps
    the last list, and people who already have a group are not held up."""
    waits = iter(RETRY_SECONDS)
    pause: float = 0
    with http or httpx.Client(base_url=settings.base_url, timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        while True:
            try:
                response = client.post("/api/oidc/tool-groups", json=groups, auth=(settings.client_id, settings.client_secret))
                if response.status_code == 200:
                    log.info("IRIS has the tool groups: %s", ", ".join(group["id"] for group in groups))
                    return
                body = json_object(response)
                problem = f"HTTP {response.status_code} {body.get('error', '')} {body.get('error_description', '')}".strip()
            except httpx.HTTPError as error:
                problem = type(error).__name__
            pause = next(waits, pause)
            log.warning("IRIS did not take the tool groups (%s). Trying again in %s seconds.", problem, pause)
            wait(pause)


class IrisUnavailable(Exception):
    """IRIS could not be asked, so nobody knows yet whether a token is good. The server answers 503, not 401: a 401
    would make the app drop a sign-in that still works."""


class IrisVerifier:
    """The SDK's TokenVerifier: the person behind a token, with their IRIS tool groups as scopes, or None (a 401).
    Raises IrisUnavailable when IRIS cannot be asked."""

    def __init__(self, http: httpx.AsyncClient, settings: IrisSettings, clock: Callable[[], float] = time.monotonic) -> None:
        self._http = http
        self._settings = settings
        self._clock = clock
        self._known: dict[str, tuple[float, AccessToken]] = {}  # by token hash

    async def verify_token(self, token: str) -> AccessToken | None:
        key = hashlib.sha256(token.encode()).hexdigest()
        hit = self._known.get(key)
        if hit is not None and self._clock() - hit[0] < VERIFY_SECONDS:
            return hit[1]
        self._known.pop(key, None)
        try:
            response = await self._http.get("/api/oidc/userinfo", headers={"Authorization": f"Bearer {token}"})
        except UnicodeEncodeError:  # not something IRIS ever issued
            return None
        except httpx.HTTPError as error:
            log.warning("Could not check a token with IRIS (%s).", type(error).__name__)
            raise IrisUnavailable from error
        if response.status_code >= 500:
            log.warning("IRIS answered HTTP %s to a token check.", response.status_code)
            raise IrisUnavailable
        if response.status_code != 200:
            if response.status_code != 401:
                log.warning("IRIS answered HTTP %s to a token check. Refused.", response.status_code)
            return None
        person = self._person(token, json_object(response))
        if person is not None:
            self._known[key] = (self._clock(), person)
            trim(self._known)
        return person

    def forget(self, token: str) -> None:
        """Ask IRIS again the next time this token is used."""
        self._known.pop(hashlib.sha256(token.encode()).hexdigest(), None)

    def _person(self, token: str, info: dict[str, Any]) -> AccessToken | None:
        subject, groups, client_id = info.get("sub"), info.get("external_mcp_tools"), info.get("client_id")
        if client_id != self._settings.chat_client_id:
            # Without this, a token IRIS issued to any other app would work here.
            log.warning("Refused a token IRIS issued to %r, not to %r.", client_id, self._settings.chat_client_id)
            return None
        if not isinstance(subject, str) or not subject or not isinstance(groups, list):
            log.warning("IRIS's userinfo answer has no usable sub or external_mcp_tools. Refused.")
            return None
        return AccessToken(
            token=token, client_id=client_id, subject=subject, scopes=[g for g in groups if isinstance(g, str)]
        )


@dataclass(frozen=True)
class _Session:
    token: str = field(repr=False)
    good_until: float = 0.0


class PortalSessions:
    """Each person's short portal token, fetched when a tool first needs it and reused until shortly before it ends."""

    def __init__(
        self, http: httpx.AsyncClient, settings: IrisSettings, portal: PortalClient,
        clock: Callable[[], float] = time.monotonic, sign_in_again: str = SIGN_IN_AGAIN,
    ) -> None:
        self._http = http
        self._settings = settings
        self._portal = portal
        self._sign_in_again = sign_in_again
        self._clock = clock
        self._sessions: dict[str, _Session] = {}  # by IRIS user id
        self._locks: dict[str, asyncio.Lock] = {}

    async def token_for(self, person: AccessToken) -> str:
        """The person's portal token. Raises PortalError when IRIS or the portal refuses or cannot be reached."""
        subject = person.subject or ""
        if not subject:
            raise PortalError("invalid_credentials", "IRIS did not say who is signed in.")
        # One exchange at a time per person, so several tool calls at once share it.
        async with self._locks.setdefault(subject, asyncio.Lock()):
            session = self._sessions.get(subject)
            if session is None or session.good_until <= self._clock():
                started = self._clock()
                login = await self._portal.exchange(await self._pass_for(person.token))
                session = _Session(login.access_token, started + login.expires_in - RENEW_BEFORE_SECONDS)
                self._sessions[subject] = session
                self._tidy()
            return session.token

    def forget(self, subject: str | None) -> None:
        """Drop a token the portal no longer accepts, so the next call fetches a new one."""
        self._sessions.pop(subject or "", None)

    async def _pass_for(self, iris_token: str) -> str:
        form = {
            "grant_type": TOKEN_EXCHANGE,
            "subject_token": iris_token,
            "subject_token_type": ACCESS_TOKEN_TYPE,
            "requested_token_type": JWT_TYPE,
            "audience": self._settings.audience,
        }
        try:
            response = await self._http.post(
                "/api/oidc/token", data=form, auth=(self._settings.client_id, self._settings.client_secret)
            )
        except httpx.HTTPError as error:
            raise PortalUnavailable("iris_unreachable", f"Could not reach IRIS ({type(error).__name__}).") from error
        body = json_object(response)
        if response.status_code == 200 and isinstance(body.get("access_token"), str) and body["access_token"]:
            return body["access_token"]
        # The reason goes to the log for whoever runs this server; the person gets a sentence they can act on.
        log.warning("IRIS refused a pass for %s: HTTP %s %s", self._settings.audience, response.status_code, body.get("error"))
        if response.status_code >= 500 or response.status_code == 200:
            raise PortalUnavailable("iris_unavailable", "IRIS could not start a portal session. Try again later.")
        if body.get("error") == "invalid_grant":  # the token ended, or the person lost access, since the last check
            raise PortalError(
                "iris_session_ended",
                f"IRIS did not accept this sign-in. {self._sign_in_again} If that does not help, ask an IRIS administrator.",
            )
        raise PortalError("iris_refused", "IRIS did not allow a portal session for this account. Ask an IRIS administrator.")

    def _tidy(self) -> None:
        now = self._clock()
        for subject in [s for s, session in self._sessions.items() if session.good_until <= now]:
            del self._sessions[subject]
        trim(self._sessions)
        for subject in [s for s, lock in self._locks.items() if s not in self._sessions and not lock.locked()]:
            del self._locks[subject]


def json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def trim(table: dict) -> None:
    while len(table) > MAX_ENTRIES:
        del table[next(iter(table))]
