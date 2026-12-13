"""Tests for the host: the clients' tools prefixed and aggregated, the forwarded call, and the elevation check."""
# Test names say what they check, and pytest fixtures are used by repeating their names.
# pylint: disable=missing-function-docstring,redefined-outer-name
import contextvars
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import httpx2
import pytest
from conftest import free_port, serving
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from test_host_identity import Issuer

from mcp_decision_server import host
from mcp_decision_server import host_identity

NONCE = contextvars.ContextVar("host_test_nonce", default=None)


def _middleware(saw):
    """Records each request's headers and takes its Elevation-Nonce for the tools, as the server's does."""
    async def middleware(ctx, call_next):
        headers = getattr(getattr(ctx, "request", None), "headers", None) or {}
        saw.append(dict(headers.items()))
        token = NONCE.set(headers.get("Elevation-Nonce"))
        try:
            return await call_next(ctx)
        finally:
            NONCE.reset(token)
    return middleware


def client_app(name, saw, settings):
    """A fake client: two tools, `asked` answering the elevation shape until it sees the nonce, then data;
    with `settings` holding refuse, it refuses the nonce instead."""
    server = MCPServer(name, log_level="WARNING", middleware=[_middleware(saw)])

    @server.tool()
    def suppliers() -> dict[str, Any]:
        return {"rows": [{"id": "S1"}]}

    @server.tool()
    def asked(product: str) -> dict[str, Any]:
        nonce = NONCE.get()
        if nonce is None:
            return {"elevation": {"nonce": "n1", "expires": time.time() + 300, "scope": "read:x",
                                  "classification": "confidential"}}
        if settings.get("refuse") or nonce != "n1":
            raise ToolError("asked: the elevation check did not pass; ask again")
        return {"rows": [{"id": "P1", "product": product}]}

    return server.streamable_http_app(stateless_http=True, host="127.0.0.1")


class Browser:
    """What the browser does: the check page is read and answered with the page's own token, the authorize URL is
    followed."""

    def __init__(self):
        self.decide = "ack"
        self.pages = []

    def open(self, url):
        parts = urlsplit(url)
        if parts.path == "/":
            with httpx.Client() as http:
                page = http.get(url).text
                self.pages.append(page)
                check = re.search(r"name='check' value='([^']*)'", page).group(1)
                http.post(url + ("acknowledge" if self.decide == "ack" else "decline"), data={"check": check})
        else:
            with httpx.Client(follow_redirects=True) as http:
                http.get(url)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def hosted(monkeypatch):
    """A host over two fake clients and the fake issuer, the browser answered without one;
    -> (the host's address, the two clients' seen headers, the issuer, the browser, the settings)."""
    issuer_port, callback_port = free_port(), free_port()
    first_port, second_port, host_port = free_port(), free_port(), free_port()
    issuer = Issuer()
    issuer_url = f"http://127.0.0.1:{issuer_port}/realms/clm"
    first_saw, second_saw, settings = [], [], {}
    browser = Browser()
    monkeypatch.setattr(host.webbrowser, "open", browser.open)
    clients = [("first", f"http://127.0.0.1:{first_port}/mcp"), ("second", f"http://127.0.0.1:{second_port}/mcp")]
    identity = host_identity.Identity(issuer_url, "decision-host", ["decide"],
                                      redirect=f"http://127.0.0.1:{callback_port}/callback")
    with (serving(client_app("first", first_saw, settings), first_port),
          serving(client_app("second", second_saw, settings), second_port),
          serving(issuer.app(issuer_url), issuer_port),
          serving(host.Host(identity, clients).streamable_http_app(stateless_http=True, host="127.0.0.1"),
                  host_port)):
        yield f"http://127.0.0.1:{host_port}/mcp", (first_saw, second_saw), issuer, browser, settings


async def listed(url):
    """One tools/list on a fresh connection, as an agent makes it; -> the tool names."""
    async with httpx2.AsyncClient() as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return [tool.name for tool in (await client.list_tools()).tools]


async def call(url, name, arguments=None):
    """One tools/call on a fresh connection, as an agent makes it."""
    async with httpx2.AsyncClient() as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return await client.call_tool(name, arguments or {})


@pytest.mark.anyio
async def test_the_tools_are_the_clients_tools_prefixed(hosted):
    url, _saws, _issuer, _browser, _settings = hosted
    assert sorted(await listed(url)) == ["first__asked", "first__suppliers",
                                         "second__asked", "second__suppliers"]


@pytest.mark.anyio
async def test_a_plain_call_forwards_the_users_token(hosted):
    url, (saw, _second), _issuer, _browser, _settings = hosted
    await listed(url)
    result = await call(url, "first__suppliers")
    assert result.structured_content["rows"][0]["id"] == "S1"
    seen = [row for row in saw if "authorization" in row][-1]
    assert seen["authorization"] == "Bearer access1"


@pytest.mark.anyio
async def test_an_elevation_is_checked_and_retried(hosted):
    url, (saw, _second), issuer, browser, _settings = hosted
    await listed(url)
    result = await call(url, "first__asked", {"product": "P1"})
    assert result.structured_content == {"rows": [{"id": "P1", "product": "P1"}]}
    # The page said which client, which tool, the arguments and the classification, and that the read is logged
    page = browser.pages[0]
    for word in ("first", "asked", "P1", "confidential", "logged", "audit"):
        assert word in page
    # The retry carried the new token, the nonce and the acknowledged time
    retry = [row for row in saw if "elevation-nonce" in row][-1]
    assert retry["authorization"] == "Bearer access2" and retry["elevation-nonce"] == "n1"
    assert float(retry["elevation-acknowledged"]) > 0
    # The elevated sign-in asked for a fresh login with the elevation's scope
    query = issuer.queries[-1]
    assert query["prompt"] == "login" and query["scope"] == "decide read:x"


@pytest.mark.anyio
async def test_a_declined_check_reads_nothing(hosted):
    url, (saw, _second), issuer, browser, _settings = hosted
    browser.decide = "decline"
    await listed(url)
    result = await call(url, "first__asked", {"product": "P1"})
    assert result.is_error and "declined" in result.content[0].text
    assert not [row for row in saw if "elevation-nonce" in row]
    assert len(issuer.queries) == 1 and "prompt" not in issuer.queries[0]


@pytest.mark.anyio
async def test_a_refused_retry_is_one_line(hosted):
    url, _saws, _issuer, _browser, settings = hosted
    settings["refuse"] = True
    await listed(url)
    result = await call(url, "first__asked", {"product": "P1"})
    assert result.is_error and "the elevation check did not pass" in result.content[0].text
    assert "\n" not in result.content[0].text and result.structured_content is None


def test_the_check_page_answers_only_with_its_token():
    """The two answers carry a token of the page's own: a POST without it is refused and answers nothing."""
    # pylint: disable-next=protected-access
    from starlette.testclient import TestClient
    # pylint: disable-next=protected-access
    notice = host._Notice()
    # pylint: disable-next=protected-access
    app = host._notice_app(notice, "first", "asked", {"product": "P1"}, {"classification": "confidential"})
    with TestClient(app) as client:
        check = re.search(r"name='check' value='([^']*)'", client.get("/").text).group(1)
        assert client.post("/acknowledge", data={"check": "not the page's"}).status_code == 403
        assert client.post("/decline", data={"check": ""}).status_code == 403
        assert not notice.answered.is_set()
        assert client.post("/acknowledge", data={"check": check}).status_code == 200
    assert notice.answered.is_set() and notice.acknowledged > 0


def test_the_config_is_checked(tmp_path, capsys):
    path = tmp_path / "h.toml"
    good = '[identity]\nissuer = "https://login.example.test/realms/clm"\n'
    path.write_text(good + '[[client]]\nname = "a"\n')
    assert host.main([str(path)]) == 2
    assert "url" in capsys.readouterr().err
    path.write_text(good + '[[client]]\nurl = "http://127.0.0.1:1/mcp"\n')
    assert host.main([str(path)]) == 2
    assert "name" in capsys.readouterr().err
    path.write_text('[[client]]\nname = "a"\nurl = "http://127.0.0.1:1/mcp"\n')
    assert host.main([str(path)]) == 2
    assert "issuer" in capsys.readouterr().err
    path.write_text(good + '[[client]]\nname = "a"\nurl = "http://127.0.0.1:1/mcp"\n\n'
                    '[[client]]\nname = "a"\nurl = "http://127.0.0.1:2/mcp"\n')
    assert host.main([str(path)]) == 2
    assert "twice" in capsys.readouterr().err
