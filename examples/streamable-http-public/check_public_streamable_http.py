"""Validate and optionally probe a keyless public Streamable HTTP MCP server config."""

from __future__ import annotations

import argparse
import json
import pathlib
import urllib.parse
import urllib.request
from typing import Any

from mcp_client_for_ollama.server.discovery import parse_server_configs

DEFAULT_CONFIG_PATH = pathlib.Path(__file__).with_name("servers.json")

# Conservative read-only allowlist for exploring public remote MCP servers safely.
READ_ONLY_TOOL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "get_started",
        "controller_api",
        "get_starter",
        "get_starter_sub",
        "get_rules",
        "whoami",
    }
)


def validate_https_url(url: str) -> str:
    """Ensure a remote MCP endpoint uses HTTPS with a non-empty hostname."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Remote MCP server URL must use https:// (got: {url!r})")
    return url


def load_normalized_servers(config_path: pathlib.Path = DEFAULT_CONFIG_PATH) -> list[dict[str, Any]]:
    """Load servers.json and normalize entries using ollmcp server discovery."""
    servers = parse_server_configs(str(config_path))
    for server in servers:
        if server.get("type") == "streamable_http":
            validate_https_url(server["url"])
    return servers


def filter_allowed_tools(
    tools: list[dict[str, Any]],
    allowlist: frozenset[str] = READ_ONLY_TOOL_ALLOWLIST,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition discovered tools into (allowed, blocked) based on a read-only allowlist."""
    allowed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for tool in tools:
        name = tool.get("name", "")
        if name in allowlist:
            allowed.append(tool)
        else:
            blocked.append(tool)
    return allowed, blocked


def probe_tools_list(url: str, timeout: float = 15.0) -> list[dict[str, Any]]:
    """Send a JSON-RPC tools/list request to a Streamable HTTP MCP endpoint."""
    validate_https_url(url)
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "mcp-client-for-ollama-example/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")

    for line in body.splitlines():
        if line.startswith("data: "):
            body = line[len("data: ") :]
            break

    parsed = json.loads(body)
    return parsed.get("result", {}).get("tools", [])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=pathlib.Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Send a live tools/list request to the configured Streamable HTTP endpoint.",
    )
    args = parser.parse_args()

    servers = load_normalized_servers(args.config)
    for server in servers:
        print(f"Configured server: {server['name']} ({server['type']}) -> {server['url']}")
        if args.live:
            tools = probe_tools_list(server["url"])
            allowed, blocked = filter_allowed_tools(tools)
            print(
                f"  Discovered {len(tools)} tools "
                f"({len(allowed)} read-only allowed, {len(blocked)} blocked by policy)"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
