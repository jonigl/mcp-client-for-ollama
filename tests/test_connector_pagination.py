"""Capability discovery over real MCP SDK stdio connections."""

import asyncio
import io
import json
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from rich.console import Console

from mcp_client_for_ollama.server.connector import ServerConnector
from mcp_client_for_ollama.tools.manager import build_tool_payload


async def connect(mode, record_path):
    output = io.StringIO()
    async with AsyncExitStack() as stack:
        connector = ServerConnector(stack, console=Console(file=output, width=200))
        await connector.connect_to_servers(server_configs={
            "catalog": {
                "command": sys.executable,
                "args": [str(Path(__file__).parent / "fixtures" / "paginated_mcp_server.py"), mode, str(record_path)],
            },
        })
        assert "catalog" in connector.get_sessions(), output.getvalue()
        requests = json.loads(record_path.read_text(encoding="utf-8"))
        session = connector.get_sessions()["catalog"]["session"]
        result = await session.call_tool("last", {})
        assert result.content[0].text == "called last"
        assert not result.is_error
        await asyncio.sleep(0)
        return connector, requests, output.getvalue()


@pytest.mark.parametrize("mode", ["paginated", "empty", "single"])
def test_discovers_all_capability_pages(mode, tmp_path):
    connector, requests, _ = asyncio.run(connect(mode, tmp_path / "requests.json"))
    names = ["first", "middle", "last"]
    assert [tool.name for tool in connector.get_available_tools()] == [f"catalog.{name}" for name in names]
    assert connector.get_enabled_tools() == {f"catalog.{name}": True for name in names}
    assert [prompt.name for prompt in connector.prompts_by_server["catalog"]] == names
    assert [resource.name for resource in connector.resources_by_server["catalog"]] == names
    assert [template.name for template in connector.templates_by_server["catalog"]] == names
    payload, mapping = build_tool_payload(connector.get_available_tools())
    assert [tool["function"]["name"] for tool in payload] == [f"catalog_{name}" for name in names]
    assert mapping["catalog_last"] == "catalog.last"
    cursors = [None] if mode == "single" else [None, "", "last/page?opaque=1"]
    for kind in ("tools", "prompts", "resources", "resource_templates"):
        assert [cursor for method, cursor in requests if method == kind] == cursors


def test_later_page_error_warns_without_losing_other_capabilities(tmp_path):
    connector, requests, output = asyncio.run(connect("page_error", tmp_path / "requests.json"))
    assert "Failed to list tools" in output
    assert "second tools page unavailable" in output
    assert connector.get_available_tools() == []
    assert connector.get_enabled_tools() == {}
    for listings in (connector.prompts_by_server, connector.resources_by_server, connector.templates_by_server):
        assert [item.name for item in listings["catalog"]] == ["first", "middle", "last"]
    assert [cursor for kind, cursor in requests if kind == "tools"] == [None, ""]


def test_unadvertised_capabilities_are_not_requested(tmp_path):
    connector, requests, output = asyncio.run(connect("tools_only", tmp_path / "requests.json"))
    assert requests == [["tools", None]]
    assert len(connector.get_available_tools()) == 3
    assert not connector.prompts_by_server
    assert not connector.resources_by_server
    assert not connector.templates_by_server
    assert "Failed to list" not in output
