"""The reports server: which tools it has, and what it tells the model."""

import asyncio
import re

import httpx
import pytest

from bundle_mcp.server import create_server as create_bundle_server
from portal.client import PortalClient, PortalSettings
from reports_mcp.instructions import MAX_LENGTH, server_instructions
from reports_mcp.server import create_server

ENVIRONMENTS = ("development", "staging", "production")
REPORT_TOOLS = {
    "list_resellers", "get_commission_report", "get_commission_rules", "propose_commission_rules", "calculate_commission",
}


def make_server(factory=create_server, environment: str = "development", public_url: str | None = None):
    http = httpx.AsyncClient(base_url="https://portal.test", transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = PortalClient(PortalSettings(base_url="https://portal.test", environment=environment), http=http)
    return factory(client, environment, public_url=public_url)


def tool_names(server) -> set[str]:
    return {tool.name for tool in asyncio.run(server.list_tools())}


def test_the_reports_server_lists_exactly_the_five_report_tools():
    tools = asyncio.run(make_server().list_tools())
    assert {tool.name for tool in tools} == REPORT_TOOLS
    assert all(tool.output_schema is not None for tool in tools)
    # The context argument is injected by the server, never asked of the model.
    assert all("ctx" not in tool.input_schema.get("properties", {}) for tool in tools)


def test_neither_server_lists_the_others_tools():
    bundle_tools = tool_names(make_server(create_bundle_server))
    report_tools = tool_names(make_server())
    assert bundle_tools and report_tools
    assert bundle_tools & report_tools == set()
    assert REPORT_TOOLS.isdisjoint(bundle_tools)


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_the_server_is_named_for_its_environment(environment):
    assert make_server(environment=environment).name == f"Reports ({environment})"


def test_every_report_tool_is_named_in_the_instructions():
    server = make_server()
    named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", server.instructions))
    assert REPORT_TOOLS - named == set(), "tools missing from the instructions"
    assert named - REPORT_TOOLS == set(), "the instructions name tools that do not exist"


def test_the_instructions_tell_the_model_to_ask_before_applying_commission_rules():
    text = " ".join(make_server().instructions.split())
    assert "call get_commission_rules" in text
    assert "apply as saved, change for this run only, or change and save" in text
    assert "only after a yes" in text
    assert "Never guess a rate" in text


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("oauth", [True, False])
def test_the_instructions_stay_short_enough_for_every_client(environment, oauth):
    assert len(server_instructions(environment, oauth)) <= MAX_LENGTH


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_the_instructions_name_the_environment(environment):
    text = server_instructions(environment, oauth=True)
    assert f"the {environment.upper()} portal" in text
    assert ("Reports here use real data" in text) == (environment == "production")
    assert ("a test environment" in text) == (environment != "production")


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_the_instructions_tell_the_model_to_report_promo(environment):
    text = server_instructions(environment, oauth=True)
    assert "promo total" in text and "total after promo" in text and "estimated" in text
    assert "does not deduct promo codes" in text  # commission still ignores promos


def test_the_instructions_do_not_mention_bundles():
    assert "bundle" not in server_instructions("development", oauth=True).lower()


def test_sign_in_advice_follows_the_sign_in_mode():
    assert "reconnect the connector" in make_server(public_url="https://mcp.example.com").instructions
    token_mode = make_server().instructions
    assert "log in to the portal again" in token_mode and "reconnect" not in token_mode


def test_the_instructions_never_ask_for_a_password_or_token():
    assert "Never ask for a password or token in the chat" in server_instructions("staging", oauth=True)
