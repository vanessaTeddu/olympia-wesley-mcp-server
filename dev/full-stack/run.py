"""Run IRIS, IRIS Chat and the Olympia Portal server together on this machine, from the checkouts beside this one.

    .venv/bin/python dev/full-stack/run.py up                start everything (the first time takes a while)
    .venv/bin/python dev/full-stack/run.py portal-settings   what the development portal needs to trust this IRIS
    .venv/bin/python dev/full-stack/run.py check             sign in as each test person and try the tools
    .venv/bin/python dev/full-stack/run.py portal-error      sign in as one person and show the portal's own answer
    .venv/bin/python dev/full-stack/run.py down              stop, keeping users and chats

Needs Docker Desktop and Ollama running, and the IRIS and iris-chat checkouts beside this repository. `up` creates the
test people in the local IRIS, all with one password you choose, and registers Chat and the Olympia Portal server there.
The portal is the development one (PORTAL_BASE_URL to change it): a bundle confirmed here is really created there.
"""

import argparse
import base64
import getpass
import hashlib
import html
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from portal_mcp.access import TOOL_GROUPS  # noqa: E402

PROJECTS = HERE.parents[2]
ENV_FILE = HERE / ".env"  # secrets for this machine only, not committed
IRIS = os.environ.get("LOCAL_IRIS_URL", "http://localhost:3000")
MCP_URL = os.environ.get("LOCAL_MCP_URL", "http://localhost:8795/mcp")
CHAT = "http://localhost:3080"
CONNECT = "http://localhost:8796"
CALLBACK = f"{CHAT}/oauth/oidc/login/callback"
MODEL = "iris-local"

SETUP = "3"  # raise it when set_up_iris adds something, so it runs again on an IRIS set up before
ADMIN = "admin@example.com"
# Everyone else -> their IRIS add-ons, each with its limit (None: no limit).
PEOPLE = {
    "bundles@example.com": {
        "chat": None, "portal_apps": None, "external_mcp_tools": {"tool_groups": ["bundles", "bundles_create"]},
    },
    "reports@example.com": {"chat": None, "portal_apps": None, "external_mcp_tools": {"tool_groups": ["reports"]}},
    "nobody@example.com": {"chat": None},
}


def read_env() -> dict[str, str]:
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    return dict(line.split("=", 1) for line in lines if "=" in line)


def write_env(values: dict[str, str]) -> None:
    with os.fdopen(os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.writelines(f"{name}={value}\n" for name, value in values.items())


def compose(*args: str) -> None:
    command = ["docker", "compose", "--env-file", str(ENV_FILE), "-f", str(HERE / "compose.yaml"), *args]
    if subprocess.run(command).returncode != 0:
        raise SystemExit("Docker stopped with the error above.")


def api(method: str, path: str, token: str = "", **kwargs) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.request(method, IRIS + path, headers=headers, timeout=60, **kwargs)


def ok(answer: httpx.Response) -> dict:
    if answer.status_code != 200:
        raise SystemExit(f"IRIS answered HTTP {answer.status_code} to {answer.request.url.path}: {answer.text[:300]}")
    return answer.json()


def sign_in(email: str, password: str) -> str:
    return ok(api("POST", "/api/auth/login", json={"email": email, "password": password}))["token"]


def ask_password(new: bool) -> str:
    password = getpass.getpass("Choose a password for the local test people (8 or more characters): " if new else "Password of the local test people: ")
    if new and (len(password) < 8 or getpass.getpass("Again: ") != password):
        raise SystemExit("The passwords differ, or are shorter than 8 characters. Nothing was created.")
    return password


def set_up_iris(env: dict[str, str]) -> None:
    """The test people and the three registered apps. Safe to run again: only what is missing is added."""
    new = ok(api("GET", "/api/auth/needs_bootstrap"))["needs_bootstrap"]
    if not new and env.get("IRIS_READY") == SETUP:
        return
    password = ask_password(new)
    if new:  # IRIS makes its first user an administrator
        ok(api("POST", "/api/auth/signup", json={"email": ADMIN, "password": password, "name": "Local admin"}))
    admin = sign_in(ADMIN, password)
    existing = {user["email"] for user in ok(api("GET", "/api/admin/users", admin))}
    for email in PEOPLE.keys() - existing:
        name = f"Local {email.split('@')[0]}"
        ok(api("POST", "/api/auth/signup", admin, json={"email": email, "password": password, "name": name, "role": "viewer"}))

    settings = "/api/developer/iris-chat"
    registered = {client["client_id"] for client in ok(api("GET", settings, admin))["clients"]}
    for variable, client_id, body in (
        ("IRIS_CLIENT_SECRET", "open-webui", {
            "name": "IRIS Chat (local)", "redirect_uris": [CALLBACK, f"{CHAT}/oauth/oidc/callback"], "post_logout_uris": [CHAT],
        }),
        ("PORTAL_CLIENT_SECRET", "portal-mcp-development", {
            "name": "Olympia Portal (development)", "exchange_audience": "portal-development",
        }),
        ("CONNECT_CLIENT_SECRET", "portal-connect-development", {
            "name": "Claude and ChatGPT (development portal)", "redirect_uris": [f"{CONNECT}/iris/callback"],
            "required_capability": "portal_apps",
        }),
    ):
        path = f"{settings}/clients/{client_id}/rotate" if client_id in registered else f"{settings}/clients"
        env[variable] = ok(api("POST", path, admin, json={"client_id": client_id, **body}))["client_secret"]
    # The server sends these itself when it starts. It has not started yet, and IRIS refuses a group it has not heard of.
    ok(api("POST", "/api/oidc/tool-groups", json=TOOL_GROUPS, auth=("portal-mcp-development", env["PORTAL_CLIENT_SECRET"])))
    for user in ok(api("GET", "/api/admin/users", admin)):
        for capability, scope in PEOPLE.get(user["email"], {}).items():
            grant = {"capability": capability, "scope": scope, "note": "local test"}
            ok(api("PUT", f"/api/admin/users/{user['id']}/grants", admin, json=grant))
    env["IRIS_READY"] = SETUP
    write_env(env)


def up() -> None:
    for name in ("IRIS", "iris-chat"):
        if not (PROJECTS / name).is_dir():
            raise SystemExit(f"Missing {PROJECTS / name}: check it out beside this repository.")
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        raise SystemExit("Docker is not running. Start Docker Desktop, then try again.")
    if subprocess.run(["ollama", "create", MODEL, "-f", str(HERE / "Modelfile")]).returncode != 0:
        raise SystemExit("Ollama could not set up the model. Start the Ollama app, then try again.")
    env = read_env()
    env |= {"IRIS_URL": IRIS, "CHAT_URL": CHAT, "IRIS_INTERNAL_URL": "http://localhost:8000"}  # read by iris-chat's compose.yaml
    env.setdefault("WEBUI_SECRET_KEY", secrets.token_urlsafe(48))
    for name in ("IRIS_CLIENT_SECRET", "PORTAL_CLIENT_SECRET", "CONNECT_CLIENT_SECRET"):
        env.setdefault(name, "not-registered-yet")
    write_env(env)
    compose("up", "-d", "--build", "--wait", "iris", "frontend")
    set_up_iris(env)
    compose("up", "-d", "--build", "--wait")
    print(f"\nIRIS       {IRIS}\nIRIS Chat  {CHAT}\nPeople     {ADMIN}, {', '.join(PEOPLE)}")
    print(f"To try Claude Code: claude mcp add --transport http portal-local {CONNECT}/mcp, then /mcp and Authenticate.")
    print("Next: run this with portal-settings, then check.")


def portal_settings() -> None:
    """Public values only: IRIS's address, and the key that checks its signatures."""
    issuer = ok(api("GET", "/api/oidc/.well-known/openid-configuration"))["issuer"]
    keys = {
        key["kid"]: jwt.PyJWK(key).key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
        for key in ok(api("GET", "/api/oidc/jwks"))["keys"]
    }
    print("Development portals only. Add these two to constants_vault, encrypted:\n")
    print(f"IRIS_ISSUER\n{issuer}\n\nIRIS_PASS_PUBLIC_KEYS\n{json.dumps(keys)}")


def chat_token(email: str, password: str, client_secret: str) -> str:
    """What Chat holds after this person signs in: their own IRIS access token."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {
        "client_id": "open-webui", "redirect_uri": CALLBACK, "response_type": "code", "scope": "openid email profile",
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    answer = ok(api("POST", "/api/oidc/authorize/approve", sign_in(email, password), json={"params": params}))
    code = parse_qs(urlsplit(answer["redirect"]).query)["code"][0]
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK, "code_verifier": verifier}
    return ok(api("POST", "/api/oidc/token", data=form | {"client_id": "open-webui", "client_secret": client_secret}))["access_token"]


def mcp(token: str, method: str, params: dict | None = None) -> dict:
    headers = {
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18", "Authorization": f"Bearer {token}",
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    answer = httpx.post(MCP_URL, headers=headers, json=body, timeout=130)
    if answer.status_code != 200:
        raise SystemExit(f"The Olympia Portal server answered HTTP {answer.status_code}.")
    return answer.json()


def check() -> bool:
    """Everything except Chat's own screen. Read-only."""
    password, secret = ask_password(new=False), read_env()["IRIS_CLIENT_SECRET"]
    good = True
    for email, count, tool in (
        (ADMIN, 14, None), ("bundles@example.com", 9, "get_bundle_options"), ("reports@example.com", 2, "list_resellers"),
        ("nobody@example.com", 0, None),
    ):
        token = chat_token(email, password, secret)
        seen = len(mcp(token, "tools/list")["result"]["tools"])
        good &= seen == count
        print(f"{'PASS' if seen == count else 'FAIL'}  {email} sees {seen} portal tools (expected {count})")
        if tool:
            answer = mcp(token, "tools/call", {"name": tool, "arguments": {}})
            result = answer.get("result", {})
            text = result["content"][0]["text"] if result.get("content") else str(answer.get("error"))
            worked = bool(result) and not result.get("isError")
            good &= worked
            print(f"{'PASS' if worked else 'FAIL'}  {email} uses {tool}" + ("" if worked else f"\n      {text[:300]}"))
    if not good:
        print("\nNot linked yet? Link each person at /iris-accounts on the portal, then run this again.")
    return good


def portal_error() -> None:
    """The portal's full answer to a real pass, which the Olympia Portal server keeps from people in Chat."""
    email = input(f"Whose sign-in? [{ADMIN}] ").strip() or ADMIN
    password, env = ask_password(new=False), read_env()
    portal = env.get("PORTAL_BASE_URL") or os.environ.get("PORTAL_BASE_URL", "https://vt.olympia-development.com")
    iris_pass = ok(api("POST", "/api/oidc/token", data={
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange", "audience": "portal-development",
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "subject_token": chat_token(email, password, env["IRIS_CLIENT_SECRET"]),
        "client_id": "portal-mcp-development", "client_secret": env["PORTAL_CLIENT_SECRET"],
    }))["access_token"]
    answer = httpx.post(f"{portal}/mcp/auth/exchange", json={"pass": iris_pass}, timeout=60)
    print(f"\nThe portal answered HTTP {answer.status_code}.")
    if answer.status_code == 200:
        print("The sign-in works: it started a session (not shown).")
        return
    text = re.sub(r"(?is)<(style|script|head)\b.*?</\1>|<[^>]+>", " ", answer.text).replace(iris_pass, "[pass]")
    print(re.sub(r"\s*\n\s*", "\n", html.unescape(text)).strip()[:4000] or "It sent no text: the cause is only in the portal's log.")


def main() -> int:
    parser = argparse.ArgumentParser(description="IRIS, IRIS Chat and the Olympia Portal server on this machine.")
    parser.add_argument("command", choices=["up", "portal-settings", "check", "portal-error", "down"])
    command = parser.parse_args().command
    try:
        if command == "check":
            return 0 if check() else 1
        {"up": up, "portal-settings": portal_settings, "portal-error": portal_error, "down": lambda: compose("down")}[command]()
    except httpx.TransportError as error:
        raise SystemExit(f"Could not reach {error.request.url}. Is everything up?") from error
    return 0


if __name__ == "__main__":
    sys.exit(main())
