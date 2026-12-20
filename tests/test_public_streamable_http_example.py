"""Offline unit tests for the public Streamable HTTP MCP server example."""

from __future__ import annotations

import importlib.util
import json
import pathlib
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
EXAMPLE_DIR = REPO_ROOT / "examples" / "streamable-http-public"
HELPER_PATH = EXAMPLE_DIR / "check_public_streamable_http.py"


def _load_helper_module():
    spec = importlib.util.spec_from_file_location("check_public_streamable_http", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_servers_json_normalizes_to_streamable_http():
    helper = _load_helper_module()
    servers = helper.load_normalized_servers(EXAMPLE_DIR / "servers.json")

    assert len(servers) == 1
    server = servers[0]
    assert server["name"] == "battle-training"
    assert server["type"] == "streamable_http"
    assert server["url"] == "https://api.battle.training/mcp"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.battle.training/mcp",
        "file:///etc/passwd",
        "https://",
        "not-a-url",
    ],
)
def test_validate_https_url_rejects_non_https(bad_url):
    helper = _load_helper_module()
    with pytest.raises(ValueError, match="https://"):
        helper.validate_https_url(bad_url)


def test_filter_allowed_tools_enforces_read_only_policy():
    helper = _load_helper_module()
    sample_tools = [
        {"name": "get_started"},
        {"name": "get_rules"},
        {"name": "whoami"},
        {"name": "create_account"},
        {"name": "create_bot"},
        {"name": "set_bot_x"},
    ]

    allowed, blocked = helper.filter_allowed_tools(sample_tools)

    assert [t["name"] for t in allowed] == ["get_started", "get_rules", "whoami"]
    assert [t["name"] for t in blocked] == ["create_account", "create_bot", "set_bot_x"]


def test_probe_tools_list_parses_sse_streamable_http_response():
    helper = _load_helper_module()
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {"name": "get_started", "description": "Read-only onboarding"},
                {"name": "create_bot", "description": "Mutating action"},
            ]
        },
    }
    sse_body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode("utf-8")

    mock_resp = MagicMock()
    mock_resp.read.return_value = sse_body
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        tools = helper.probe_tools_list("https://api.battle.training/mcp")

    mock_urlopen.assert_called_once()
    assert [t["name"] for t in tools] == ["get_started", "create_bot"]
