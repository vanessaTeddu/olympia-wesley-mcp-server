import asyncio
import re

import httpx
import pytest

from bundle_mcp.instructions import MAX_LENGTH, server_instructions
from bundle_mcp.server import create_server
from portal.client import PortalClient, PortalSettings

ENVIRONMENTS = ("development", "staging", "production")


def make_server(environment: str = "development", public_url: str | None = None):
    http = httpx.AsyncClient(base_url="https://portal.test", transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    client = PortalClient(PortalSettings(base_url="https://portal.test", environment=environment), http=http)
    return create_server(client, environment, public_url=public_url)


def test_every_tool_is_named_in_the_instructions():
    # A new tool must be added to the instructions, and a renamed or removed one taken out.
    server = make_server()
    tools = {tool.name for tool in asyncio.run(server.list_tools())}
    named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", server.instructions)) - {"next_offset"}
    assert tools - named == set(), "tools missing from the instructions"
    assert named - tools == set(), "the instructions name tools that do not exist"


def test_instructions_tell_the_model_to_ask_before_applying_commission_rules():
    text = " ".join(make_server().instructions.split())
    assert "call get_commission_rules" in text
    assert "apply as saved, change for this run only, or change and save" in text
    assert "only after a yes" in text


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("oauth", [True, False])
def test_instructions_stay_short_enough_for_every_client(environment, oauth):
    assert len(server_instructions(environment, oauth)) <= MAX_LENGTH


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_instructions_name_the_environment(environment):
    text = server_instructions(environment, oauth=True)
    assert f"the {environment.upper()} portal" in text
    assert ("Bundles created here are real products" in text) == (environment == "production")
    assert ("a test environment" in text) == (environment != "production")


def test_sign_in_advice_follows_the_sign_in_mode():
    assert "reconnect the connector" in make_server(public_url="https://mcp.example.com").instructions
    token_mode = make_server().instructions
    assert "log in to the portal again" in token_mode and "reconnect" not in token_mode


def test_the_approval_rule_is_stated():
    text = server_instructions("staging", oauth=True)
    assert "confirm_bundle only after the user explicitly approves that exact version" in text
    assert "Never ask for a password or token in the chat" in text
