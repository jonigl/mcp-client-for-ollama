"""Tests for ollmcp's own log file."""

import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from mcp_client_for_ollama.utils import client_logs


class TestClientLog(unittest.TestCase):
    """The client's warnings land in the session log instead of on screen."""

    def setUp(self):
        # Created before `restore` is registered, so it is removed after the
        # log handler is closed: Windows cannot delete a file that is open.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        handlers_before = list(client_logs.logger.handlers)
        path_before = client_logs._active_log_path

        def restore():
            for handler in client_logs.logger.handlers[len(handlers_before):]:
                handler.close()
            client_logs.logger.handlers = handlers_before
            client_logs._active_log_path = path_before

        self.addCleanup(restore)

    def test_records_go_to_the_session_log_file(self):
        with patch.object(client_logs, "session_log_dir", return_value=self.tmp), patch.object(
            client_logs, "prune_old_sessions"
        ):
            client_logs.start_client_log()
            logging.getLogger("mcp_client_for_ollama.utils.streaming").warning("boom")
            with open(client_logs.client_log_path(), encoding="utf-8") as log_file:
                content = log_file.read()

        self.assertIn("WARNING mcp_client_for_ollama.utils.streaming: boom", content)

    def test_old_session_directories_are_pruned_on_every_run(self):
        # Runs that connect no server never build a log sink, so this is the
        # only chance to clean up after them.
        with patch.object(client_logs, "session_log_dir", return_value=self.tmp), patch.object(
            client_logs, "prune_old_sessions"
        ) as prune:
            client_logs.start_client_log()

        prune.assert_called_once()

    def test_unwritable_log_directory_is_not_fatal(self):
        handlers_before = list(client_logs.logger.handlers)
        # A directory under a regular file cannot be created on any OS
        # ("/dev/null/nope" is creatable on Windows, as C:\\dev\\null\\nope).
        not_a_dir = os.path.join(self.tmp, "file")
        open(not_a_dir, "w").close()
        with patch.object(client_logs, "session_log_dir", return_value=os.path.join(not_a_dir, "nope")):
            client_logs.start_client_log()

        self.assertEqual(client_logs.logger.handlers, handlers_before)
        # Nothing is being recorded, so there is no file to point anyone at.
        self.assertIsNone(client_logs.client_log_path())


if __name__ == "__main__":
    unittest.main()
