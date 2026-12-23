"""A message that starts with '@' but names no resource is an ordinary query."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from mcp_client_for_ollama.client import MCPClient


class TestAtSignQueries(unittest.IsolatedAsyncioTestCase):
    """What chat_loop does with input in the '@' namespace."""

    def setUp(self):
        self.client = MCPClient()
        self.client.console = MagicMock()
        self.client.clear_console = MagicMock()
        self.client.display_check_for_updates = AsyncMock()
        self.client.model_manager.fetch_capabilities = AsyncMock(return_value=[])
        self.client.resource_manager.get_known_uris = MagicMock(return_value={"server://info"})
        self.client._handle_inline_resources = AsyncMock()
        self.client._process_query_with_monitoring = AsyncMock()

    async def _type(self, text):
        self.client.get_user_input = AsyncMock(side_effect=[text, "/quit"])
        await self.client.chat_loop()

    async def test_query_starting_with_a_mention_reaches_the_model(self):
        query = "@alice asks for a summary of the release notes"
        await self._type(query)

        self.client._process_query_with_monitoring.assert_awaited_once_with(query)
        self.client._handle_inline_resources.assert_not_awaited()

    async def test_resource_reference_is_still_read(self):
        await self._type("@server://info what is this?")

        self.client._handle_inline_resources.assert_awaited_once()
        self.client._process_query_with_monitoring.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
