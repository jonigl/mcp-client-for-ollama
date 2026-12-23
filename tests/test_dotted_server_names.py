"""Server names may contain dots, and their tools must still be usable.

A tool is known as "<server>.<tool>" everywhere in the client. Server names are
whatever the user put in their config, so "io.github.acme/weather" is valid and
the first dot of the qualified name is not always where the tool name starts.
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from mcp import Tool

from mcp_client_for_ollama.client import MCPClient
from mcp_client_for_ollama.tools.manager import ToolManager, split_tool_name


def _tool(name):
    return Tool(name=name, description=f"desc for {name}", inputSchema={"type": "object"})


class TestSplitToolName(unittest.TestCase):
    """The split follows the connected servers, not the first dot."""

    def test_server_name_without_dots(self):
        self.assertEqual(split_tool_name("weather.forecast", ["weather"]), ("weather", "forecast"))

    def test_server_name_with_dots(self):
        self.assertEqual(
            split_tool_name("io.github.acme/weather.forecast", ["io.github.acme/weather"]),
            ("io.github.acme/weather", "forecast"),
        )

    def test_tool_name_with_dots(self):
        self.assertEqual(split_tool_name("files.read.text", ["files"]), ("files", "read.text"))

    def test_longest_server_name_wins(self):
        self.assertEqual(
            split_tool_name("acme.eu.search", ["acme", "acme.eu"]), ("acme.eu", "search")
        )

    def test_unknown_server_falls_back_to_the_first_dot(self):
        self.assertEqual(split_tool_name("nope.search", ["weather"]), ("nope", "search"))
        self.assertEqual(split_tool_name("search", ["weather"]), (None, "search"))


class TestCallToolOnDottedServer(unittest.IsolatedAsyncioTestCase):
    """A tool call reaches the server it belongs to."""

    async def test_tool_is_called_on_the_dotted_server(self):
        client = MCPClient()
        client.console = MagicMock()
        client.tool_display_manager = MagicMock()
        client.hil_manager.set_enabled(False)
        client.supports_thinking_mode = AsyncMock(return_value=False)
        client.supports_vision = AsyncMock(return_value=False)
        client.model_manager.get_current_model = MagicMock(return_value="a-model")
        client.tool_manager.get_enabled_tool_objects = MagicMock(
            return_value=[_tool("io.github.acme/weather.forecast")]
        )
        session = MagicMock()
        session.call_tool = AsyncMock(return_value=MagicMock(content=[], structured_content=None))
        client.sessions = {"io.github.acme/weather": {"session": session, "tools": []}}

        client.llm.acompletion = AsyncMock()
        call = {
            "id": "call_1",
            "function": {"name": "io_github_acme_weather_forecast", "arguments": '{"city": "Delhi"}'},
        }
        client.streaming_manager.process_streaming_response = AsyncMock(
            side_effect=[("", [call], None), ("sunny", [], None)]
        )

        with patch.object(client, "monitor_paused_ack") as ack:
            ack.wait = AsyncMock()
            answer = await client.process_query("weather in Delhi?")

        session.call_tool.assert_awaited_once_with("forecast", {"city": "Delhi"})
        self.assertEqual(answer, "sunny")


class TestSelectToolsWithDottedServers(unittest.TestCase):
    """/tools lists each server on its own, so S1 toggles only that server."""

    def test_servers_sharing_a_prefix_are_not_merged(self):
        connector = MagicMock()
        connector.sessions = {"io.github.acme/files": {}, "io.github.acme/weather": {}}
        manager = ToolManager(console=MagicMock(), server_connector=connector)
        manager.set_available_tools(
            [_tool("io.github.acme/files.read"), _tool("io.github.acme/weather.forecast")]
        )
        manager.set_enabled_tools(
            {"io.github.acme/files.read": True, "io.github.acme/weather.forecast": True}
        )

        with patch("mcp_client_for_ollama.tools.manager.Prompt.ask", side_effect=["s1", "s"]):
            manager.select_tools()

        self.assertEqual(
            manager.get_enabled_tools(),
            {"io.github.acme/files.read": False, "io.github.acme/weather.forecast": True},
        )


if __name__ == "__main__":
    unittest.main()
