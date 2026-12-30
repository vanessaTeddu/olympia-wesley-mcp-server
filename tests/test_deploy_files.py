"""The deployment files agree with each other: what the Dockerfile copies reaches the build, and each environment's
settings file has what compose needs, with ports that do not clash."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENV_FILES = sorted((ROOT / "deploy").glob("*.env"))
REQUIRED = ("PORTAL_ENV", "PORTAL_BASE_URL", "MCP_PUBLIC_URL", "HOST_PORT",
            "REPORTS_PUBLIC_URL", "REPORTS_HOST_PORT", "IRIS_INTERNAL_URL", "IRIS_NETWORK", "IRIS_CLIENT_ID",
            "CONNECT_PUBLIC_URL", "CONNECT_HOST_PORT", "IRIS_PUBLIC_URL", "IRIS_CONNECT_CLIENT_ID")


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_everything_the_dockerfile_copies_is_let_through_by_dockerignore():
    # .dockerignore starts with `*`, so each COPY source must be whitelisted or the image build fails.
    allowed = {line[1:].rstrip("/") for line in (ROOT / ".dockerignore").read_text().splitlines() if line.startswith("!")}
    sources = re.findall(r"^COPY\s+(\S+)\s+\S+\s*$", (ROOT / "Dockerfile").read_text(), flags=re.MULTILINE)
    assert sources
    for source in sources:
        assert (ROOT / source).exists(), f"the Dockerfile copies {source}, which does not exist"
        assert source.rstrip("/") in allowed or f"{source.rstrip('/')}/**/*.py" in allowed or source == "requirements.txt", \
            f"{source} is copied by the Dockerfile but .dockerignore does not let it through"


def test_every_copied_folder_lets_its_python_files_through():
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    for folder in ("bundle_mcp", "bundle_app", "bundles", "client", "portal", "reports_mcp", "portal_mcp"):
        assert f"!{folder}/**/*.py" in ignore, f"{folder} python files are not let through by .dockerignore"


@pytest.mark.parametrize("path", ENV_FILES, ids=lambda p: p.stem)
def test_each_settings_file_has_every_variable_compose_needs(path):
    assert set(REQUIRED) <= set(read_env(path)), f"{path.name} is missing {set(REQUIRED) - set(read_env(path))}"


def test_each_environment_has_its_own_ports_and_addresses():
    envs = [read_env(path) for path in ENV_FILES]
    ports = [value for env in envs for value in (env["HOST_PORT"], env["REPORTS_HOST_PORT"], env["CONNECT_HOST_PORT"])]
    assert len(ports) == len(set(ports)), "two servers share a host port"
    addresses = [env[key].rstrip("/") for env in envs for key in ("MCP_PUBLIC_URL", "REPORTS_PUBLIC_URL", "CONNECT_PUBLIC_URL")]
    assert len(addresses) == len(set(addresses)), "two servers share a public address"


@pytest.mark.parametrize("path", ENV_FILES, ids=lambda p: p.stem)
def test_sign_in_return_addresses_match_each_server(path):
    env = read_env(path)
    for key, connection in (("MCP_EXTRA_REDIRECTS", "bundles"), ("REPORTS_EXTRA_REDIRECTS", "reports")):
        for address in filter(None, env.get(key, "").split(",")):
            assert f"/oauth/clients/mcp:{connection}-" in address, f"{key} in {path.name} is for the wrong server"


def test_only_production_uses_the_production_iris():
    # A server trusts the tokens of one IRIS, so a test portal must never be paired with production IRIS or the reverse.
    for path in ENV_FILES:
        env = read_env(path)
        production = env["PORTAL_ENV"] == "production"
        assert (env["IRIS_INTERNAL_URL"] == "http://iris-net-1:8000") is production, path.name
        assert (env["IRIS_NETWORK"] == "iris_default") is production, path.name
        assert (env["IRIS_PUBLIC_URL"] == "https://olympia-wesley.ai") is production, path.name
        assert env["IRIS_CONNECT_CLIENT_ID"] == f"portal-connect-{env['PORTAL_ENV']}"


def test_the_iris_secret_is_kept_out_of_the_settings_files_and_out_of_git():
    assert not any(key.endswith("_SECRET") for path in ENV_FILES for key in read_env(path))
    assert "/deploy/*.secrets" in (ROOT / ".gitignore").read_text().splitlines()


def test_the_server_for_chat_publishes_no_port_and_the_one_for_claude_only_to_this_machine():
    compose = (ROOT / "deploy" / "compose.portal.yaml").read_text()
    chat, connect = compose.split("  connect:\n    profiles: [connect]\n")
    assert "ports:" not in chat and "MCP_AUTH" not in chat and "external: true" in connect
    assert re.findall(r"ports:\n\s+- \"([\d.]+):", connect) == ["127.0.0.1"] and "MCP_AUTH: oauth" in connect


def test_the_portal_servers_cannot_take_the_memory_of_iris_and_never_download_their_image():
    compose = (ROOT / "deploy" / "compose.portal.yaml").read_text()
    chat, connect = compose.split("  connect:\n    profiles: [connect]\n")
    assert "mem_limit:" in chat and "mem_limit:" in connect
    assert "pull_policy: never" in connect


def test_the_local_iris_does_not_copy_this_checkouts_data():
    ignored = (ROOT / "dev" / "full-stack" / "iris.Dockerfile.dockerignore").read_text().splitlines()
    assert {"app/backend/data", "**/.env"} <= set(ignored)
