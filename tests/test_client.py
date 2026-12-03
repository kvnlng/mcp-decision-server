"""Tests for the client: a thin proxy that carries the caller's headers to its server."""
# Test names say what they check, and pytest fixtures are used by repeating their names.
# pylint: disable=missing-function-docstring,redefined-outer-name
from typing import Any

import httpx2
import pytest
from conftest import free_port, serving
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer

from mcp_decision_server import client


def upstream(saw):
    """An upstream with two tools, one of which answers the elevation shape; `saw` records each request's headers."""
    server = MCPServer("upstream", log_level="WARNING")

    @server.tool()
    def suppliers() -> dict[str, Any]:
        return {"rows": [{"id": "S1"}]}

    @server.tool()
    def asked() -> dict[str, Any]:
        return {"elevation": {"nonce": "n1", "expires": 1.0, "scope": "read:x", "classification": "c"}}

    app = server.streamable_http_app(stateless_http=True, host="127.0.0.1")

    async def recording(scope, receive, send):
        if scope["type"] == "http":
            saw.append({key.decode(): value.decode() for key, value in scope["headers"]})
        await app(scope, receive, send)
    return recording


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def proxied():
    """The proxy in front of the stub upstream; -> (the proxy's address, the upstream's seen headers)."""
    saw = []
    upstream_port, proxy_port = free_port(), free_port()
    upstream_url = f"http://127.0.0.1:{upstream_port}/mcp"
    with serving(upstream(saw), upstream_port), serving(client.app(upstream_url), proxy_port):
        yield f"http://127.0.0.1:{proxy_port}/mcp", saw


async def call(url, name, arguments=None, headers=None):
    async with httpx2.AsyncClient(headers=headers or {}) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return await client.call_tool(name, arguments or {})


@pytest.mark.anyio
async def test_the_tools_are_the_upstreams(proxied):
    url, _saw = proxied
    async with httpx2.AsyncClient() as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            tools = (await client.list_tools()).tools
    assert sorted(tool.name for tool in tools) == ["asked", "suppliers"]


@pytest.mark.anyio
async def test_a_call_is_forwarded_with_the_callers_headers(proxied):
    url, saw = proxied
    result = await call(url, "suppliers", headers={"Authorization": "Bearer t1", "Elevation-Nonce": "n1",
                                                   "Elevation-Acknowledged": "123.5"})
    assert result.structured_content["rows"][0]["id"] == "S1"
    forwarded = [seen for seen in saw if "authorization" in seen][-1]
    assert forwarded["authorization"] == "Bearer t1"
    assert forwarded["elevation-nonce"] == "n1" and forwarded["elevation-acknowledged"] == "123.5"


@pytest.mark.anyio
async def test_an_elevation_result_passes_through_unchanged(proxied):
    url, _saw = proxied
    result = await call(url, "asked")
    assert result.structured_content == {"elevation": {"nonce": "n1", "expires": 1.0, "scope": "read:x",
                                                       "classification": "c"}}


@pytest.mark.anyio
async def test_an_unknown_tool_is_the_upstreams_refusal(proxied):
    url, _saw = proxied
    result = await call(url, "nope")
    assert result.is_error and "nope" in result.content[0].text


def test_the_config_is_checked(tmp_path, capsys):
    (tmp_path / "c.toml").write_text('[client]\nname = "x"\n')
    assert client.main([str(tmp_path / "c.toml")]) == 2
    assert "server" in capsys.readouterr().err
    (tmp_path / "c.toml").write_text('[client]\nserver = "http://127.0.0.1:1/mcp"\n')
    assert client.main([str(tmp_path / "c.toml")]) == 2
    assert "name" in capsys.readouterr().err
