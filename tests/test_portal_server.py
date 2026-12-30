"""The Olympia Portal server for IRIS Chat: who gets in, which tools each person gets, and whose portal session is used.

Requests go through the real HTTP app, so the token check, the tool rules and the token exchange run as they do live.
IRIS is a small stand-in; the portal is FakePortal with the exchange endpoint added.
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import parse_qs

import httpx
import pytest
from starlette.testclient import TestClient

from fake_portal import OTHER_TOKEN, TOKEN, FakePortal
from portal.client import PortalClient, PortalSettings
from portal_mcp import iris as iris_module
from portal_mcp import server as server_module
from portal_mcp.access import BUNDLES, BUNDLES_CREATE, COMMISSION, REPORTS, TOOL_GROUPS, TOOL_NEEDS
from portal_mcp.instructions import instructions_for
from portal_mcp.iris import IrisSettings, send_tool_groups
from portal_mcp.server import create_server

SETTINGS = IrisSettings("http://iris", "portal-mcp-staging", "s3cret", "portal-staging")
LOOK_UP = {"get_bundle_options", "resolve_products", "list_products", "list_bundles", "get_bundle"}
CREATE = LOOK_UP | {"create_bundle_draft", "get_bundle_draft", "update_bundle_draft", "confirm_bundle"}
SPEC = {"title": "ZZ TEST kit", "category_id": 15, "compounding_type": "503A", "components": [{"product_id": 1661, "quantity": 2}]}


class FakeIris:
    def __init__(self):
        # IRIS token -> (user id, tool groups, the app it was issued to)
        self.people = {
            "ann": ["1", [BUNDLES, BUNDLES_CREATE], "open-webui"],
            "bob": ["2", [REPORTS, COMMISSION], "open-webui"],
            "sal": ["3", [], "open-webui"],
            "elsewhere": ["1", [BUNDLES, REPORTS], "other-app"],
        }
        self.checks, self.exchanges, self.refuse, self.down = 0, [], None, False

    def handle(self, request):
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if request.url.path == "/api/oidc/userinfo":
            self.checks += 1
            person = self.people.get(request.headers["authorization"].removeprefix("Bearer "))
            if person is None:
                return httpx.Response(401, json={"error": "invalid_token"})
            body = {"sub": person[0], "external_mcp_tools": person[1], "client_id": person[2]}
            return httpx.Response(200, json={k: v for k, v in body.items() if v is not None})
        assert request.url.path == "/api/oidc/token"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.exchanges.append((form, request.headers["authorization"]))
        if self.refuse:
            return httpx.Response(self.refuse, json={"error": {400: "invalid_grant", 401: "invalid_client"}.get(self.refuse, "")})
        return httpx.Response(200, json={"access_token": f"pass-{self.people[form['subject_token']][0]}", "expires_in": 60})


class LinkedPortal(FakePortal):
    """FakePortal, plus POST /mcp/auth/exchange. Its answers can be changed to test expiry and refusals."""

    def __init__(self):
        super().__init__()
        self.links = {"pass-1": TOKEN, "pass-2": OTHER_TOKEN}
        self.expires_in = 900
        self.bad_answer = None

    def handle(self, request):
        if request.url.path != "/mcp/auth/exchange" or self.down:
            return super().handle(request)
        self.requests.append(request)
        if self.bad_answer is not None:
            return httpx.Response(200, json=self.bad_answer)
        token = self.links.get(json.loads(request.content)["pass"])
        if token is None:
            return httpx.Response(403, json={"error": {"code": "not_linked", "message": "No portal account"}})
        return httpx.Response(200, json={"access_token": token, "expires_in": self.expires_in, "user": {"id": 7}})


class Chat:
    """Speaks MCP over HTTP the way IRIS Chat does: every request carries the person's IRIS token."""

    def __init__(self, http, iris, portal):
        self.http, self.iris, self.portal = http, iris, portal

    def send(self, who, method, params=None):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
        if who:
            headers["Authorization"] = f"Bearer {who}"
        return self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def tools(self, who):
        return {tool["name"] for tool in self.send(who, "tools/list").json()["result"]["tools"]}

    def call(self, who, tool, args=None):
        return self.send(who, "tools/call", {"name": tool, "arguments": args or {}}).json()

    def initialize(self, who):
        return self.send(who, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
        }).json()["result"]

    def portal_tokens(self, path):
        return [r.headers["Authorization"].removeprefix("Bearer ") for r in self.portal.requests if r.url.path == path]


@contextmanager
def running():
    iris, portal = FakeIris(), LinkedPortal()
    client = PortalClient(
        PortalSettings(base_url="https://portal.test", environment="staging"),
        http=httpx.AsyncClient(base_url="https://portal.test", transport=portal.transport()),
    )
    iris_http = httpx.AsyncClient(base_url="http://iris", transport=httpx.MockTransport(iris.handle))
    app = create_server(client, "staging", SETTINGS, iris_http).streamable_http_app(stateless_http=True, json_response=True)
    with TestClient(app, base_url="http://127.0.0.1:8000") as http:
        yield Chat(http, iris, portal)


@pytest.fixture
def chat():
    with running() as chat:
        yield chat


def text(answer):
    return answer["result"]["content"][0]["text"]


# -- who gets in


@pytest.mark.parametrize("who", [None, "nobody", "elsewhere"])
def test_only_a_token_iris_issued_to_chat_gets_in(chat, who):
    assert chat.send(who, "tools/list").status_code == 401


def test_an_iris_that_does_not_name_the_app_is_refused(chat):
    chat.iris.people["ann"][2] = None
    assert chat.send("ann", "tools/list").status_code == 401


def test_nobody_gets_in_while_iris_is_down_and_the_refusal_is_not_remembered(chat):
    chat.iris.down = True
    answer = chat.send("ann", "tools/list")
    # Not a 401: that would tell the app to drop a sign-in that still works.
    assert answer.status_code == 503 and answer.headers["retry-after"] and answer.json()["error"] == "temporarily_unavailable"
    assert chat.send(None, "tools/list").status_code == 401
    chat.iris.down = False
    assert chat.send("ann", "tools/list").status_code == 200


# -- which tools


def test_each_person_sees_only_their_tools(chat):
    assert chat.tools("ann") == CREATE
    assert chat.tools("bob") == {
        "list_resellers", "get_commission_report", "get_commission_rules", "propose_commission_rules", "calculate_commission",
    }
    assert chat.tools("sal") == set()


def test_looking_up_bundles_does_not_allow_creating_them(chat):
    chat.iris.people["ann"][1] = [BUNDLES]
    assert chat.tools("ann") == LOOK_UP
    assert "error" in chat.call("ann", "create_bundle_draft", {"bundle": SPEC})


@pytest.mark.parametrize(("who", "tool"), [("ann", "list_resellers"), ("bob", "confirm_bundle"), ("sal", "list_products"), ("ann", "nope"), ("ann", None)])
def test_a_tool_that_is_not_theirs_is_refused_before_anything_happens(chat, who, tool):
    assert chat.call(who, tool)["error"]["message"] == f"Unknown tool: {tool}"
    assert chat.portal.requests == [] and chat.iris.exchanges == []


def test_every_tool_has_a_rule_and_every_rule_a_tool(chat):
    chat.iris.people["all"] = ["9", sorted(set().union(*TOOL_NEEDS.values())), "open-webui"]
    assert chat.tools("all") == set(TOOL_NEEDS)


def test_removing_a_tool_group_takes_effect_within_a_minute(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(iris_module.IrisVerifier.__init__, "__defaults__", (lambda: now[0],))
    with running() as chat:
        assert chat.tools("bob")
        chat.iris.people["bob"][1] = []
        now[0] += 59
        assert chat.tools("bob") and chat.iris.checks == 1
        now[0] += 2
        assert chat.tools("bob") == set()


def test_a_group_this_server_does_not_have_opens_nothing(chat):
    chat.iris.people["sal"][1] = ["orders"]  # another portal server's
    assert chat.tools("sal") == set()


def test_an_iris_that_does_not_send_tool_groups_is_refused(chat):
    chat.iris.people["ann"][1] = None  # an IRIS from before external_mcp_tools
    assert chat.send("ann", "tools/list").status_code == 401


# -- telling IRIS which groups there are


def test_every_group_a_tool_needs_is_offered_and_every_group_opens_a_tool():
    assert {group["id"] for group in TOOL_GROUPS} == set().union(*TOOL_NEEDS.values())


def test_the_groups_are_sent_until_iris_takes_them():
    answers = [None, 502, 404, 401, 502, 200]
    sent, waits = [], []

    def iris(request):
        sent.append(request)
        answer = answers[len(sent) - 1]
        if answer is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(answer, json={})

    http = httpx.Client(base_url="http://iris", transport=httpx.MockTransport(iris))
    send_tool_groups(SETTINGS, TOOL_GROUPS, http, waits.append)
    assert len(sent) == 6 and waits == [5, 15, 60, 300, 300]
    assert (sent[-1].method, sent[-1].url.path) == ("POST", "/api/oidc/tool-groups")
    assert sent[-1].headers["authorization"] == httpx.BasicAuth("portal-mcp-staging", "s3cret")._auth_header
    assert json.loads(sent[-1].content) == TOOL_GROUPS


def test_starting_the_server_sends_the_groups_without_waiting_for_iris(monkeypatch):
    for name, value in {
        "PORTAL_ENV": "staging", "PORTAL_BASE_URL": "https://portal.test", "IRIS_INTERNAL_URL": "http://iris",
        "IRIS_CLIENT_ID": "portal-mcp-staging", "IRIS_CLIENT_SECRET": "s3cret", "MCP_AUTH": "token",
    }.items():
        monkeypatch.setenv(name, value)
    sending, served = threading.Event(), threading.Event()
    got = []

    def slow_iris(settings, groups):
        got.append((settings.client_id, groups))
        sending.set()
        served.wait(5)

    monkeypatch.setattr(server_module, "send_tool_groups", slow_iris)
    monkeypatch.setattr(server_module, "serve", lambda *_: served.set())
    server_module.main()
    assert served.is_set() and sending.wait(5) and got == [("portal-mcp-staging", TOOL_GROUPS)]


def test_there_are_no_prompts_or_resources_to_get_around_the_rules(chat):
    for method, key in (("prompts/list", "prompts"), ("resources/list", "resources"), ("resources/templates/list", "resourceTemplates")):
        assert chat.send("sal", method).json()["result"][key] == []


# -- what the model is told


def test_instructions_cover_only_the_persons_tools(chat):
    ann, bob = chat.initialize("ann")["instructions"], chat.initialize("bob")["instructions"]
    assert "confirm_bundle" in ann and "commission" not in ann.lower()
    assert "calculate_commission" in bob and "bundle" not in bob.lower()
    assert "STAGING" in ann
    assert "instructions" not in chat.initialize("sal")


@pytest.mark.parametrize("held", [{BUNDLES}, {BUNDLES_CREATE}, {REPORTS}, {COMMISSION}, {BUNDLES, REPORTS}])
def test_instructions_never_name_a_tool_the_person_lacks(held):
    told = instructions_for("staging", held)
    for tool, needs in TOOL_NEEDS.items():
        if needs.isdisjoint(held):
            assert f"{tool} " not in told and f"{tool}," not in told and f"{tool};" not in told, tool


# -- whose portal session


def test_the_portal_gets_its_own_token_and_never_the_iris_one(chat):
    assert chat.call("bob", "list_resellers")["result"]["isError"] is False
    form, authorization = chat.iris.exchanges[0]
    assert form == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange", "subject_token": "bob",
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "requested_token_type": "urn:ietf:params:oauth:token-type:jwt", "audience": "portal-staging",
    }
    assert authorization == httpx.BasicAuth("portal-mcp-staging", "s3cret")._auth_header
    assert chat.portal_tokens("/mcp/resellers") == [OTHER_TOKEN]
    assert all(r.headers.get("Authorization") != "Bearer bob" for r in chat.portal.requests)


def test_calls_at_the_same_time_each_use_their_own_persons_session(chat):
    jobs = [("ann", "get_bundle_options"), ("bob", "list_resellers")] * 15
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda job: chat.call(*job), jobs))
    assert all(a["result"]["isError"] is False for a in answers)
    assert chat.portal_tokens("/mcp/product-options") == [TOKEN] * 15
    assert chat.portal_tokens("/mcp/resellers") == [OTHER_TOKEN] * 15
    assert len(chat.iris.exchanges) == 2  # one each, then reused


def test_a_short_session_is_renewed(chat):
    chat.portal.expires_in = 60  # already within the renewal margin
    chat.call("bob", "list_resellers")
    chat.call("bob", "list_resellers")
    assert len(chat.iris.exchanges) == 2


def test_a_session_the_portal_ended_is_replaced_on_the_next_call(chat):
    chat.call("bob", "list_resellers")
    chat.portal.revoked.add(OTHER_TOKEN)
    ended = chat.call("bob", "list_resellers")
    assert ended["result"]["isError"] and "Try once more" in text(ended)
    chat.portal.revoked.clear()
    assert chat.call("bob", "list_resellers")["result"]["isError"] is False
    assert len(chat.iris.exchanges) == 2


def test_a_draft_survives_a_new_portal_token_and_stays_private(chat):
    chat.portal.expires_in = 60  # a new exchange on every call
    draft = chat.call("ann", "create_bundle_draft", {"bundle": SPEC})["result"]["structuredContent"]
    chat.portal.links["pass-1"] = OTHER_TOKEN  # the same person, now with a different portal token
    args = {"draft_id": draft["draft_id"], "version": draft["version"]}

    chat.iris.people["bob"][1] = [BUNDLES_CREATE]
    assert "Draft not found" in text(chat.call("bob", "get_bundle_draft", {"draft_id": draft["draft_id"]}))
    assert "Draft not found" in text(chat.call("bob", "confirm_bundle", args))

    created = chat.call("ann", "confirm_bundle", args)["result"]
    assert created["isError"] is False and created["structuredContent"]["status"] == "CREATED"
    assert len(chat.portal.created) == 1


# -- when something is refused


def test_someone_without_a_linked_account_is_told_what_to_do(chat):
    chat.portal.links.clear()
    answer = chat.call("bob", "list_resellers")
    assert answer["result"]["isError"] and "not linked to a staging portal account" in text(answer)


@pytest.mark.parametrize(("status", "words"), [(400, "sign in again"), (401, "Ask an IRIS administrator"), (503, "Try again later")])
def test_an_iris_refusal_is_explained(chat, status, words):
    chat.iris.refuse = status
    answer = chat.call("bob", "list_resellers")
    assert answer["result"]["isError"] and words in text(answer)
    assert chat.portal.requests == []


def test_a_sign_in_that_ended_since_the_last_check_is_not_accepted_again(chat):
    assert chat.tools("bob")  # IRIS's answer is now remembered
    del chat.iris.people["bob"]
    chat.iris.refuse = 400
    assert "sign in again" in text(chat.call("bob", "list_resellers"))
    assert chat.send("bob", "tools/list").status_code == 401


def test_an_unusable_portal_answer_is_refused_without_repeating_it(chat):
    chat.portal.bad_answer = {"access_token": ["leaked-value"]}
    answer = chat.call("bob", "list_resellers")
    assert answer["result"]["isError"] and "leaked-value" not in json.dumps(answer)


# -- secrets and settings


def test_tokens_and_the_secret_stay_out_of_the_logs(chat, caplog):
    caplog.set_level("DEBUG", logger="portal_mcp")
    seen = []
    import mcp_common
    handler = type("H", (mcp_common.logging.Handler,), {"emit": lambda self, record: seen.append(record.getMessage())})()
    mcp_common.traffic_log.addHandler(handler)
    mcp_common.traffic_log.setLevel("INFO")
    try:
        chat.iris.people["iris-token-xyz"] = chat.iris.people.pop("bob")
        chat.call("iris-token-xyz", "list_resellers")
        chat.call("iris-token-xyz", "confirm_bundle")
    finally:
        mcp_common.traffic_log.removeHandler(handler)
    logged = "\n".join(seen) + caplog.text
    assert "list_resellers" in logged and "Refused tool 'confirm_bundle' for IRIS user 2" in logged
    for secret in ("iris-token-xyz", "pass-2", OTHER_TOKEN, "s3cret"):
        assert secret not in logged
    assert "s3cret" not in repr(SETTINGS)


ENV = {"IRIS_INTERNAL_URL": "http://iris-net-1:8000", "IRIS_CLIENT_ID": "portal-mcp", "IRIS_CLIENT_SECRET": "x"}


def test_settings_name_the_portal_the_pass_is_for():
    settings = IrisSettings.from_env("production", ENV)
    assert (settings.audience, settings.chat_client_id) == ("portal-production", "open-webui")


@pytest.mark.parametrize("change", [
    {"IRIS_CLIENT_SECRET": ""}, {"IRIS_CLIENT_ID": " "}, {"IRIS_INTERNAL_URL": ""},
    {"IRIS_INTERNAL_URL": "http://iris.example.com"}, {"IRIS_INTERNAL_URL": "https://iris.example.com/api"}, {"IRIS_INTERNAL_URL": "iris-net-1:8000"},
])
def test_unsafe_or_missing_settings_stop_the_server(change):
    with pytest.raises(SystemExit):
        IrisSettings.from_env("staging", {**ENV, **change})
