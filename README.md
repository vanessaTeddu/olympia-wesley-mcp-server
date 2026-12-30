# Product Bundle Builder

This MCP server lets a client look up products in the Dr. Script portal, build a product bundle as a reviewed draft, and create the approved version in the portal as an **inactive** product. It talks to the portal's `/mcp/*` REST API as the person who is using it, so every bundle is attributed to a real portal user.

This repository holds **two MCP servers**, built into one image and run as two containers:

| Server | Package | What it does | Tools |
| --- | --- | --- | --- |
| Bundle builder | `bundle_mcp` | Looks up products and builds product bundles. | 9 (listed below) |
| Reports | `reports_mcp` | Reseller commission reports and commission calculation. See [Commission reports](#commission-reports). | 5 |

Code both use (sign-in settings, the traffic log, failure messages, how a server starts) lives in `mcp_common.py`. Each server has its own tools, instructions, port, public address and sign-in return address, so a chat app connects to each one separately. The rest of this page is about the bundle builder unless a section says otherwise.

## Environments

One server process talks to one portal. Run one container per environment (development, staging, production) and register each as its own MCP server, so a bundle cannot be created in the wrong place by mistake. Two settings are required and there are no defaults:

| Variable | Meaning |
| --- | --- |
| `PORTAL_ENV` | `development`, `staging` or `production`. Shown in every draft and result. |
| `PORTAL_BASE_URL` | The portal address, for example `https://portal.example.com`. Plain `http://` is accepted only for localhost. |

Optional: `PORTAL_VERIFY_TLS=false` (refused for production), `PORTAL_CA_BUNDLE=/path/ca.pem`, `PORTAL_TIMEOUT_SECONDS` (default 20), `MCP_ALLOWED_HOSTS` (gateway hostnames the server accepts besides loopback, comma separated), `MCP_EXTRA_REDIRECTS` (extra exact sign-in return addresses, see Authentication), `MCP_AUTH` and `MCP_PUBLIC_URL` (sign-in mode, see Authentication).

## Tools

| Tool | What it does |
| --- | --- |
| `get_bundle_options` | Lists categories, locations, units and storage instructions with their ids. |
| `resolve_products` | Finds catalog products by name or numeric product ID. If the active name search has zero matches, it retries the same query with inactive products included. IDs use `GET /mcp/products/{id}` directly. Returns `RESOLVED`, `AMBIGUOUS`, `INACTIVE`, or `NOT_FOUND`. |
| `list_products` | Browses active catalog products a page at a time (up to 50, with `next_offset` for the next page), optionally narrowed by part of a name, a category id or a location id. Being listed does not guarantee the portal accepts a product as a component; that is decided when the draft is validated. |
| `list_bundles` | Lists bundles that already exist in the portal, newest first, a page at a time (up to 50, with `next_offset` for the next page), optionally narrowed by part of a name and by status (`all`, `active`, `inactive`). Asked for all bundles, the client pages through to the end. |
| `get_bundle` | Shows one existing bundle by its product id (from `list_bundles` or `confirm_bundle`): components with quantities, price, cost, category, location and status. Uses `GET /mcp/bundles/{id}`. |
| `create_bundle_draft` | Validates a bundle with the portal and keeps it as a draft. Nothing is saved yet. |
| `get_bundle_draft` | Returns one of your drafts with its version, summary, warnings and errors. |
| `update_bundle_draft` | Replaces the whole bundle in a draft (current version required) and validates again. |
| `confirm_bundle` | Creates the approved version in the portal. Only after the user approves that version. |

Drafts live in the server process (lost on restart) and belong to the person whose token created them. The portal's validation hash stays on the server: `confirm_bundle` sends the hash stored with the approved version. If the bundle or catalog changed since review, nothing is created, the draft moves to a new version, and the user must approve that version. Creating is idempotent: confirming the same version again returns the same bundle.

### Server instructions

Besides each tool's description, the server sends the model one set of instructions when it connects (`bundle_mcp/instructions.py`): which portal it is working on (production is called out as real), the order of the bundle workflow, that `confirm_bundle` needs explicit approval of the exact version shown, not to guess ids or prices, to confirm the portal when several bundle servers are connected, and how to handle sign-in and other errors. They stay under 2,000 characters because some clients cut longer text. `tests/test_instructions.py` fails if a tool is added, renamed or removed without updating them. The instructions guide the model; the code and the portal still enforce every rule.

### Prompts and resources

Tools are chosen by the model. The server also offers two things a person chooses:

| Kind | Name | What it gives | Portal call |
| --- | --- | --- | --- |
| Prompt | `new_bundle` (optional: `title`, `products`, `category`, `compounding_type`, `sell`, `cost`, `minimum`, `dispense_size`, `concentration`, `vial_count`, `storage_instruction`) | A complete request covering every field a draft takes: what the person gave, what is missing, the defaults, and "do not create it until I approve the exact draft version". A test fails if a bundle field is added without adding it here. | None |
| Prompt | `review_inactive_bundles` (optional `name_contains`) | A request to list every inactive bundle, newest first, without changing anything. | None |
| Resource | `bundles://guide` | How bundles work: lifecycle, required fields and their defaults, what the portal checks. | None |
| Resource | `bundles://bundle/{product_id}` | One existing bundle as JSON, read as the signed-in person. | `GET /mcp/bundles/{id}` |

In Claude Code, prompts appear as `/` commands (for example `/mcp__bundles-dev__new_bundle`) and resources as `@` mentions. Other clients show them in their own menus, and some do not show them at all; every task still works through the tools. Prompts only fill in the chat, so the tools' checks and the approval rule still apply. The bundle resource uses a `{product_id}` template because only templates receive the request context that identifies the signed-in person.

Every bundle is 503A or 503B (`compounding_type`, saved as the portal's `is_503b` flag). The person is asked, but does not have to answer: the portal saves **503B** when it is left out and says so in a warning. A bundle takes only products of its own type; supplies (the portal's configured supplies category) are allowed in both. The portal must be deployed with this field before this server, because an older portal rejects it as unknown.

The portal also blocks every new bundle in **California (CA)** (a `deny` row in its state restrictions). The draft shows this as a `state_restricted` warning with `restricted_states`, and `get_bundle` returns the states a bundle is blocked in. Staff can change it in the portal.

When the person leaves them out, the portal fills **dispense size**, **concentration** and **vial count** from the components. Supplies are skipped. Dispense size reads `1 x 30ml Amino Blend, 1 x 10ml B12 Methylcobalamin`; concentration is a numbered list of each item's strength. A vial is a sterile component that is not a supply, so capsules add nothing to the vial count. The draft shows all three for review.

## Authentication

The server has two sign-in modes, chosen with `MCP_AUTH`. Either way every tool acts as the person who signed in, and passwords never go through the chat.

**`MCP_AUTH=token` (default).** Each person logs in to the portal themselves (`POST /mcp/auth/login`) and gives their MCP client the token it returns, sent as `Authorization: Bearer <token>` on every MCP request. The server forwards that token to the portal and stores no passwords or shared secrets. Tokens last 8 hours and are specific to one portal. When a token expires, tool calls say to log in again.

**`MCP_AUTH=oauth`, for Claude connectors.** People click Connect in Claude and sign in on this server's own login page (`/login`) with their portal username and password. The server exchanges them for a portal token with `POST /mcp/auth/login`, keeps that token, and gives Claude a different random access token that points to it. Set `MCP_PUBLIC_URL` to the address people's browsers reach the server at, without a path: `https://` in general, `http://` only for localhost. The OAuth endpoints are `/register` (dynamic client registration), `/authorize` and `/token`; Claude finds them through `/.well-known/oauth-protected-resource/mcp`.

- Only Claude's own callback (`https://claude.ai/api/mcp/auth_callback`), ChatGPT's (`https://chatgpt.com/connector/oauth/<id>` or `https://chatgpt.com/connector_platform_oauth_redirect`) and programs on the person's own computer (`http://localhost`, for Claude Code) can register, so the login page cannot be used to phish for another site.
- A company's own Open WebUI can be added with `MCP_EXTRA_REDIRECTS`: exact `https://` addresses, comma separated, no wildcards. Open WebUI's address is `<WebUI URL>/oauth/clients/mcp:<Connection ID>/callback`, for example `https://chat.example.com/oauth/clients/mcp:bundles-dev/callback`. List one address per environment and only an Open WebUI your company runs, because it holds each person's access to this server. In Open WebUI the admin adds the connection under Settings → Integrations → Tools → Connectors (type MCP, auth OAuth 2.1) with that Connection ID, then clicks Register Client and Save, and again after every restart of this server.
- To connect from ChatGPT: turn on developer mode (Settings → Apps → Advanced settings), then at chatgpt.com/plugins choose **+** → **Add custom MCP server**, enter the server URL ending in `/mcp`, and pick **OAuth** with no client ID or secret. ChatGPT uses the tools and the server instructions; it does not show MCP prompts or resources.
- Access lasts as long as the portal token (about 8 hours). There are no refresh tokens, because the portal cannot renew a token without the password; Claude asks the person to sign in again.
- Sign-in attempts are limited to 20 per 10 minutes per address before they reach the portal. Login links last 10 minutes and work once; codes last 5 minutes and work once.
- Sign-ins live in the process's memory: run one process, and expect everyone to sign in again after a restart.
- In Claude, add the connector with its URL ending in `/mcp` and choose automatic registration. claude.ai connects from Anthropic's servers, so the server must be reachable from the internet over HTTPS on port 443. The host of `MCP_PUBLIC_URL` is accepted automatically; list any other gateway hostnames in `MCP_ALLOWED_HOSTS`.

To try OAuth on your own machine with Claude Code, run the container with `-e MCP_AUTH=oauth -e MCP_PUBLIC_URL=http://localhost:8010 -p 127.0.0.1:8010:8000`, add the server without a header (`claude mcp add --transport http bundles-dev-oauth http://localhost:8010/mcp`), then choose Authenticate in `/mcp`. Use `localhost` throughout, not `127.0.0.1`.

## Olympia Portal server (IRIS sign-in)

`portal_mcp` puts the bundle and report tools behind **one address, with the IRIS sign-in**. Each person gets only the tools an IRIS administrator opened for them. It runs as two containers of the same code:

- **For IRIS Chat** (private). People never sign in to it: they are already signed in to Chat through IRIS.
- **For Claude and ChatGPT** (public, optional). People click Connect and sign in with IRIS. See "Claude and ChatGPT" below.

The two servers above, with the portal's own sign-in, are unchanged.

In IRIS, the add-on **External MCP tools** (`external_mcp_tools`) opens these tools. It can be limited to some tool groups:

| Tool group | On the Users screen | Tools |
| --- | --- | --- |
| `bundles` | Look up bundles | Look up products and existing bundles (5 tools) |
| `bundles_create` | Create bundles | The same, plus draft, update and confirm (all 9 bundle tools) |
| `reports` | Reseller reports | `list_resellers`, `get_commission_report` |
| `commission` | Commission | `list_resellers`, `get_commission_rules`, `propose_commission_rules`, `calculate_commission` |

A new grant covers every group, including ones added later. Clicking a group off limits it to the ones left.

The groups are `TOOL_GROUPS` and the table is `TOOL_NEEDS`, both in `portal_mcp/access.py`. The server sends the groups to IRIS when it starts, and keeps trying until IRIS takes them, so a new group needs no change in IRIS. To add a tool, put it in a group in `TOOL_NEEDS`; add the group to `TOOL_GROUPS` if it is new. Because a new group opens at once for everyone whose grant has no limit, a sensitive tool needs its own check in the portal.

A tool a person may not use is missing from their list and refused if called. A tool with no entry is refused for everyone, and a test fails until it has one. The portal's own roles still apply on top.

What happens on a request from IRIS Chat:

1. Chat sends the person's IRIS token. The server asks IRIS whose it is (`GET /api/oidc/userinfo`) and accepts only tokens issued to Chat. IRIS's answer is reused for up to 60 seconds.
2. When a tool runs, the server swaps the token at IRIS for a pass valid for one portal, and the pass at the portal for a short session on the person's linked account. The session is reused until a minute before it ends. The IRIS token is never sent to the portal.
3. The tool calls the portal as that person.

It offers no prompts or resources, and drafts belong to the IRIS user, so they survive a new portal session but not a restart.

### Claude and ChatGPT

With `MCP_AUTH=oauth` the server signs people in through IRIS itself (`portal_mcp/connect.py`):

1. Claude opens this server's page, `/connect`. It names the app that is asking and has one button, **Continue with IRIS**. No password is typed there.
2. IRIS signs the person in, or recognizes them, and sends the browser to `/iris/callback`.
3. The server keeps the person's IRIS tokens and gives Claude random tokens of its own. From then on a request works as it does for Chat.

- The person needs the IRIS add-on `portal_apps`, at least one tool group, and a linked portal account. `portal_apps` alone opens no tool.
- Claude's access lasts an hour and renews itself. The connection ends after 14 unused days, when the add-on is removed (within a minute), or when this server restarts: people then connect again.
- While IRIS cannot be reached, requests get a 503 and the connection is kept. Disconnecting still works.
- To close it, take `IRIS_CONNECT_CLIENT_SECRET` out of the secrets file and run `./deploy/up-portal.sh <environment>` again.
- This server refuses Chat's IRIS tokens, and IRIS refuses this server's tokens for its own tools, so neither opens the other.
- What the tools return goes to Anthropic or OpenAI. Grant `portal_apps` only to people who may use portal data there.

Setup, once per environment: register the sign-in in IRIS (Developer, IRIS Chat, **Register the sign-in for Claude and ChatGPT**) with the address in `CONNECT_PUBLIC_URL`, add the secret to `deploy/<environment>.secrets` as `IRIS_CONNECT_CLIENT_SECRET`, point the Cloudflare tunnel's `CONNECT_PUBLIC_URL` at `CONNECT_HOST_PORT`, and run `./deploy/up-portal.sh <environment>`. People then add `<CONNECT_PUBLIC_URL>/mcp` in Claude or ChatGPT, without a client ID or secret.

### What IRIS and the portal must provide

**None of this is live until both exist.** Until then every request gets a 401.

- **IRIS** `GET /api/oidc/userinfo` also returns `client_id`, the app the token was issued to, and `external_mcp_tools`, the ids of the tool groups the person may use.
- **IRIS** `POST /api/oidc/tool-groups` takes this server's tool groups as `[{"id", "label", "note"}]`, authenticated the same way as the next one. Until the server has started once against an IRIS, its Users screen has no groups to choose from.
- **IRIS** `POST /api/oidc/token` accepts `grant_type=urn:ietf:params:oauth:grant-type:token-exchange` with `subject_token`, `subject_token_type`, `requested_token_type` (jwt) and `audience` (`portal-<environment>`), authenticated with this server's client id and secret (HTTP Basic). It answers `{"access_token": "<signed pass>", ...}`.
  - The pass is a JWT signed RS256 with IRIS's signing key and its `kid` in the header. The portal requires `iss` (the IRIS issuer), `aud` (one string, the audience asked for), `sub` (the IRIS user id), `jti` (random, at least 16 characters), `iat` and `exp` as whole seconds at most 120 apart. `name` and `email` are shown to the portal administrator who links the account.
- **IRIS** has the add-ons `external_mcp_tools` and `portal_apps`, and an app `portal-mcp-<environment>` for this server.
- **Portal** `POST /mcp/auth/exchange` takes `{"pass": "..."}` and answers like the login: `{"access_token": "<64 hex>", "expires_in": 900, "user": {...}}`. For a person with no linked account it answers 403 with code `not_linked`.
  - The portal needs `IRIS_ISSUER` and `IRIS_PASS_PUBLIC_KEYS` (`{"<kid>": "<PEM>"}`) in its constants vault, and an administrator links each person at `/iris-accounts` after their first try. Only portal administrators can check and create bundles.

### Try it on your own machine first

This runs the real server with a stand-in for IRIS and for the portal's sign-in. It needs no Docker.

```bash
.venv/bin/python dev/local_test.py --check                                      # sample data: run the checks and stop
.venv/bin/python dev/local_test.py --portal https://vt.olympia-development.com   # real development data, stays running
```

With `--portal` you sign in once in the terminal and every test person acts as you in that portal, so a confirmed bundle is really created there (inactive). Production addresses are refused. While it runs, connect Claude Code as one of the test people:

```bash
claude mcp add --transport http portal-local-bundles http://127.0.0.1:8790/mcp --header "Authorization: Bearer dev-bundles"
```

The other people are `dev-lookup`, `dev-reports`, `dev-commission`, `dev-sales` and `dev-unlinked`. This does not test IRIS's or the portal's own code, or Chat.

To test the portal's own sign-in code as well (`/mcp/auth/exchange`, `/iris-accounts` and the linked account's permissions), once it is on a development portal:

```bash
.venv/bin/python dev/local_test.py --portal-settings     # the two settings to put in that portal's constants vault
.venv/bin/python dev/local_test.py --portal https://vt.olympia-development.com --real-exchange
```

The first run lists the test people at `/iris-accounts` on that portal. Link `dev-bundles` to a portal administrator and `dev-reports` to a different account that may see the reports, then run it again. The portal then trusts a key on your machine (`logs/local-test-signing-key.pem`, not committed), so use a development portal only and replace both settings with IRIS's afterwards.

### Try IRIS, IRIS Chat and this server together

This runs all three from the checkouts beside this one, against a development portal, with nothing deployed. It needs Docker Desktop, the Ollama app, and `IRIS` and `iris-chat` checked out beside this repository on the branches to test.

```bash
.venv/bin/python dev/full-stack/run.py up                # start; the first run also creates the test people
.venv/bin/python dev/full-stack/run.py portal-settings   # the two settings for the portal's constants vault
.venv/bin/python dev/full-stack/run.py check             # sign in as each person and try the tools
.venv/bin/python dev/full-stack/run.py down              # stop; users and chats are kept
```

Then open http://localhost:3080 (Chat) and http://localhost:3000 (IRIS). IRIS starts empty, a small local model stands in for IRIS's own, and Studio, web search and document search are not started. The portal is a real one: a confirmed bundle is really created there (inactive).

### Run it

It must run on the same machine as the IRIS it uses, because it joins IRIS's docker network. The one for Chat publishes no port and needs no tunnel. Development and staging use QA IRIS; production uses production IRIS.

```bash
install -m 600 /dev/null deploy/staging.secrets   # an empty file only you can read, not committed
nano deploy/staging.secrets                       # add the line IRIS_CLIENT_SECRET=<from IRIS>
./deploy/up-portal.sh staging
```

Then point that Chat at it (in the iris-chat `.env`): `PORTAL_MCP_ENABLED=true` and `PORTAL_MCP_URL=http://portal-staging:8000/mcp`.

Settings: `IRIS_INTERNAL_URL`, `IRIS_CLIENT_ID` and `IRIS_CLIENT_SECRET` are required. Optional: `IRIS_AUDIENCE` (default `portal-<PORTAL_ENV>`) and `IRIS_CHAT_CLIENT_ID` (default `open-webui`).

## Set up your environment

Docker is the runtime for the MCP server. Use the Python virtual environment below to run the tests.

Run these commands from the repository root. On this Mac, Homebrew Python is available as `python3.13`. On another machine, use the command that points to Python 3.11 or newer.

```bash
# Create the environment on a fresh checkout.
python3.13 -m venv .venv

# Activate it in each new terminal.
source .venv/bin/activate
python --version
python -m pip install -r requirements-dev.txt
```

If you already have this repository's `.venv`, start with activation.

## Web app

`bundle_app` is a standalone web application for creating bundles without a chat client. It uses the same portal client and the same `PORTAL_ENV` / `PORTAL_BASE_URL` settings as the MCP server: one deployment per environment. This stage is the JSON API; the pages come next.

```bash
docker run -d --name bundle-app-dev -e PORTAL_ENV=development -e PORTAL_BASE_URL=https://vt.olympia-development.com -e APP_COOKIE_SECURE=false -p 127.0.0.1:8100:8100 product-bundle-builder:dev python -m bundle_app
```

`APP_COOKIE_SECURE=false` is only for plain-http local testing and is refused for production. Optional: `APP_ALLOWED_ORIGINS` (comma separated full origins besides the host the request was sent to), `APP_SESSION_IDLE_SECONDS` (default 3600), `APP_MAX_SESSIONS`, `APP_HOST`, `APP_PORT`.

| Route | What it does |
| --- | --- |
| `GET /api/session` | Environment, and the user plus CSRF token when logged in. |
| `POST /api/login` / `POST /api/logout` | Log in with a portal username and password; end the session. |
| `GET /api/options`, `/api/products`, `/api/bundles`, `/api/bundles/{id}` | Read-only lookups through the portal. |
| `POST /api/bundles/validate` | Dry run. A valid bundle returns a `review_id`; nothing is saved. |
| `POST /api/bundles` | Create the reviewed bundle (`{"review_id": ...}`) as an inactive product. Repeating returns the same bundle. |

How it protects users and the portal:
- The browser holds only an opaque, HttpOnly, SameSite=Strict session cookie. The portal token and the validation hash stay on the server and are never sent to the browser.
- Changing requests need the session's CSRF token in `X-CSRF-Token` and a browser `Origin` that matches the app. A bundle can only be created from a review the user was shown; if the bundle or catalog changed meanwhile, the app returns `409` with the new review and nothing is created.
- Logins are limited (20 per 10 minutes per address) before they reach the portal, whose own lockout still applies. Sessions end when the portal token expires, or after an hour idle.
- Request bodies over 64 KB are refused. Validation errors never echo submitted values.

Limits: sessions live in the process's memory, so run one process and expect everyone to log in again after a restart. Behind a reverse proxy the proxy must forward the original `Host` header. Serve it over HTTPS and restrict access like the portal API.

## Run the tests

```bash
python -m pytest -q tests
```

The tests use an in-memory stand-in for the portal (`tests/fake_portal.py`) and need no network or credentials. They cover the portal client, the draft workflow, ownership of drafts, changed-catalog handling, and that the `Authorization` header reaches the portal through the real HTTP transport.

## Deploy

Each environment's settings live in `deploy/`, one file per environment, and `deploy/compose.yaml` describes the two containers (`bundles-<env>` and `reports-<env>`, started from the same image). To build and start (or update) one environment:

```bash
./deploy/up.sh staging
```

The script builds the image from this checkout, replaces both containers, waits until they accept connections, and prints the two startup lines of each to check: the portal environment and the sign-in address. The reports container starts after the bundle container, because it reuses the image the bundle container builds.

| Settings file | Portal | Bundle builder: public address | Port | Reports: public address | Port |
| --- | --- | --- | --- | --- | --- |
| `deploy/development.env` | `vt.olympia-development.com` | `https://mcp-server-dev.olympia-wesley.ai` | 8012 | `https://mcp-reports-dev.olympia-wesley.ai` | 8022 |
| `deploy/staging.env` | `qa.olympia-development.com` | `https://mcp-server-staging.olympia-wesley.ai` | 8013 | `https://mcp-reports-qa.olympia-wesley.ai` | 8023 |
| `deploy/production.env` | `olympiapharmacy.drscriptportal.com` | `https://mcp-server.olympia-wesley.ai` (run only on the company server) | 8014 | `https://mcp-reports.olympia-wesley.ai` (same) | 8024 |

The reports settings are `REPORTS_HOST_PORT`, `REPORTS_PUBLIC_URL` and `REPORTS_EXTRA_REDIRECTS` (the reports server's own `MCP_EXTRA_REDIRECTS`). The reports hostnames are not created yet: each needs its own Cloudflare tunnel route. `tests/test_deploy_files.py` fails if an environment lacks a setting, two servers share a port or address, or the Dockerfile copies a file that `.dockerignore` blocks (it lists what the build may see, so a new top-level file or folder must be added there).

- The settings files hold addresses only. Never put passwords or tokens in them.
- The ports are published on `127.0.0.1` only. Point each server's Cloudflare tunnel route at `http://localhost:<its port>` on the same machine.
- Containers restart on their own after a crash or reboot (`unless-stopped`). A restart or redeploy signs everyone out, because sign-ins live in memory.
- Each server keeps its MCP traffic log in its own volume (`bundles-<env>_logs` and `bundles-<env>_reports_logs`) across redeploys. The reports log holds report results, so restrict access to it.
- Useful commands: `docker logs -f bundles-<env>` (or `reports-<env>`), and `docker compose --env-file deploy/<env>.env -f deploy/compose.yaml down` to stop one environment.

## Run the MCP server

With Docker running, build the image and start one container per environment. `./deploy/up.sh` (above) does this from the settings files; the manual equivalent for staging (replace the URL):

```bash
docker build -t product-bundle-builder:dev .
docker run -d --name bundles-staging \
  -e PORTAL_ENV=staging -e PORTAL_BASE_URL=https://staging.example.com \
  -p 127.0.0.1:8001:8000 product-bundle-builder:dev
```

Use another name, port and `PORTAL_ENV` for each environment (for example 8000 for development and 8002 for production). To run the reports server from the same image, add `python -m reports_mcp.server` to the end of the `docker run` command (and use its own name and port). `docker logs -f <name>` shows startup, which prints the environment and portal host. The server listens at `http://127.0.0.1:<port>/mcp` over Streamable HTTP.

Register it in Codex with the token taken from an environment variable:

```bash
export PORTAL_TOKEN_STAGING=<token from the portal login>
codex mcp add bundles-staging --url http://127.0.0.1:8001/mcp --bearer-token-env-var PORTAL_TOKEN_STAGING
```

### Inspect MCP traffic

Watch the JSON Lines log inside the running container:

```bash
docker exec product-bundle-builder tail -F /app/logs/mcp-traffic.jsonl
```

Each line records a processed MCP request or notification, with its UTC timestamp, method, request ID (when present), parameters, and response or error. Look for `"method": "tools/call"` to see the product names and quantities the model sent and what inventory returned. Discovery also appears as `tools/list`.

The file is ignored by Git and rotates at approximately 5 MB with two backups. This records MCP messages the SDK processes, including tool arguments and returned data. The original chat prompt and HTTP headers are outside this log. The log holds bundle details, so restrict access to it.

Ask for a product lookup without naming a tool. A new `tools/call` entry shows that the client chose to call `resolve_products`. If it skips it, name the tool to separate the connection from tool selection.

### Configure ports

| Setting | Default | How to change it |
| --- | --- | --- |
| Container bind address | `0.0.0.0` | Set `MCP_HOST`. Keep the default when Docker or another container needs to reach it. |
| Container port | `8000` | Set `MCP_PORT` and update the container side of the port mapping or the gateway's upstream port. |
| Published host address and port | `127.0.0.1:8000` in the example | Change the host side of `-p`. For example, `-p 127.0.0.1:8001:8000` publishes port 8001 while the container still uses port 8000. |
| External HTTPS address and port | Set by your dev gateway | Configure the gateway and use its full URL ending in `/mcp` when registering the server in Codex. |

## Commission reports

These five tools belong to the **reports server** (`reports_mcp`), not the bundle builder. Connect it as its own server (for example `reports-dev`); it has the same environment settings, sign-in modes and `MCP_EXTRA_REDIRECTS` rules as the bundle builder. People sign in to each server separately, and the login page says what it is for ("wants to pull commission reports as you"). Its instructions (`reports_mcp/instructions.py`) are checked by `tests/test_reports_server.py`.

| Tool | What it does |
| --- | --- |
| `list_resellers` | Finds the reseller the user means. |
| `get_commission_report` | Row count, totals, promo discounts and an Excel link. |
| `get_commission_rules` | The saved rules and the always-excluded categories. |
| `propose_commission_rules` | Records new rules for an administrator to approve in the portal. Saves nothing. |
| `calculate_commission` | The commission, by category and product, with warnings and an Excel link. |

`list_resellers` shows the resellers the signed-in user may report on, and `get_commission_report` returns the row count, the totals and a link to the Excel file in the portal. Both are read only. The portal runs the report on its read replica (a `development` portal with no `mcp_server` database group uses its own database), so this server holds no database credentials, and it needs a portal that has `/mcp/resellers` and `/mcp/reports/reseller-commission`.

When the portal sends it, `get_commission_report` also returns a `promo` summary: how many orders used a promo code, how many codes, the total discount, the total after promo, and how many orders are estimated (a code's rules changed after the order, so the per-line split is approximate). The money values follow the same rule as the totals: they are empty for users who may not see totals. A portal that sends no `promo` still works; the field is just empty. Commission is still worked out on Total $ Sold; it does not deduct promos yet.

`calculate_commission` works out a reseller's commission on the same report: a percent of each line's Total $ Sold. The portal does the arithmetic in whole cents and checks every rule; the model only passes the numbers. Products in the always-excluded categories never earn commission, and a request can exclude more categories for one run but never fewer. The list is the portal configuration `commission_excluded_categories` (Admin, Configurations; names in the Data field, separated by commas). Until it is set, it is OTC, Supplies, DrugZone Supplies and Third Party IV Supplies. It returns the totals, which products got which rate or none, warnings (a rate that matched nothing, a product with no category) and an Excel link whose second sheet records the rules used. Only administrators may run it. Promo code deductions are not done yet, and the tool says so. It needs a portal that has `/mcp/reports/reseller-commission-payout`.

A reseller's rules (a default percent and some products with their own percent) are saved in the portal, one new version per change, never edited. Before every run the model must:

1. Call `get_commission_rules` and show the user the saved rules and the always-excluded categories.
2. Ask the user to choose: **apply as saved**, **change for this run only**, or **change and save**.
3. For "as saved", call `calculate_commission` with `rules_version`. For "this run only", pass `default_rate_pct` (never guessed) and any `product_rates`; the Excel then says the rules were not saved. For "change and save", show the new rules, and only after a clear yes call `propose_commission_rules` with the `expected_version` the user was shown and give them the approval link. Once an administrator has approved it, `get_commission_rules` shows the new version; run with that.

`calculate_commission` takes `rules_version` or the one-off rates, never both. If someone saved newer rules since the user approved a version, the portal answers `409 rules_changed` and nothing runs or saves; the tool returns the current rules and the model must show them and ask again. No MCP token can save rules. `POST /mcp/reports/commission-rules/proposals` only records a proposal (administrators only, audit-logged, expires after 24 hours). An administrator saves it by clicking Approve on the portal page `/reports/commission_rule_proposal/{id}` while signed in to the portal; a proposal made against older rules is refused. This needs the portal migrations `20261218150000_reseller_commission_rules.php` and `20261222092820_reseller_commission_rule_proposals.php`.

To use them from IRIS Chat (Open WebUI v0.13.5):

1. Register the connection in Chat's admin screen (type MCP, id `reports-dev`, URL `https://mcp-reports-dev.olympia-wesley.ai/mcp`, auth OAuth 2.1, Register Client, Save). The id is part of the sign-in return address in `REPORTS_EXTRA_REDIRECTS` (`https://chat.olympia-wesley.ai/oauth/clients/mcp:reports-dev/callback` in `deploy/development.env`). Use `reports-mcp-qa` and `reports-prod` for the other environments, and add their addresses to the matching settings file first.
2. Chat admin changes are lost at restart, so copy the entry's `info.oauth_client_info` (in the admin page's `/api/v1/configs/tool_servers` response) into the iris-chat `.env` as `REPORTS_DEV_OAUTH_CLIENT_INFO`. Treat it as a secret. It is encrypted with `WEBUI_SECRET_KEY`, so it only works while that key stays the same.
3. Add this entry to `TOOL_SERVER_CONNECTIONS` in the iris-chat `compose.yaml`. Without `oauth_client_info`, Chat loads no sign-in client at startup.

```json
{"type": "mcp", "url": "https://mcp-reports-dev.olympia-wesley.ai/mcp", "path": "", "auth_type": "oauth_2.1", "key": "",
 "config": {"enable": true, "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}]},
 "info": {"id": "reports-dev", "name": "Olympia reports (dev)", "description": "Commission reports",
          "oauth_client_info": "${REPORTS_DEV_OAUTH_CLIENT_INFO}"}}
```

This server keeps registrations in memory, so a redeploy forgets Chat's. Chat's code re-registers when it finds its client rejected at the next sign-in. None of this has been tried end to end.
