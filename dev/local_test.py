"""Try the Olympia Portal server on your own machine, without IRIS.

    .venv/bin/python dev/local_test.py --check                                    run the checks and stop
    .venv/bin/python dev/local_test.py                                            keep running, to connect a client
    .venv/bin/python dev/local_test.py --portal https://vt.olympia-development.com   real development data
    .venv/bin/python dev/local_test.py --portal https://... --real-exchange       ...and the portal's real sign-in
    .venv/bin/python dev/local_test.py --portal-settings                          what that portal needs for it

The MCP server is the real one, started exactly as in a deployment. This script stands in for IRIS's token check and
exchange, and for the portal's /mcp/auth/exchange. Without --portal the portal is the tests' in-memory one. With
--portal you sign in to that portal here, in the terminal, and every test person acts as YOU there: a bundle confirmed
that way is really created (inactive). Everything listens on this machine only.

With --real-exchange nobody signs in here. The script signs passes with its own key, as IRIS does, and the portal's own
code checks them, finds the linked account and starts the session. That portal must trust this key (--portal-settings),
so whoever holds the key file can act there as any account linked to a test person: use it on a development portal only,
and replace both settings with IRIS's when done.
"""

import argparse
import getpass
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent.parent
MCP_PORT, STAND_IN_PORT = 8790, 8791
MCP_URL = f"http://127.0.0.1:{MCP_PORT}/mcp"
CLIENT_ID = "portal-mcp-development"
TEST_PORTALS = ".olympia-development.com"  # never production

# The IRIS token to send -> (IRIS user id, tool groups). These only work on this machine.
PEOPLE = {
    "dev-lookup": ("101", ["bundles"]),
    "dev-bundles": ("102", ["bundles", "bundles_create"]),
    "dev-reports": ("103", ["reports"]),
    "dev-commission": ("104", ["reports", "commission"]),
    "dev-sales": ("105", []),
    "dev-unlinked": ("106", ["reports"]),  # no portal account linked
}
UNLINKED = {"106"}
NAMES = {subject: name for name, (subject, _) in PEOPLE.items()}


class PassSigner:
    """Signs passes the way IRIS does. The key stays in logs/, which is never committed."""

    ISSUER = "https://iris-local-test.invalid"  # not a real IRIS, so its test people never mix with real ones
    KEY_FILE = ROOT / "logs" / "local-test-signing-key.pem"

    def __init__(self) -> None:
        if not self.KEY_FILE.exists():
            self.KEY_FILE.parent.mkdir(exist_ok=True)
            with os.fdopen(os.open(self.KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(self._pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)))
        self.key = serialization.load_pem_private_key(self.KEY_FILE.read_bytes(), password=None)
        self.public = self.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()
        self.kid = "local-" + hashlib.sha256(self.public.encode()).hexdigest()[:16]

    @staticmethod
    def _pem(key: rsa.RSAPrivateKey) -> bytes:
        return key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )

    def sign(self, subject: str, *, forged: bool = False, **changes) -> str:
        now = int(time.time())
        claims = {
            "iss": self.ISSUER, "aud": "portal-development", "sub": subject, "jti": secrets.token_urlsafe(24),
            "iat": now, "exp": now + 60, "name": f"Local test: {NAMES[subject]}", "email": f"{NAMES[subject]}@local-test.invalid",
        }
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if forged else self.key
        return jwt.encode({**claims, **changes}, key, algorithm="RS256", headers={"kid": self.kid})

    def settings(self) -> dict[str, str]:
        return {"IRIS_ISSUER": self.ISSUER, "IRIS_PASS_PUBLIC_KEYS": json.dumps({self.kid: self.public})}


class StandIn:
    """IRIS's half and the portal's exchange. All other /mcp calls go to the real or in-memory portal."""

    def __init__(
        self, client_secret: str, portal_url: str | None, portal_token: str, fake=None, signer: PassSigner | None = None
    ) -> None:
        self.signer = signer
        self.client_secret, self.portal_url, self.portal_token, self.fake = client_secret, portal_url, portal_token, fake
        self.passes: dict[str, tuple[str, float]] = {}
        self.offered: set[str] = set()  # the tool groups the server said it has
        self.http = httpx.AsyncClient(base_url=portal_url or "http://unused", timeout=130)

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/api/oidc/userinfo", self.userinfo),
            Route("/api/oidc/token", self.token, methods=["POST"]),
            Route("/api/oidc/tool-groups", self.tool_groups, methods=["POST"]),
            Route("/mcp/auth/exchange", self.exchange, methods=["POST"]),
            Route("/mcp/{path:path}", self.portal, methods=["GET", "POST"]),
            Route("/{path:path}", self.page),
        ])

    async def userinfo(self, request: Request) -> Response:
        person = PEOPLE.get(request.headers.get("authorization", "").removeprefix("Bearer "))
        if person is None:
            return JSONResponse({"error": "invalid_token"}, 401)
        return JSONResponse({"sub": person[0], "external_mcp_tools": person[1], "client_id": "open-webui"})

    async def token(self, request: Request) -> Response:
        form = await request.form()
        expected = httpx.BasicAuth(CLIENT_ID, self.client_secret)._auth_header
        person = PEOPLE.get(str(form.get("subject_token")))
        if not secrets.compare_digest(request.headers.get("authorization", ""), expected):
            return JSONResponse({"error": "invalid_client"}, 401)
        if person is None or form.get("audience") != "portal-development":
            return JSONResponse({"error": "invalid_grant"}, 400)
        if self.signer is not None:
            return JSONResponse({"access_token": self.signer.sign(person[0]), "expires_in": 60})
        value = secrets.token_urlsafe(24)
        self.passes[value] = (person[0], time.monotonic() + 60)
        return JSONResponse({"access_token": value, "expires_in": 60})

    async def tool_groups(self, request: Request) -> Response:
        expected = httpx.BasicAuth(CLIENT_ID, self.client_secret)._auth_header
        if not secrets.compare_digest(request.headers.get("authorization", ""), expected):
            return JSONResponse({"error": "invalid_client"}, 401)
        self.offered = {group["id"] for group in await request.json()}
        return JSONResponse({"tool_groups": []})

    async def exchange(self, request: Request) -> Response:
        if self.signer is not None:
            return await self.portal(request)
        subject, good_until = self.passes.pop(str((await request.json()).get("pass")), ("", 0.0))  # works once
        if good_until < time.monotonic():
            return JSONResponse({"error": {"code": "invalid_credentials", "message": "The pass is not valid"}}, 401)
        if subject in UNLINKED:
            return JSONResponse({"error": {"code": "not_linked", "message": "No linked portal account"}}, 403)
        return JSONResponse({"access_token": self.portal_token, "expires_in": 900, "user": {}})

    async def portal(self, request: Request) -> Response:
        keep = {k: v for k, v in request.headers.items() if k in ("authorization", "accept", "content-type", "idempotency-key")}
        url = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
        body = await request.body()
        if self.fake is not None:
            answer = self.fake.handle(httpx.Request(request.method, f"https://portal.test{url}", headers=keep, content=body))
        else:
            try:
                answer = await self.http.request(request.method, url, headers=keep, content=body)
            except httpx.HTTPError as error:
                return JSONResponse({"error": {"code": "unreachable", "message": type(error).__name__}}, 502)
        return Response(answer.content, answer.status_code, media_type=answer.headers.get("content-type"))

    async def page(self, request: Request) -> Response:
        """Excel and approval links: send the browser to the real portal page."""
        if self.portal_url is None:
            return Response("Sample data has no portal pages.", 404)
        return RedirectResponse(f"{self.portal_url}{request.url.path}?{request.url.query}")


def sign_in(portal_url: str) -> str:
    """Your own portal session, from the portal's normal MCP login. The password goes only to that portal."""
    print(f"Sign in to {portal_url} (your own password; the master password does not work here).")
    username, password = input("Portal username: ").strip(), getpass.getpass("Portal password: ")
    answer = httpx.post(f"{portal_url}/mcp/auth/login", json={"username": username, "password": password}, timeout=30)
    if answer.status_code != 200:
        raise SystemExit(f"The portal refused the sign-in (HTTP {answer.status_code}).")
    return answer.json()["access_token"]


def exchange(portal_url: str, value: str) -> tuple[int, str]:
    """The portal's own answer to a pass: the HTTP status and its error code, if any."""
    answer = httpx.post(f"{portal_url}/mcp/auth/exchange", json={"pass": value}, timeout=30)
    try:
        body = answer.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and "Missing or invalid token" in str(error.get("message")):
        raise SystemExit("The portal does not have the new Mcp.php and routes.php yet. Upload them, then try again.")
    code = str(error.get("code")) if isinstance(error, dict) else ""
    if code == "exchange_not_configured":
        raise SystemExit("The portal has the code but not its two settings. See --portal-settings.")
    if answer.status_code >= 500 or (answer.status_code != 200 and not code):
        raise SystemExit(f"The portal failed (HTTP {answer.status_code}). Has its iris_accounts migration run? See its log.")
    return answer.status_code, code


def check_exchange(portal_url: str, signer: PassSigner) -> tuple[bool, set[str]]:
    """The portal's own pass checks, and which test people are linked. Every person tried shows up at /iris-accounts."""
    if exchange(portal_url, signer.sign("106")) == (401, "invalid_credentials"):
        raise SystemExit("The portal refused a good pass: its two settings do not match this machine's. See --portal-settings.")
    now, results = int(time.time()), []

    def record(name: str, answer: tuple[int, str], wanted: tuple[int, str]) -> None:
        results.append(answer == wanted)
        print(f"{'PASS' if results[-1] else 'FAIL'}  {name}" + ("" if results[-1] else f"\n      the portal answered {answer}"))

    refused = (401, "invalid_credentials")
    for name, value in (
        ("a pass signed with another key", signer.sign("106", forged=True)),
        ("a pass for another portal", signer.sign("106", aud="portal-production")),
        ("a pass from another IRIS", signer.sign("106", iss="https://someone-else.invalid")),
        ("an expired pass", signer.sign("106", iat=now - 300, exp=now - 240)),
        ("a pass that lasts too long", signer.sign("106", exp=now + 3600)),
        ("something that is not a pass", "nonsense"),
    ):
        record(f"the portal refuses {name}", exchange(portal_url, value), refused)
    linked = set()
    for who, (subject, _) in PEOPLE.items():
        value = signer.sign(subject)
        answer = exchange(portal_url, value)
        if answer[0] == 200:
            linked.add(who)
            record(f"{who}'s pass works only once", exchange(portal_url, value), refused)
        else:
            record(f"{who} has no portal account linked, and gets no session", answer, (403, "not_linked"))
    return all(results), linked


def mcp(who: str | None, method: str, params: dict | None = None) -> httpx.Response:
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    if who:
        headers["Authorization"] = f"Bearer {who}"
    return httpx.post(MCP_URL, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, timeout=130)


def call(who: str, tool: str, args: dict | None = None) -> tuple[bool, str]:
    answer = mcp(who, "tools/call", {"name": tool, "arguments": args or {}}).json()
    if "error" in answer:
        return False, answer["error"]["message"]
    return not answer["result"]["isError"], answer["result"]["content"][0]["text"]


def check(offered: set[str], linked: set[str] | None = None) -> bool:
    """Read-only checks, safe against a real portal. `offered`: the tool groups the server sent IRIS. `linked`: the people with a portal account, or None for the stand-in."""
    bundles = {"get_bundle_options", "resolve_products", "list_products", "list_bundles", "get_bundle"}
    drafts = {"create_bundle_draft", "get_bundle_draft", "update_bundle_draft", "confirm_bundle"}
    reports = {"list_resellers", "get_commission_report"}
    expected = {
        "dev-lookup": bundles, "dev-bundles": bundles | drafts, "dev-reports": reports, "dev-sales": set(),
        "dev-commission": reports | {"get_commission_rules", "propose_commission_rules", "calculate_commission"},
    }
    results = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        results.append(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"\n      {detail[:300]}" if detail and not ok else ""))

    record("the server told IRIS its tool groups", offered == {"bundles", "bundles_create", "reports", "commission"}, f"sent {offered}")
    for who, tools in expected.items():
        answer = mcp(who, "tools/list")
        seen = {t["name"] for t in answer.json()["result"]["tools"]} if answer.status_code == 200 else None
        record(f"{who} sees {len(tools)} tools", seen == tools, f"saw {seen}")
    record("no token is refused", mcp(None, "tools/list").status_code == 401)
    record("an unknown token is refused", mcp("someone-else", "tools/list").status_code == 401)
    for who, tool in (("dev-bundles", "get_commission_report"), ("dev-reports", "confirm_bundle"), ("dev-sales", "list_resellers")):
        ok, text = call(who, tool)
        record(f"{who} cannot call {tool}", not ok and text.startswith("Unknown tool"), text)
    if linked is None or "dev-unlinked" not in linked:
        ok, text = call("dev-unlinked", "list_resellers")
        record("someone with no linked portal account is told so", not ok and "not linked" in text, text)
    for who, tool in (("dev-bundles", "get_bundle_options"), ("dev-reports", "list_resellers")):
        if linked is not None and who not in linked:
            print(f"TODO  {who} gets an answer from {tool}: link them at /iris-accounts, then run this again")
            continue
        ok, text = call(who, tool)
        record(f"{who} gets an answer from {tool}", ok, text)
    print(f"\n{sum(results)} of {len(results)} checks passed.")
    return all(results)


def main() -> int:
    parser = argparse.ArgumentParser(description="Try the Olympia Portal server on this machine.")
    parser.add_argument("--portal", help="a test portal to use, for example https://vt.olympia-development.com")
    parser.add_argument("--check", action="store_true", help="run the checks, then stop")
    parser.add_argument("--real-exchange", action="store_true", help="with --portal: use the portal's own IRIS sign-in")
    parser.add_argument("--portal-settings", action="store_true", help="print what a development portal needs for --real-exchange")
    options = parser.parse_args()
    if options.portal_settings:
        print("Development portals only. Add these two to constants_vault, encrypted:\n")
        for name, value in PassSigner().settings().items():
            print(f"{name}\n{value}\n")
        return 0
    if options.real_exchange and not options.portal:
        parser.error("--real-exchange needs --portal")

    url, fake, signer, linked, passed = (options.portal or "").rstrip("/") or None, None, None, None, True
    if url:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.path or not (parts.hostname or "").endswith(TEST_PORTALS):
            raise SystemExit(f"--portal must be an https:// address ending in {TEST_PORTALS}. Production is not allowed here.")
        if options.real_exchange:
            signer, token = PassSigner(), ""
            passed, linked = check_exchange(url, signer)
            print()
        else:
            token = sign_in(url)
    else:
        sys.path.insert(0, str(ROOT / "tests"))
        from fake_portal import TOKEN, FakePortal

        fake, token = FakePortal(), TOKEN

    # Stopping this script any way also stops the server it starts.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    client_secret = secrets.token_urlsafe(24)
    stand_in = StandIn(client_secret, url, token, fake, signer)
    web = uvicorn.Server(uvicorn.Config(stand_in.app(), host="127.0.0.1", port=STAND_IN_PORT, log_level="warning"))
    threading.Thread(target=web.run, daemon=True).start()

    local = f"http://127.0.0.1:{STAND_IN_PORT}"
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PORTAL_ENV": "development", "PORTAL_BASE_URL": local, "IRIS_INTERNAL_URL": local,
           "IRIS_CLIENT_ID": CLIENT_ID, "IRIS_CLIENT_SECRET": client_secret, "MCP_HOST": "127.0.0.1", "MCP_PORT": str(MCP_PORT)}
    for name in ("IRIS_AUDIENCE", "IRIS_CHAT_CLIENT_ID"):
        env.pop(name, None)
    (ROOT / "logs").mkdir(exist_ok=True)
    log_path = ROOT / "logs" / "local-test.log"
    with log_path.open("w") as log:
        server = subprocess.Popen([sys.executable, "-m", "portal_mcp.server"], cwd=ROOT, env=env, stdout=log, stderr=log)
        try:
            for _ in range(80):
                if server.poll() is not None:
                    raise SystemExit(f"The server did not start (is port {MCP_PORT} or {STAND_IN_PORT} in use?). See {log_path}.")
                try:
                    if web.started and mcp(None, "tools/list").status_code == 401:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
            else:
                raise SystemExit(f"The server did not answer in time. See {log_path}.")
            print(f"Olympia Portal server: {MCP_URL}   data: {url or 'samples in memory'}\n")
            passed = check(stand_in.offered, linked) and passed
            if options.check:
                return 0 if passed else 1
            print("\nTest people (send one as the bearer token):")
            for who, (_, groups) in PEOPLE.items():
                print(f"  {who:<15} {', '.join(groups) or 'no portal tools'}")
            print(f"\nServer log: {log_path}\nPress Ctrl+C to stop.")
            server.wait()
        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            server.terminate()
            server.wait(timeout=10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
