# Product Bundle Builder

This MCP server lets a client look up products in a mock catalog, create and edit a bundle draft, and confirm the reviewed version. Drafts and confirmations live in the server process. For a quick demo, [start the MCP server](#run-the-mcp-server) and [test it in Codex](#test-the-bundle-workflow-in-codex).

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

## Run the tests

```bash
python -m pytest -q tests
```

The tests cover product extraction, mock inventory lookup, bundle validation, and the MCP tool lifecycle. They require no API credentials.

## Run the MCP server

With Docker running, build the image from the repository root and start one container:

```bash
docker build -t product-bundle-builder:dev .
docker run -d --name product-bundle-builder \
  -p 127.0.0.1:8000:8000 product-bundle-builder:dev
```

Use `docker logs -f product-bundle-builder` to see startup and HTTP access logs. Use `docker stop product-bundle-builder` to stop it and `docker start product-bundle-builder` to start it again. Drafts and confirmations clear whenever the process restarts.

The official SDK's `MCPServer` listens at `http://127.0.0.1:8000/mcp` over Streamable HTTP. It exposes `resolve_products`, `create_bundle_draft`, `get_bundle_draft`, `update_bundle_draft`, and `confirm_bundle` for the mock workflow. It requires no model credentials.

### Test the bundle workflow in Codex

With the Docker container running, register the local URL if it is new to your Codex configuration, then start a new Codex session.

```bash
codex mcp add product-bundle-builder --url http://127.0.0.1:8000/mcp
```

Send these prompts one at a time in the same chat. Keep the server running throughout the test because restarting it clears the drafts and confirmations.

| Prompt to send | Expected result |
| --- | --- |
| List the tools exposed by the Product Bundle Builder MCP server. | Codex lists all five tools, including `get_bundle_draft` and `update_bundle_draft`. |
| Use the demo inventory tool to look up 2 Product A, 2 Product B, 1 Product C, and 1 Imaginary Product. Show each status. | The statuses are `RESOLVED`, `INSUFFICIENT_STOCK`, `AMBIGUOUS`, and `NOT_FOUND`, respectively. |
| Check inventory and create a draft with 2 Product A and 1 Large Product C. Show me the draft ID, version, and items. Stop after creating the draft. | Codex shows a new draft at version 1. |
| Use `get_bundle_draft` to retrieve the draft you just created. | The server returns the same draft ID, version, and items. |
| Change Product A to 3 and keep 1 Large Product C. Update the same draft using version 1 and show me the revised draft for review. | The draft ID stays the same and the server returns version 2 with both items. |
| For this test, call `update_bundle_draft` on that draft using version 1 and a replacement list of 1 Product A. Show the tool result and stop. | The server reports a version mismatch. |
| Call `update_bundle_draft` at version 2 with two separate Product B rows of quantity 1 each. Show the result, then fetch the draft. | The server rejects the combined quantity of 2. The draft still has version 2 and the items shown for review. |
| For this test, I authorize one call to `confirm_bundle` using version 1. Show the tool result and stop. | The server reports a version mismatch. |
| I approve version 2 with 3 Product A and 1 Large Product C. Confirm it and show me the bundle ID. | The server returns `CONFIRMED` and a bundle ID. |
| Repeat `confirm_bundle` on the same draft ID and version 2. Compare the bundle IDs. | The server returns the same bundle ID. |
| Try updating that confirmed draft at version 2 to contain only 1 Product A. Show the result, then fetch the draft. | The server rejects the edit. The draft is still readable at version 2. |
| Call `get_bundle_draft` with ID `00000000-0000-0000-0000-000000000000` and show the tool result. | The server reports that the draft was not found. |

For the rejection tests, check the traffic log for the exact tool arguments and an `isError: true` result. If Codex explains the expected error without making the call, repeat the request and ask it to invoke the named tool directly.

### Inspect MCP traffic

Watch the JSON Lines log inside the running container:

```bash
docker exec product-bundle-builder tail -F /app/logs/mcp-traffic.jsonl
```

Each line records a processed MCP request or notification, with its UTC timestamp, method, request ID (when present), parameters, and response or error. Look for `"method": "tools/call"` to see the product names and quantities the model sent and what inventory returned. Discovery also appears as `tools/list`.

The file is ignored by Git and rotates at approximately 5 MB with two backups. This records MCP messages the SDK processes, including tool arguments and returned data. The original chat prompt and HTTP headers are outside this log. Use mock data while inspecting the full payloads locally.

Try asking “Do you have two of Product A and one large Product C in stock?” without naming a tool. A new `tools/call` entry shows that the client chose to invoke lookup. If the client skips it, ask explicitly to check the mock inventory or name `resolve_products` to isolate the connection from tool selection.

### How free text becomes a product request

In Codex or ChatGPT, the model reads the chat message and sends structured tool arguments. For example, “two Product A and one Large Product C” becomes `products: [{name: "Product A", quantity: 2}, {name: "Large Product C", quantity: 1}]` for `resolve_products`. The server validates those arguments and looks up the products.

A custom client can use [the extraction helper](client/product_extraction.py) for the same free-text step. It takes a prompt and an async model adapter, then validates the model's JSON response as a list of product requests with an optional clarification. Codex and ChatGPT supply their own model and call the MCP tools directly.

### Draft and confirmation behavior

Create a draft with selected catalog IDs and positive integer quantities. The server combines repeated IDs, checks the total quantity for each product, and returns the draft at version 1. To edit it, send the current version and the complete replacement item list. A successful edit keeps the draft ID and increments the version.

After the user explicitly approves the reviewed version, the client calls `confirm_bundle`. The server checks the version and rechecks mock stock. Confirmation returns a bundle ID, and retrying the same version returns that ID again. Confirmed drafts remain readable and reject edits. Confirmation is stored in memory and performs no backend write, stock reservation, or deduction.

## Host the mock demo in dev

1. Build and run [one container](#run-the-mcp-server) on the dev server. Drafts and confirmations live in that process.
2. Route the dev HTTPS endpoint at `/mcp` to `http://127.0.0.1:8000/mcp` for a gateway running directly on the Docker host. For a containerized gateway, put both containers on a private shared network and route to the MCP container by name and internal port. The gateway should validate the external hostname, enforce team access, forward MCP requests and headers, and set the upstream `Host` header to an allowed loopback value such as `127.0.0.1:8000`. Codex must be able to reach the dev hostname.
3. Restrict access to the traffic logs because they contain full tool payloads and client metadata. Use mock data with the current logging configuration. If you mount a log directory at `/app/logs`, make it writable by UID and GID 10001.
4. Register the dev URL in Codex and start a new session. Replace the example hostname and configure authentication as required by your gateway.

```bash
codex mcp add product-bundle-builder-dev --url https://mcp-dev.example.com/mcp
codex
```

Ask Codex to list tools from `product-bundle-builder-dev` and verify that all five appear. Run the [Codex walkthrough](#test-the-bundle-workflow-in-codex) against the dev endpoint and check the server log to verify tool calls reached the hosted instance. Keep the service running throughout the walkthrough.

This deployment uses the mock catalog and in-memory confirmation. Real inventory validation and durable bundle saving can be integrated separately.

### Connect from ChatGPT

In ChatGPT on the web, open **Plugins**, select the plus button, and choose **Add custom MCP server**. If your workspace allows custom MCP servers, enter the dev HTTPS URL ending in `/mcp` and configure the gateway's authentication. For a private network endpoint, use a Secure MCP Tunnel and select **Tunnel** under **Connection**. A URL reachable only from your workstation or VPN may work in Codex while still requiring a tunnel for ChatGPT. [ChatGPT setup guide](https://developers.openai.com/api/docs/guides/custom-mcp-server) · [Secure MCP Tunnel setup](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

Add the plugin to a chat and ask it to check the mock availability of 2 Product A. Look for `resolve_products` in the hosted container's traffic log, then repeat the draft workflow.

### Configure ports

| Setting | Default | How to change it |
| --- | --- | --- |
| Container bind address | `0.0.0.0` | Set `MCP_HOST`. Keep the default when Docker or another container needs to reach it. |
| Container port | `8000` | Set `MCP_PORT` and update the container side of the port mapping or the gateway's upstream port. |
| Published host address and port | `127.0.0.1:8000` in the example | Change the host side of `-p`. For example, `-p 127.0.0.1:8001:8000` publishes port 8001 while the container still uses port 8000. |
| External HTTPS address and port | Set by your dev gateway | Configure the gateway and use its full URL ending in `/mcp` when registering the server in Codex. |

### Connect real inventory later

The chat client can use the team's product search tool and pass selected variant IDs to the bundle server. The bundle server needs a backend call that accepts those same IDs and quantities and returns display names and availability. Ask the backend team for dev access, the authentication method, any required warehouse or account context, and sample responses for a valid ID, an unknown ID, and insufficient stock. Before enabling real writes, enforce draft ownership and approval of the reviewed version in the write path.
