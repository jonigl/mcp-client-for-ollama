"""A call to a tool that does not exist must still be answered.

Models, small ones especially, sometimes call a tool they were never given.
OpenAI-compatible providers reject a request in which a tool call has no tool
message, so leaving the call unanswered ends the whole query with an error.
"""

import copy
import unittest
from unittest.mock import AsyncMock, MagicMock

from mcp import Tool

from mcp_client_for_ollama.client import MCPClient


def _call(call_id, name):
    return {"id": call_id, "function": {"name": name, "arguments": "{}"}}


class TestUnknownToolCall(unittest.IsolatedAsyncioTestCase):
    """The follow-up request answers every tool call of the previous turn."""

    def setUp(self):
        self.client = MCPClient()
        self.client.console = MagicMock()
        self.client.tool_display_manager = MagicMock()
        self.client.hil_manager.set_enabled(False)
        self.client.monitor_paused_ack = MagicMock(wait=AsyncMock())
        self.client.supports_thinking_mode = AsyncMock(return_value=False)
        self.client.supports_vision = AsyncMock(return_value=False)
        self.client.model_manager.get_current_model = MagicMock(return_value="a-model")
        self.client.tool_manager.get_enabled_tool_objects = MagicMock(
            return_value=[Tool(name="time.now", description="", inputSchema={"type": "object"})]
        )
        self.session = MagicMock()
        self.session.call_tool = AsyncMock(
            return_value=MagicMock(content=[MagicMock(type="text", text="noon")], structured_content=None)
        )
        self.client.sessions = {"time": {"session": self.session, "tools": []}}
        self.requests = []
        self.client.llm.acompletion = AsyncMock(side_effect=self._record_request)

    async def _record_request(self, **kwargs):
        # process_query keeps appending to the same list, so keep a copy
        self.requests.append(copy.deepcopy(kwargs["messages"]))

    async def _run(self, tool_calls):
        self.client.streaming_manager.process_streaming_response = AsyncMock(
            side_effect=[("", tool_calls, None), ("done", [], None)]
        )
        answer = await self.client.process_query("what time is it?")
        self.assertEqual(answer, "done")
        return [m for m in self.requests[1] if m["role"] == "tool"]

    async def test_name_without_a_server(self):
        answers = await self._run([_call("call_1", "get_time")])

        self.assertEqual([a["tool_call_id"] for a in answers], ["call_1"])
        self.assertIn("Unknown tool get_time", answers[0]["content"])

    async def test_name_with_an_unknown_server(self):
        answers = await self._run([_call("call_1", "clock.now")])

        self.assertEqual([a["tool_call_id"] for a in answers], ["call_1"])
        self.assertIn("Unknown tool clock.now", answers[0]["content"])

    async def test_the_other_calls_of_the_turn_still_run(self):
        answers = await self._run([_call("call_1", "get_time"), _call("call_2", "time_now")])

        self.assertEqual([a["tool_call_id"] for a in answers], ["call_1", "call_2"])
        self.assertEqual(answers[1]["content"], "noon")
        self.session.call_tool.assert_awaited_once_with("now", {})


if __name__ == "__main__":
    unittest.main()
