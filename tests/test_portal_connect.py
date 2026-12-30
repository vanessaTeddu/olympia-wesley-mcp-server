"""Claude and ChatGPT connected with an IRIS sign-in: the whole flow over the real HTTP app, driven the way Claude and a
browser drive it. IRIS and the portal are the stand-ins of test_portal_server.py."""

import base64
import hashlib
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.testclient import TestClient

from fake_portal import OTHER_TOKEN, TOKEN
from portal.client import PortalClient, PortalSettings
from portal_mcp import connect as connect_module

from portal_mcp.connect import ConnectSettings
from portal_mcp.iris import IrisUnavailable
from portal_mcp.server import create_server
from test_portal_server import CREATE, SETTINGS, FakeIris, LinkedPortal, text

BASE = "https://mcp-portal.test"
IRIS = "https://iris.test"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
CONNECT = ConnectSettings(BASE, IRIS, "portal-connect-staging", "c0nnect-secret")


class SignInIris(FakeIris):
    """FakeIris, plus the part of POST /api/oidc/token people sign in with: codes and refresh tokens that work once."""

    def __init__(self):
        super().__init__()
        self.codes, self.refresh, self.revoked, self.renewals = {}, {}, [], 0
        self.expires_in = 3600

    def approve(self, url, who):
        """IRIS's own page: the signed-in person is sent back with a code. Returns the address."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{IRIS}/api/oidc/authorize"
        asked = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert asked["client_id"] == CONNECT.client_id and asked["code_challenge_method"] == "S256"
        code = secrets.token_urlsafe(8)
        self.codes[code] = (who, asked)
        return f"{asked['redirect_uri']}?code={code}&state={asked['state']}"

    def issue(self, who):
        access, refresh = f"ira_{secrets.token_hex(8)}", f"irr_{secrets.token_hex(8)}"
        self.people[access] = [*self.people[who][:2], CONNECT.client_id]
        self.refresh[refresh] = who
        return httpx.Response(200, json={"access_token": access, "refresh_token": refresh, "expires_in": self.expires_in})

    def handle(self, request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} if request.method == "POST" else {}
        ours = httpx.BasicAuth(CONNECT.client_id, CONNECT.client_secret)._auth_header
        if self.down or form.get("grant_type") not in ("authorization_code", "refresh_token") and "token" not in form:
            return super().handle(request)
        assert request.headers["authorization"] == ours
        if request.url.path == "/api/oidc/revoke":
            self.revoked.append(form["token"])
            self.people.pop(form["token"], None)
            return httpx.Response(200, json={})
        if self.refuse:
            return super().handle(request)
        if form["grant_type"] == "refresh_token":
            self.renewals += 1
            who = self.refresh.pop(form["refresh_token"], None)
        else:
            who, asked = self.codes.pop(form["code"], (None, {}))
            proof = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if proof != asked.get("code_challenge") or form["redirect_uri"] != asked["redirect_uri"]:
                who = None
        return self.issue(who) if who else httpx.Response(400, json={"error": "invalid_grant"})


class Claude:
    def __init__(self):
        self.iris, self.portal = SignInIris(), LinkedPortal()
        client = PortalClient(
            PortalSettings(base_url="https://portal.test", environment="staging"),
            http=httpx.AsyncClient(base_url="https://portal.test", transport=self.portal.transport()),
        )
        iris_http = httpx.AsyncClient(base_url="http://iris", transport=httpx.MockTransport(self.iris.handle))
        server = create_server(client, "staging", SETTINGS, iris_http, CONNECT)
        from mcp.server.transport_security import TransportSecuritySettings
        self.app = server.streamable_http_app(
            stateless_http=True, json_response=True, transport_security=TransportSecuritySettings(allowed_hosts=["mcp-portal.test"])
        )
        self.http = TestClient(self.app, base_url=BASE, follow_redirects=False)

    def register(self, redirect_uri=CLAUDE, **more):
        return self.http.post("/register", json={
            "redirect_uris": [redirect_uri], "client_name": "Claude", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], **more,
        })

    def start(self, **more):
        """Claude opens the browser: returns the address of our page."""
        self.client_id = self.register(**more).json()["client_id"]
        self.verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        answer = self.http.get("/authorize", params={
            "response_type": "code", "client_id": self.client_id, "redirect_uri": CLAUDE, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "xyz", "resource": f"{BASE}/mcp", **more,
        })
        return answer.headers["location"]

    def press_continue(self, page_url):
        page = self.http.get(page_url)
        form = dict(re.findall(r'name="(request|proof)" value="([^"]+)"', page.text))
        return self.http.post("/connect", data=form)

    def back_from_iris(self, who="ann", **more):
        """Everything up to IRIS sending the browser back: returns that address."""
        return self.iris.approve(self.press_continue(self.start(**more)).headers["location"], who)

    def swap(self, location):
        code = parse_qs(urlsplit(location).query)["code"][0]
        return self.token(grant_type="authorization_code", code=code, redirect_uri=CLAUDE, code_verifier=self.verifier)

    def token(self, **form):
        return self.http.post("/token", data={"client_id": self.client_id, "resource": f"{BASE}/mcp", **form})

    def connect(self, who="ann", **more):
        answer = self.http.get(self.back_from_iris(who, **more))
        assert answer.status_code == 302 and answer.headers["location"].startswith(CLAUDE), answer.text
        return self.swap(answer.headers["location"]).json()

    def send(self, token, method, params=None):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def tools(self, token):
        return {tool["name"] for tool in self.send(token, "tools/list").json()["result"]["tools"]}

    def call(self, token, tool):
        return self.send(token, "tools/call", {"name": tool, "arguments": {}}).json()


@pytest.fixture
def now(monkeypatch):
    """The provider's clock, moved by the test."""
    import time
    moment = [time.time()]
    monkeypatch.setattr(connect_module.IrisConnectProvider.__init__, "__defaults__", (lambda: moment[0],))
    return moment


@pytest.fixture
def claude(now):
    claude = Claude()
    with claude.http:
        yield claude


# -- the ordinary way


def test_someone_connects_with_iris_and_uses_their_own_tools_as_themselves(claude):
    ann = claude.connect("ann")
    assert claude.tools(ann["access_token"]) == CREATE
    assert claude.call(ann["access_token"], "get_bundle_options")["result"]["isError"] is False
    bob = claude.connect("bob")
    assert "list_resellers" in claude.tools(bob["access_token"]) and "confirm_bundle" not in claude.tools(bob["access_token"])
    assert claude.call(bob["access_token"], "list_resellers")["result"]["isError"] is False
    sent = [r.headers.get("Authorization", "") for r in claude.portal.requests]
    assert f"Bearer {TOKEN}" in sent and f"Bearer {OTHER_TOKEN}" in sent
    assert not any("ira_" in value for value in sent)


def test_claude_finds_out_where_to_sign_in(claude):
    refused = claude.send(None, "tools/list")
    assert refused.status_code == 401 and "oauth-protected-resource/mcp" in refused.headers["www-authenticate"]
    about = claude.http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert about["resource"] == f"{BASE}/mcp" and about["authorization_servers"][0].rstrip("/") == BASE


def test_the_page_names_the_app_and_asks_for_no_password(claude):
    page = claude.http.get(claude.start())
    assert "Claude wants to use" in page.text and "claude.ai" in page.text and "Continue with IRIS" in page.text
    assert 'type="password"' not in page.text
    policy = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy and f"form-action 'self' {IRIS}" in policy
    cookie = page.headers["set-cookie"]
    assert cookie.startswith("__Host-iris-connect=") and "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    for link in re.findall(r'(?:href|src)="([^"]+)"', page.text):
        assert claude.http.get(link).status_code == 200


def test_claude_never_receives_an_iris_token(claude):
    tokens = claude.connect()
    assert not any(value in claude.iris.people or value in claude.iris.refresh for value in (tokens["access_token"], tokens["refresh_token"]))


def test_a_name_from_outside_cannot_become_html(claude):
    client = claude.http.post("/register", json={"redirect_uris": [CLAUDE], "client_name": "<script>x</script>", "token_endpoint_auth_method": "none"})
    url = claude.http.get("/authorize", params={
        "response_type": "code", "client_id": client.json()["client_id"], "redirect_uri": CLAUDE, "code_challenge": "a" * 43, "code_challenge_method": "S256",
    }).headers["location"]
    assert "<script>x" not in claude.http.get(url).text


# -- attacks


@pytest.mark.parametrize("uri", ["https://evil.example/cb", "https://claude.ai.evil.example/api/mcp/auth_callback", "https://chatgpt.com.evil.example/connector/oauth/x"])
def test_another_site_cannot_register(claude, uri):
    assert claude.register(uri).status_code == 400


def test_a_sign_in_prepared_in_another_browser_is_refused(claude):
    # The attacker clicks Continue themselves and sends the victim the rest: IRIS approves the victim without asking.
    prepared = claude.press_continue(claude.start()).headers["location"]
    victim = TestClient(claude.app, base_url=BASE, follow_redirects=False)
    victim.get(claude.start())  # even with a cookie of their own
    answer = victim.get(claude.iris.approve(prepared, "ann"))
    assert answer.status_code == 400 and "another browser" in answer.text
    assert not claude.iris.refresh  # the code was never swapped


def test_another_site_cannot_press_continue(claude):
    url = claude.start()
    request_id = url.split("request=")[1]
    assert claude.http.post("/connect", data={"request": request_id}).status_code == 400  # no cookie
    claude.http.get(url)
    assert claude.http.post("/connect", data={"request": request_id, "proof": "x"}).status_code == 400  # cookie, no proof


def test_links_and_codes_work_once(claude):
    back = claude.back_from_iris()
    location = claude.http.get(back).headers["location"]
    assert claude.http.get(back).status_code == 400
    assert claude.swap(location).status_code == 200
    assert claude.swap(location).status_code == 400


def test_old_links_and_codes_stop_working(claude, now):
    url, back = claude.start(), claude.back_from_iris()
    now[0] += 601
    assert claude.http.get(url).status_code == 400 and claude.http.get(back).status_code == 400
    location = claude.http.get(claude.back_from_iris()).headers["location"]
    now[0] += 301
    assert claude.swap(location).status_code == 400


def test_a_code_needs_claudes_own_proof(claude):
    location = claude.http.get(claude.back_from_iris()).headers["location"]
    claude.verifier = "w" * 64
    assert claude.swap(location).status_code == 400


def test_iris_tokens_are_not_accepted_directly(claude):
    claude.connect()
    chat_token, own_app_token = "ann", next(t for t in claude.iris.people if t.startswith("ira_"))
    assert claude.send(chat_token, "tools/list").status_code == 401
    assert claude.send(own_app_token, "tools/list").status_code == 401


def test_a_stolen_refresh_token_ends_the_connection_for_both(claude, now):
    first = claude.connect()
    second = claude.token(grant_type="refresh_token", refresh_token=first["refresh_token"]).json()
    # a repeated request right away is refused, and nothing else happens
    assert claude.token(grant_type="refresh_token", refresh_token=first["refresh_token"]).status_code == 400
    assert claude.tools(second["access_token"])
    now[0] += 61
    assert claude.token(grant_type="refresh_token", refresh_token=first["refresh_token"]).status_code == 400
    assert claude.send(second["access_token"], "tools/list").status_code == 401
    assert claude.token(grant_type="refresh_token", refresh_token=second["refresh_token"]).status_code == 400
    assert any(token.startswith("irr_") for token in claude.iris.revoked)


def test_another_app_cannot_use_the_refresh_token(claude):
    tokens = claude.connect()
    claude.start()  # registers a second app
    assert claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"]).status_code == 400


def test_a_flood_of_registrations_does_not_disconnect_anyone(claude, monkeypatch):
    monkeypatch.setattr(connect_module, "MAX_ENTRIES", 5)
    tokens, client_id = claude.connect(), claude.client_id
    for _ in range(12):
        claude.register()
    claude.client_id = client_id
    assert claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"]).status_code == 200


# -- staying connected, and stopping


def test_a_connection_outlives_both_tokens_without_asking_again(claude, now):
    tokens = claude.connect()
    now[0] += 3601
    assert claude.send(tokens["access_token"], "tools/list").status_code == 401
    tokens = claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"]).json()
    assert claude.tools(tokens["access_token"]) == CREATE and claude.iris.renewals == 1


def test_requests_at_the_same_time_renew_once(claude, now):
    claude.iris.expires_in = 120
    tokens = claude.connect()
    now[0] += 61
    claude.iris.expires_in = 3600
    with ThreadPoolExecutor(8) as pool:
        assert all(a.status_code == 200 for a in pool.map(lambda _: claude.send(tokens["access_token"], "tools/list"), range(16)))
    assert claude.iris.renewals == 1


def test_iris_being_down_does_not_end_the_connection(claude, now):
    claude.iris.expires_in = 60
    tokens = claude.connect()
    claude.iris.down = True
    assert claude.send(tokens["access_token"], "tools/list").status_code == 503
    assert claude.send("made-up", "tools/list").status_code == 401
    claude.iris.down = False
    claude.iris.refuse = 401  # a wrong secret is our problem, not the person's
    assert claude.send(tokens["access_token"], "tools/list").status_code == 503
    claude.iris.refuse = None
    assert claude.tools(tokens["access_token"]) == CREATE


def test_an_iris_that_is_down_while_checking_a_live_token_is_a_503_too(claude, monkeypatch):
    tokens = claude.connect()
    monkeypatch.setattr("portal_mcp.iris.VERIFY_SECONDS", 0)
    claude.iris.down = True
    assert claude.send(tokens["access_token"], "tools/list").status_code == 503


def test_iris_going_down_in_the_middle_of_a_sign_in_is_explained(claude, monkeypatch):
    async def down(self, token):
        raise IrisUnavailable
    back = claude.back_from_iris()
    monkeypatch.setattr("portal_mcp.iris.IrisVerifier.verify_token", down)
    answer = claude.http.get(back)
    assert answer.status_code == 502 and "could not be reached" in answer.text


@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_disconnecting_works_while_iris_is_down(claude, monkeypatch, which):
    tokens = claude.connect()
    monkeypatch.setattr("portal_mcp.iris.VERIFY_SECONDS", 0)
    claude.iris.down = True
    form = {"client_id": claude.client_id, "client_secret": "", "token": tokens[which], "token_type_hint": which}
    assert claude.http.post("/revoke", data=form).status_code == 200
    claude.iris.down = False
    assert claude.send(tokens["access_token"], "tools/list").status_code == 401
    assert claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"]).status_code == 400


def test_another_app_cannot_disconnect_someone(claude):
    tokens = claude.connect()
    other = claude.register().json()["client_id"]
    claude.http.post("/revoke", data={"client_id": other, "client_secret": "", "token": tokens["access_token"]})
    assert claude.send(tokens["access_token"], "tools/list").status_code == 200


def test_an_app_may_repeat_its_scope_when_it_renews(claude):
    tokens = claude.connect(scope="portal")
    for _ in range(2):
        answer = claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"], scope="portal")
        assert answer.status_code == 200, answer.text
        tokens = answer.json()
    assert claude.tools(tokens["access_token"]) == CREATE  # a scope never decides which tools someone gets
    refused = claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"], scope="other")
    assert refused.json()["error"] == "invalid_scope"


def test_nobody_can_make_the_server_remember_something_big(claude):
    assert claude.register(client_name="A" * 9_000).status_code == 400
    claude.start()
    answer = claude.http.get("/authorize", params={
        "response_type": "code", "client_id": claude.client_id, "redirect_uri": CLAUDE, "code_challenge": "x" * 43,
        "code_challenge_method": "S256", "state": "A" * 9_000,
    })
    assert "error=invalid_request" in answer.headers["location"]


def test_a_sign_in_iris_ended_cannot_be_renewed(claude):
    claude.iris.expires_in = 60  # renewed on every request
    tokens = claude.connect()
    claude.iris.refresh.clear()
    assert claude.send(tokens["access_token"], "tools/list").status_code == 401
    assert claude.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"]).status_code == 400


def test_disconnecting_ends_the_iris_sign_in_too(claude):
    tokens = claude.connect()
    assert claude.http.post("/revoke", data={"client_id": claude.client_id, "client_secret": "", "token": tokens["refresh_token"]}).status_code == 200
    assert claude.send(tokens["access_token"], "tools/list").status_code == 401
    assert {token[:4] for token in claude.iris.revoked} == {"ira_", "irr_"}


# -- when it cannot continue


def test_someone_without_a_portal_add_on_is_told_and_not_connected(claude):
    answer = claude.http.get(claude.back_from_iris("sal"))
    assert answer.status_code == 403 and "no Olympia Portal add-on" in answer.text
    assert len(claude.iris.revoked) == 2


def test_iris_refusing_or_being_down_is_explained(claude):
    back = claude.back_from_iris()
    claude.iris.codes.clear()
    assert "did not accept this sign-in" in claude.http.get(back).text
    back = claude.back_from_iris()
    claude.iris.down = True
    assert claude.http.get(back).status_code == 502
    claude.iris.down = False
    state = parse_qs(urlsplit(claude.press_continue(claude.start()).headers["location"]).query)["state"][0]
    assert "IRIS did not sign you in" in claude.http.get(f"/iris/callback?error=access_denied&state={state}").text
    assert claude.http.get("/iris/callback").status_code == 400


def test_messages_do_not_mention_iris_chat(claude):
    claude.portal.links.clear()
    tokens = claude.connect("bob")
    assert "not linked" in text(claude.call(tokens["access_token"], "list_resellers"))
    claude.iris.refuse = 400
    told = text(claude.call(tokens["access_token"], "list_resellers"))
    assert "Reconnect this connector" in told and "Chat" not in told


def test_nothing_secret_is_logged(claude, caplog):
    caplog.set_level("DEBUG", logger="portal_mcp")
    tokens = claude.connect("bob")
    claude.call(tokens["access_token"], "list_resellers")
    assert "IRIS user 2 connected 'Claude'" in caplog.text
    held = [t for t in [*claude.iris.people, *claude.iris.refresh] if t.startswith("ir")]
    for secret in (*tokens.values(), *held, CONNECT.client_secret):
        assert not isinstance(secret, str) or len(secret) < 10 or secret not in caplog.text
    assert CONNECT.client_secret not in repr(CONNECT)


# -- settings

ENV = {"IRIS_PUBLIC_URL": "https://iris.example.com", "IRIS_CONNECT_CLIENT_ID": "portal-connect-staging", "IRIS_CONNECT_CLIENT_SECRET": "x"}


def test_settings_are_read(claude):
    assert ConnectSettings.from_env(BASE, ENV).iris_url == "https://iris.example.com"
    assert ConnectSettings.from_env(BASE, {**ENV, "IRIS_PUBLIC_URL": "http://localhost:3000/"}).iris_url == "http://localhost:3000"


@pytest.mark.parametrize("change", [
    {"IRIS_PUBLIC_URL": ""}, {"IRIS_PUBLIC_URL": "http://iris.example.com"}, {"IRIS_PUBLIC_URL": "https://iris.example.com/api"},
    {"IRIS_CONNECT_CLIENT_ID": ""}, {"IRIS_CONNECT_CLIENT_SECRET": " "},
])
def test_missing_or_unsafe_settings_stop_the_server(change):
    with pytest.raises(SystemExit):
        ConnectSettings.from_env(BASE, {**ENV, **change})
