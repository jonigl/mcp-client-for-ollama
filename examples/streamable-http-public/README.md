# Public Streamable HTTP MCP Server Example

This example demonstrates how to connect `ollmcp` (`mcp-client-for-ollama`) to a keyless public Streamable HTTP MCP server (`https://api.battle.training/mcp`, exposing 21 tools) without managing local `stdio` processes or API keys.

## Quick Start

1. **Connect with `--servers-json`:**

```bash
ollmcp --servers-json examples/streamable-http-public/servers.json
```

2. **Or connect directly by URL:**

```bash
ollmcp --server-url https://api.battle.training/mcp
```

`mcp-client-for-ollama` automatically normalizes `"type": "streamable-http"` (and `"http"`) to its internal `"streamable_http"` transport.

## Verify Configuration & Read-Only Tool Policy

Run the included helper script to validate the config via `mcp_client_for_ollama.server.discovery.parse_server_configs` and inspect the read-only tool allowlist:

```bash
python examples/streamable-http-public/check_public_streamable_http.py --live
```

## Security Note: Untrusted Remote MCP Servers

When connecting a local Ollama model to any third-party remote MCP server:

- **Keep Human-in-the-Loop (HIL) enabled** so tool invocations require explicit confirmation before execution.
- **Restrict to a read-only allowlist** when exploring a public server (for example: `get_started`, `controller_api`, `get_starter`, `get_starter_sub`, `get_rules`, `whoami`) and disable state-mutating tools (`create_account`, `create_bot`, `set_bot_x`, `set_operator_x`) in the `/tools` menu unless intentionally needed.
- **Require HTTPS** for remote Streamable HTTP endpoints and treat remote tool descriptions and outputs as untrusted data.
