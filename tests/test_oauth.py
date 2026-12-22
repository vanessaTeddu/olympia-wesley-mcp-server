"""Sign-in through Claude (OAuth): Claude registers, the person signs in on our page, tools act as that person."""

import base64
import hashlib
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.testclient import TestClient

from bundle_mcp import oauth as oauth_module
from bundle_mcp import server as server_module
from bundle_mcp.server import create_server
from fake_portal import OTHER_TOKEN, TOKEN, FakePortal
from portal.client import PortalClient, PortalSettings
from reports_mcp.server import create_server as create_reports_server

BASE = "http://localhost:8000"
CLAUDE = "https://claude.ai/api/mcp/auth_callback"
OPTIONS_CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_bundle_options", "arguments": {}}}


class Flow:
    """A server in OAuth mode wired to the fake portal, driven the way Claude drives it."""

    def __init__(self, portal=None, extra_redirects=(), factory=create_server):
        self.portal = portal or FakePortal()
        http = httpx.AsyncClient(base_url="https://portal.test", transport=self.portal.transport())
        client = PortalClient(PortalSettings(base_url="https://portal.test", environment="development"), http=http)
        self.server = factory(client, "development", public_url=BASE, extra_redirects=extra_redirects)
        app = self.server.streamable_http_app(stateless_http=True, json_response=True)
        self.http = TestClient(app, base_url=BASE, follow_redirects=False)

    def __enter__(self):
        self.http.__enter__()  # starts the server's background tasks
        return self

    def __exit__(self, *exc):
        self.http.__exit__(*exc)

    def register(self, redirect_uri=CLAUDE):
        return self.http.post("/register", json={
            "redirect_uris": [redirect_uri], "client_name": "Claude", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"], "response_types": ["code"],
        })

    def start(self, client_id):
        """Steps 1-2: returns the login page URL and the PKCE verifier."""
        self.verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        response = self.http.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": CLAUDE, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "xyz", "resource": f"{BASE}/mcp",
        })
        assert response.status_code == 302, response.text
        return response.headers["location"]

    def sign_in(self, login_url, username="tester", password="pw"):
        request_id = parse_qs(urlsplit(login_url).query)["request"][0]
        return self.http.post("/login", data={"request": request_id, "username": username, "password": password})

    def swap(self, client_id, code):
        return self.http.post("/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE, "client_id": client_id,
            "code_verifier": self.verifier, "resource": f"{BASE}/mcp",
        })

    def connect(self, username="tester", password="pw"):
        """The whole sign-in. Returns Claude's access token."""
        client_id = self.register().json()["client_id"]
        signed_in = self.sign_in(self.start(client_id), username, password)
        code = parse_qs(urlsplit(signed_in.headers["location"]).query)["code"][0]
        return self.swap(client_id, code).json()["access_token"]

    def mcp(self, token, body=OPTIONS_CALL):
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.http.post("/mcp", json=body, headers=headers)


def test_without_signing_in_claude_is_told_where_to_sign_in():
    with Flow() as flow:
        refused = flow.mcp(None)
        assert refused.status_code == 401
        assert "/.well-known/oauth-protected-resource/mcp" in refused.headers["www-authenticate"]
        resource = flow.http.get("/.well-known/oauth-protected-resource/mcp").json()
        assert resource["resource"] == f"{BASE}/mcp"
        metadata = flow.http.get("/.well-known/oauth-authorization-server").json()
        assert metadata["registration_endpoint"] == f"{BASE}/register"


def test_full_sign_in_then_tools_act_as_that_person():
    with Flow() as flow:
        client_id = flow.register().json()["client_id"]
        login_url = flow.start(client_id)
        assert login_url.startswith(f"{BASE}/login?request=")
        page = flow.http.get(login_url)
        assert page.status_code == 200 and "Claude wants to create product bundles as you" in page.text
        assert "DEVELOPMENT portal" in page.text and page.headers["x-frame-options"] == "DENY"

        wrong = flow.sign_in(login_url, password="nope")
        assert wrong.status_code == 401 and "Wrong username or password" in wrong.text

        ok = flow.sign_in(login_url)
        assert ok.status_code == 302
        back = urlsplit(ok.headers["location"])
        assert f"{back.scheme}://{back.netloc}{back.path}" == CLAUDE
        query = parse_qs(back.query)
        assert query["state"] == ["xyz"]
        assert "expired" in flow.sign_in(login_url).text, "a login link works once"

        token = flow.swap(client_id, query["code"][0])
        assert token.status_code == 200, token.text
        access = token.json()["access_token"]
        assert access != TOKEN and TOKEN not in token.text, "Claude never sees the portal token"
        assert 0 < token.json()["expires_in"] <= 28800 and "refresh_token" not in token.json()
        assert flow.swap(client_id, query["code"][0]).status_code == 400, "a code works once"

        result = flow.mcp(access)
        assert result.status_code == 200, result.text
        assert result.json()["result"]["structuredContent"]["environment"] == "development"
        assert flow.portal.requests[-1].headers["Authorization"] == f"Bearer {TOKEN}"


def test_two_people_each_act_as_themselves():
    with Flow() as flow:
        mine = flow.connect("tester", "pw")
        theirs = flow.connect("other", "pw2")
        draft_call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "create_bundle_draft", "arguments": {
            "bundle": {"title": "ZZ TEST kit", "category_id": 15, "compounding_type": "503A", "components": [{"product_id": 1127, "quantity": 1}]}}}}
        draft = flow.mcp(mine, draft_call).json()["result"]["structuredContent"]
        assert flow.portal.requests[-1].headers["Authorization"] == f"Bearer {TOKEN}"

        get_call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "get_bundle_draft", "arguments": {"draft_id": draft["draft_id"]}}}
        assert flow.mcp(mine, get_call).json()["result"]["structuredContent"]["version"] == 1
        other = flow.mcp(theirs, get_call).json()["result"]
        assert other["isError"] is True and "Draft not found" in other["content"][0]["text"]

        flow.mcp(theirs)
        assert flow.portal.requests[-1].headers["Authorization"] == f"Bearer {OTHER_TOKEN}"


def test_made_up_or_revoked_tokens_are_refused():
    with Flow() as flow:
        assert flow.mcp("made-up").status_code == 401
        access = flow.connect()
        flow.portal.revoked.add(TOKEN)  # the portal ended the session, e.g. logged out elsewhere
        result = flow.mcp(access).json()["result"]
        assert result["isError"] is True and "Reconnect the connector" in result["content"][0]["text"]


def test_access_ends_when_the_portal_token_expires():
    with Flow() as flow:
        access = flow.connect()
        later = time.time() + 28800 + 1
        flow.server._auth_server_provider._clock = lambda: later  # 8 hours on
        assert flow.mcp(access).status_code == 401


@pytest.mark.parametrize("uri,allowed", [
    ("https://evil.example/callback", False),
    ("https://claude.ai.evil.example/api/mcp/auth_callback", False),
    ("http://claude.ai/api/mcp/auth_callback", False),
    ("https://claude.ai/api/mcp/auth_callback", True),
    ("http://localhost:53123/callback", True),
    ("http://127.0.0.1:53123/callback", True),
    # ChatGPT: its per-connector callback and its fixed one
    ("https://chatgpt.com/connector/oauth/AbC_12-x", True),
    ("https://chatgpt.com/connector_platform_oauth_redirect", True),
    # look-alikes that must still be refused
    ("https://chatgpt.com.evil.example/connector/oauth/abc", False),
    ("https://evil.example/chatgpt.com/connector/oauth/abc", False),
    ("http://chatgpt.com/connector/oauth/abc", False),
    ("https://chatgpt.com/connector/oauth/", False),
    ("https://chatgpt.com/connector/oauth/abc/../../evil", False),
    ("https://chatgpt.com/connector/oauth/abc?next=https://evil.example", False),
    ("https://chatgpt.com/connector/oauth/abc#x", False),
    ("https://chatgpt.com/somewhere/else", False),
    ("https://chatgpt.com/connector_platform_oauth_redirect/extra", False),
])
def test_only_claude_chatgpt_or_local_programs_can_register(uri, allowed):
    with Flow() as flow:
        assert (flow.register(uri).status_code == 201) is allowed


OPEN_WEBUI = "https://chat.example.com/oauth/clients/mcp:bundles-dev/callback"


@pytest.mark.parametrize("uri,allowed", [
    (OPEN_WEBUI, True),
    # only that exact address: not another connection, host, scheme, path or extra part
    ("https://chat.example.com/oauth/clients/mcp:other/callback", False),
    ("https://chat.example.com/oauth/clients/mcp:bundles-dev/callback/", False),
    ("https://chat.example.com/oauth/clients/mcp:bundles-dev/callback?next=https://evil.example", False),
    ("http://chat.example.com/oauth/clients/mcp:bundles-dev/callback", False),
    ("https://chat.example.com.evil.example/oauth/clients/mcp:bundles-dev/callback", False),
    ("https://evil.example/oauth/clients/mcp:bundles-dev/callback", False),
    # the built-in ones still work
    (CLAUDE, True),
    ("https://evil.example/callback", False),
])
def test_a_listed_open_webui_address_can_register_but_nothing_like_it(uri, allowed):
    with Flow(extra_redirects=(OPEN_WEBUI,)) as flow:
        assert (flow.register(uri).status_code == 201) is allowed


def test_without_the_setting_open_webui_is_refused():
    with Flow() as flow:
        assert flow.register(OPEN_WEBUI).status_code == 400


def test_the_browser_goes_back_to_open_webui_after_signing_in():
    with Flow(extra_redirects=(OPEN_WEBUI,)) as flow:
        client_id = flow.register(OPEN_WEBUI).json()["client_id"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 43).digest()).rstrip(b"=").decode()
        login_url = flow.http.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": OPEN_WEBUI, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "s",
        }).headers["location"]
        page = flow.http.get(urlsplit(login_url).path + "?" + urlsplit(login_url).query)
        assert "https://chat.example.com" in page.headers["content-security-policy"]


@pytest.mark.parametrize("redirect_uri,origin", [
    (CLAUDE, "https://claude.ai"),
    ("http://localhost:54397/callback", "http://localhost:54397"),  # Claude Code
    ("https://chatgpt.com/connector/oauth/abc123", "https://chatgpt.com"),  # ChatGPT
])
def test_the_browser_is_allowed_to_go_back_to_claude_after_signing_in(redirect_uri, origin):
    """Browsers apply the page's form-action to the redirect after the form is sent, so Claude's origin must be in it,
    or the browser blocks the return and the person is left on our page with a used link."""
    with Flow() as flow:
        client_id = flow.register(redirect_uri).json()["client_id"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 43).digest()).rstrip(b"=").decode()
        login_url = flow.http.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "code_challenge": challenge,
            "code_challenge_method": "S256", "resource": f"{BASE}/mcp",
        }).headers["location"]
        for page in (flow.http.get(login_url), flow.sign_in(login_url, password="nope")):
            policy = page.headers["content-security-policy"]
            assert f"form-action 'self' {origin};" in policy and "frame-ancestors 'none'" in policy
        assert "form-action 'self';" in flow.http.get("/login?request=nonsense").headers["content-security-policy"]


def test_unknown_or_expired_login_links_show_no_form():
    with Flow() as flow:
        page = flow.http.get("/login?request=nonsense")
        assert page.status_code == 400 and "<form" not in page.text
        posted = flow.http.post("/login", data={"request": "nonsense", "username": "tester", "password": "pw"})
        assert posted.status_code == 400 and flow.portal.logins == []


def test_sign_in_attempts_are_limited_before_they_reach_the_portal():
    with Flow() as flow:
        login_url = flow.start(flow.register().json()["client_id"])
        for _ in range(20):
            assert flow.sign_in(login_url, password="nope").status_code == 401
        limited = flow.sign_in(login_url)
        assert limited.status_code == 429 and len(flow.portal.logins) == 20


def test_a_locked_account_shows_the_portals_message():
    with Flow() as flow:
        locked = flow.sign_in(flow.start(flow.register().json()["client_id"]), username="locked")
        assert locked.status_code == 400 and "Too many attempts" in locked.text


def test_the_password_is_never_logged(caplog):
    caplog.set_level("DEBUG")
    with Flow() as flow:
        flow.sign_in(flow.start(flow.register().json()["client_id"]), password="pw-secret-123")
        flow.connect()
    assert flow.portal.logins[0]["password"] == "pw-secret-123"  # it did reach the portal
    assert "pw-secret-123" not in caplog.text


# -- choosing the mode at startup

@pytest.mark.parametrize("env,expected", [
    ({}, None),
    ({"MCP_AUTH": "token"}, None),
    ({"MCP_AUTH": "oauth", "MCP_PUBLIC_URL": "https://bundles.example.com/"}, "https://bundles.example.com"),
    ({"MCP_AUTH": "oauth", "MCP_PUBLIC_URL": "http://localhost:8010"}, "http://localhost:8010"),
])
def test_public_url_from_the_environment(monkeypatch, env, expected):
    for name in ("MCP_AUTH", "MCP_PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert server_module._public_url() == expected


@pytest.mark.parametrize("env", [
    {"MCP_AUTH": "oauth"},
    {"MCP_AUTH": "oauth", "MCP_PUBLIC_URL": "http://bundles.example.com"},
    {"MCP_AUTH": "oauth", "MCP_PUBLIC_URL": "https://bundles.example.com/mcp"},
    {"MCP_AUTH": "sometimes"},
])
def test_bad_sign_in_settings_stop_the_server(monkeypatch, env):
    for name in ("MCP_AUTH", "MCP_PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit):
        server_module._public_url()


@pytest.mark.parametrize("value,expected", [
    ("", ()),
    ("  ", ()),
    (OPEN_WEBUI, (OPEN_WEBUI,)),
    (f" {OPEN_WEBUI} , https://chat.example.com/oauth/clients/mcp:bundles/callback ,{OPEN_WEBUI}",
     (OPEN_WEBUI, "https://chat.example.com/oauth/clients/mcp:bundles/callback")),
])
def test_extra_redirects_from_the_environment(monkeypatch, value, expected):
    monkeypatch.setenv("MCP_EXTRA_REDIRECTS", value)
    assert server_module._extra_redirects() == expected


@pytest.mark.parametrize("value", [
    "http://chat.example.com/oauth/clients/mcp:bundles-dev/callback",   # not https
    "https://chat.example.com",                                         # no path
    "https://chat.example.com/",
    "https://*.example.com/oauth/callback",                             # wildcard
    "https://chat.example.com/oauth/*",
    "https://chat.example.com/callback?x=1",                            # query
    "https://chat.example.com/callback#x",                              # fragment
    "https://user:pw@chat.example.com/callback",                        # credentials in the address
    "chat.example.com/callback",                                        # no scheme
])
def test_bad_extra_redirects_stop_the_server(monkeypatch, value):
    monkeypatch.setenv("MCP_EXTRA_REDIRECTS", value)
    with pytest.raises(SystemExit):
        server_module._extra_redirects()


def test_no_extra_redirects_when_the_setting_is_missing(monkeypatch):
    monkeypatch.delenv("MCP_EXTRA_REDIRECTS", raising=False)
    assert server_module._extra_redirects() == ()


# -- hostnames the server accepts

def test_gateway_hosts_are_accepted_with_and_without_a_port(monkeypatch):
    from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings

    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "gateway.example.com, other.example.com:8443")
    hosts, origins = server_module._extra_hosts("https://bundles.example.com")
    check = TransportSecurityMiddleware(TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins))
    # Over HTTPS on 443 the Host header has no port: this is how claude.ai and browsers reach the server.
    for host in ("bundles.example.com", "gateway.example.com", "gateway.example.com:8443", "other.example.com:8443"):
        assert check._validate_host(host), host
    for host in ("evil.example.com", "bundles.example.com.evil.example", "other.example.com"):
        assert not check._validate_host(host), host
    assert check._validate_origin("https://bundles.example.com")


# -- the login page: template, stylesheet and escaping

def test_the_login_page_loads_its_stylesheet_and_script_from_this_server_only():
    with Flow() as flow:
        page = flow.http.get(flow.start(flow.register().json()["client_id"]))
        assert '<link rel="stylesheet" href="/login.css?v=' in page.text
        policy = page.headers["content-security-policy"]
        assert "style-src 'self';" in policy and "script-src 'self';" in policy and "unsafe-inline" not in policy
        css = flow.http.get("/login.css")
        assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
        assert ".alert" in css.text
        assert '<script src="/login.js?v=' in page.text
        assert 'type="button" aria-controls="portal-password"' in page.text
        script = flow.http.get("/login.js")
        assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")


def test_the_login_page_links_to_its_files_by_content_version():
    """Cache busting: each link carries a hash of the file's contents, so after a deploy that changes a file,
    Cloudflare and browsers see a new URL and fetch the new file instead of reusing an old copy."""
    with Flow() as flow:
        page = flow.http.get(flow.start(flow.register().json()["client_id"]))
        for name, content in (("css", oauth_module._LOGIN_CSS), ("js", oauth_module._LOGIN_JS), ("logo", oauth_module._LOGIN_LOGO)):
            url = oauth_module.ASSET_URLS[name]
            assert url.endswith(f"?v={oauth_module._fingerprint(content)}")
            assert f'"{url}"' in page.text, f"the page does not link to {url}"
            served = flow.http.get(url)
            assert served.status_code == 200 and served.content == (content.encode() if isinstance(content, str) else content)


def test_a_changed_file_gets_a_new_version():
    assert oauth_module._fingerprint("a { color: red }") != oauth_module._fingerprint("a { color: blue }")
    assert oauth_module._fingerprint("same") == oauth_module._fingerprint(b"same")


def test_text_from_outside_is_escaped_on_the_login_page():
    """A client chooses its own name when it registers, so the page must never treat it as HTML."""
    with Flow() as flow:
        registered = flow.http.post("/register", json={
            "redirect_uris": [CLAUDE], "client_name": '<script>alert("x")</script>', "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"], "response_types": ["code"],
        })
        page = flow.http.get(flow.start(registered.json()["client_id"]))
        assert "<script>" not in page.text
        assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; wants to create product bundles as you." in page.text


REPORTS_OPEN_WEBUI = "https://chat.example.com/oauth/clients/mcp:reports-dev/callback"


def test_the_reports_server_accepts_only_its_own_open_webui_address():
    with Flow(extra_redirects=(REPORTS_OPEN_WEBUI,), factory=create_reports_server) as flow:
        assert flow.register(REPORTS_OPEN_WEBUI).status_code == 201
        assert flow.register(OPEN_WEBUI).status_code == 400  # the bundle server's address


def test_the_bundle_server_accepts_only_its_own_open_webui_address():
    with Flow(extra_redirects=(OPEN_WEBUI,)) as flow:
        assert flow.register(OPEN_WEBUI).status_code == 201
        assert flow.register(REPORTS_OPEN_WEBUI).status_code == 400  # the reports server's address


@pytest.mark.parametrize("factory,purpose", [
    (create_server, "create product bundles"),
    (create_reports_server, "pull commission reports"),
])
def test_each_servers_sign_in_page_says_what_it_is_for(factory, purpose):
    with Flow(factory=factory) as flow:
        login_url = flow.start(flow.register().json()["client_id"])
        page = flow.http.get(urlsplit(login_url).path + "?" + urlsplit(login_url).query)
        assert f"wants to {purpose} as you." in page.text
