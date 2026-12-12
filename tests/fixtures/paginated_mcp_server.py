"""Real SDK stdio server for capability discovery tests."""

import asyncio
import json
import sys
from pathlib import Path

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def main():
    mode, record_path = sys.argv[1:]
    requests = []
    names = ["first", "middle", "last"]

    def page(kind, params):
        cursor = params.cursor if params is not None else None
        requests.append([kind, cursor])
        Path(record_path).write_text(json.dumps(requests), encoding="utf-8")
        if mode in ("single", "tools_only"):
            return names, None
        if cursor is None:
            return names[:1], ""
        if kind == "tools" and mode == "page_error":
            raise ValueError("second tools page unavailable")
        if cursor == "":
            if mode == "empty":
                return [], "last/page?opaque=1"
            return names[1:2], "last/page?opaque=1"
        if cursor == "last/page?opaque=1":
            return names[1:] if mode == "empty" else names[2:], None
        raise ValueError("unexpected cursor")

    async def list_tools(ctx, params):
        items, cursor = page("tools", params)
        return types.ListToolsResult(
            tools=[types.Tool(name=name, input_schema={"type": "object", "properties": {}}) for name in items],
            next_cursor=cursor,
        )

    async def list_prompts(ctx, params):
        items, cursor = page("prompts", params)
        return types.ListPromptsResult(
            prompts=[types.Prompt(name=name) for name in items], next_cursor=cursor,
        )

    async def list_resources(ctx, params):
        items, cursor = page("resources", params)
        return types.ListResourcesResult(
            resources=[types.Resource(name=name, uri=f"test:///{name}") for name in items], next_cursor=cursor,
        )

    async def list_templates(ctx, params):
        items, cursor = page("resource_templates", params)
        return types.ListResourceTemplatesResult(
            resource_templates=[types.ResourceTemplate(name=name, uri_template=f"test:///{name}/{{id}}") for name in items],
            next_cursor=cursor,
        )

    async def call_tool(ctx, params):
        return types.CallToolResult(content=[types.TextContent(type="text", text=f"called {params.name}")])

    server = Server(
        "paginated-test", on_list_tools=list_tools, on_call_tool=call_tool,
        on_list_prompts=None if mode == "tools_only" else list_prompts,
        on_list_resources=None if mode == "tools_only" else list_resources,
        on_list_resource_templates=None if mode == "tools_only" else list_templates,
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
