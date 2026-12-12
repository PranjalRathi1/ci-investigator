"""The MCP server over streamable HTTP, in process: an MCP client lists and calls the tools;
requests without the bearer token get 401. No network: GitHub is faked."""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.config import ALL_KEYS, DEV_MCP_INTERNAL_TOKEN, ConfigError, Settings, mcp_internal_token
from app.mcp_server.log_cache import LogCache
from app.mcp_server.server import create_mcp_server, mount_mcp
from tests.fake_github import OWNER, REPO, FakeGitHub

TOKEN = "test-mcp-token"
TOOL_NAMES = {"get_failed_run_summary", "get_log_excerpt", "compare_commits", "get_file_snippet",
              "get_test_history"}


def mcp_app() -> tuple[FastAPI, object]:
    fake = FakeGitHub()
    fake.files[("shop/pricing.py", "main")] = "def calculate_tax(amount):\n    return amount * 0.2\n"
    server = create_mcp_server(lambda: fake, LogCache())
    app = FastAPI()
    mount_mcp(app, server, TOKEN)
    return app, server


def test_mcp_client_lists_all_tools_and_calls_one():
    app, server = mcp_app()

    async def scenario():
        async with server.session_manager.run():
            http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Authorization": f"Bearer {TOKEN}"})
            async with (http, streamable_http_client("http://test/mcp", http_client=http) as (read, write, _),
                        ClientSession(read, write) as client):
                await client.initialize()
                listed = await client.list_tools()
                snippet = await client.call_tool("get_file_snippet", {
                    "owner": OWNER, "repo": REPO, "path": "shop/pricing.py", "ref": "main",
                    "symbol": "calculate_tax"})
                invalid = await client.call_tool("get_failed_run_summary", {
                    "owner": OWNER, "repo": REPO, "run_id": -1})
                return listed, snippet, invalid

    listed, snippet, invalid = asyncio.run(scenario())

    tools = {tool.name: tool for tool in listed.tools}
    assert set(tools) == TOOL_NAMES
    for tool in tools.values():
        assert tool.description
        assert tool.inputSchema["type"] == "object"
        assert tool.inputSchema["additionalProperties"] is False
        assert {"owner", "repo"} <= set(tool.inputSchema["properties"])
        assert tool.annotations.readOnlyHint is True
    assert set(tools["get_failed_run_summary"].inputSchema["required"]) == {"owner", "repo", "run_id"}
    assert tools["get_failed_run_summary"].inputSchema["properties"]["run_id"]["exclusiveMinimum"] == 0
    assert tools["get_log_excerpt"].inputSchema["properties"]["max_lines"]["maximum"] == 200
    assert tools["get_test_history"].inputSchema["properties"]["limit"]["maximum"] == 30

    assert snippet.isError is False
    body = json.loads(snippet.content[0].text)
    assert body["data"]["symbol"]["start_line"] == 1
    assert "def calculate_tax" in body["untrusted_content"]["code"]

    assert invalid.isError is True
    assert json.loads(invalid.content[0].text)["error"]["code"] == "invalid_input"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN},
                                     {"Authorization": f"Basic {TOKEN}"}])
def test_mcp_without_the_bearer_token_gets_401(headers):
    app, _server = mcp_app()  # the gate answers before the MCP layer, so no session manager needed

    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    response = asyncio.run(post())
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_main_app_mounts_mcp_behind_the_token(main):
    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            return await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert asyncio.run(post()).status_code == 401


# ------------------------------------------------------------------ MCP_INTERNAL_TOKEN

@pytest.fixture
def clean_env(monkeypatch, no_env_file):
    for key in (*ALL_KEYS, "RENDER"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_mcp_token_defaults_to_dev_token_locally(clean_env):
    assert mcp_internal_token(Settings()) == DEV_MCP_INTERNAL_TOKEN


def test_mcp_token_is_required_in_production(clean_env):
    clean_env.setenv("RENDER", "true")
    with pytest.raises(ConfigError, match="MCP_INTERNAL_TOKEN"):
        mcp_internal_token(Settings())
    assert mcp_internal_token(Settings(mcp_internal_token="s3cret")) == "s3cret"
