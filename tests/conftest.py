"""Shared fixtures for the test suite."""

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.output import DummyOutput

from mcp_client_for_ollama.utils import server_logs

_app_session = None


def pytest_configure(config):
    """Give prompt_toolkit an output that needs no terminal.

    MCPClient builds a PromptSession, and on Windows prompt_toolkit's default
    output requires a real console: without one (an IDE, CI, a redirected
    stdout) it raises NoConsoleScreenBufferError. Some test modules create a
    client at import time, so this has to be in place before collection.
    """
    global _app_session
    _app_session = create_app_session(output=DummyOutput())
    _app_session.__enter__()


def pytest_unconfigure(config):
    if _app_session is not None:
        _app_session.__exit__(None, None, None)


@pytest.fixture(autouse=True)
def isolate_server_logs(tmp_path_factory, monkeypatch):
    """Keep server log files out of the user's real ~/.config/ollmcp/logs.

    Any test that opens a connection builds a ServerLogSink, which creates its
    session directory and prunes the older ones. Without this, running the
    suite writes into the user's log directory and deletes the logs of their
    past ollmcp sessions.
    """
    monkeypatch.setattr(server_logs, "SERVER_LOG_DIR", str(tmp_path_factory.mktemp("logs")))
