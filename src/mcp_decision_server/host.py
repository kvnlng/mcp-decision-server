"""The host: one interface for the user's agent over many decision servers, and the check on a sensitive read.

The host is an MCP server over stdio: the agent starts it, as it starts a decision server. Its tools are each
client's tools prefixed with the client's name, so two implementations' same-named tools do not collide; every
call is forwarded on a fresh connection carrying the user's token, and the token is signed in on first use and
renewed once it has ended. When a read answers with the elevation object, the host shows the notice, takes the
acknowledgment, signs the user in elevated and retries once; the agent sees only the outcome, and a declined
check, a failed sign-in or a refused retry is one line, with the read not having happened.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import html
import inspect
import json
import secrets
import socket
import sys
import threading
import time
import tomllib
import webbrowser
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Route

from . import host_identity

# The timeout the host gives its clients: the framework's own (client.py)
TIMEOUT = httpx2.Timeout(30, read=300)
# How soon before a token's end it is renewed, as oauth.py's leeway
TOKEN_LEEWAY = 30
READ_ONLY = ToolAnnotations(read_only_hint=True)
_ANNOTATIONS = {"string": str, "number": float, "integer": int, "boolean": bool, "array": list, "object": dict}


def _signature(schema: dict) -> inspect.Signature:
    """A function's signature from a tool's input schema: the required parameters, then the optional ones."""
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    declared = []
    for name, spec in properties.items():
        kind = _ANNOTATIONS.get(spec.get("type") if isinstance(spec, dict) else None, Any)
        if name in required:
            declared.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=kind))
        else:
            declared.append(inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=kind))
    return inspect.Signature(declared, return_annotation=dict[str, Any])


def _one_line(result) -> str:
    """An error result's refusal as one line."""
    text = result.content[0].text if result.content else ""
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return "the client refused the call"


def _free_port() -> int:
    """A port nothing is listening on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextlib.contextmanager
def _serving(app, port: int):
    """Serve the app on 127.0.0.1:port for the block, in a thread of its own."""
    import uvicorn  # pylint: disable=import-outside-toplevel
    runner = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=runner.run, daemon=True)
    thread.start()
    while not runner.started:
        time.sleep(0.02)
    try:
        yield
    finally:
        runner.should_exit = True
        thread.join()


class _Notice:
    """The check's answer: set by the page's button, waited for by the call. The page carries a token of its
    own, so a POST from elsewhere answers nothing."""

    def __init__(self):
        self.answered = threading.Event()
        self.acknowledged = 0.0
        self.declined = False
        self.token = secrets.token_urlsafe(16)


def _notice_html(client_name: str, tool_name: str, arguments: dict, elevation: dict, token: str) -> str:
    """The notice: which client, which tool, the arguments, the classification, and that the read is logged."""
    asked = json.dumps(arguments, default=str)
    hidden = f"<input type='hidden' name='check' value='{html.escape(token)}'>"
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>A sensitive read</title></head><body>"
            f"<h1>A sensitive read is asked for</h1>"
            f"<p>The client <b>{html.escape(client_name)}</b> would read <b>{html.escape(tool_name)}</b> with "
            f"the arguments <b>{html.escape(asked)}</b>.</p>"
            f"<p>The data is classified <b>{html.escape(str(elevation.get('classification') or ''))}</b>.</p>"
            f"<p>The read is logged, and would be explained in an audit.</p>"
            f"<form method='post' action='/acknowledge'>{hidden}<button>Read it</button></form>"
            f"<form method='post' action='/decline'>{hidden}<button>Decline</button></form>"
            f"</body></html>")


def _notice_app(notice: _Notice, client_name: str, tool_name: str, arguments: dict, elevation: dict) -> Starlette:
    """The check's page: what the read is and that it is logged, with the two answers, each one POST carrying the
    page's own token, so a POST from elsewhere answers nothing."""

    async def from_the_page(request) -> bool:
        """Whether the POST carries the page's own token."""
        form = await request.form()
        return secrets.compare_digest(str(form.get("check") or ""), notice.token)

    async def page(_request):
        return HTMLResponse(_notice_html(client_name, tool_name, arguments, elevation, notice.token))

    async def acknowledge(request):
        if not await from_the_page(request):
            return HTMLResponse("<!doctype html><meta charset='utf-8'><p>This check was not yours to answer.",
                                status_code=403)
        notice.acknowledged = time.time()
        notice.answered.set()
        return HTMLResponse("<!doctype html><meta charset='utf-8'><p>The read may go ahead.")

    async def decline(request):
        if not await from_the_page(request):
            return HTMLResponse("<!doctype html><meta charset='utf-8'><p>This check was not yours to answer.",
                                status_code=403)
        notice.declined = True
        notice.answered.set()
        return HTMLResponse("<!doctype html><meta charset='utf-8'><p>The read will not happen.")

    return Starlette(routes=[Route("/", page), Route("/acknowledge", acknowledge, methods=["POST"]),
                             Route("/decline", decline, methods=["POST"])])


@contextlib.asynccontextmanager
async def _upstream(url: str, token: host_identity.Token, extra: dict | None = None):
    """A fresh connection to a client carrying the user's token and, when present, the elevation headers."""
    headers = {"Authorization": f"Bearer {token.access}"}
    headers.update(extra or {})
    async with httpx2.AsyncClient(headers=headers, timeout=TIMEOUT) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            yield client


async def _list(url: str, token: host_identity.Token):
    """The client's tools, on a fresh connection."""
    async with _upstream(url, token) as client:
        return (await client.list_tools()).tools


async def _forward(url: str, name: str, arguments: dict, token: host_identity.Token,
                   extra: dict | None = None):
    """One call on a fresh connection carrying the user's token and, when present, the elevation headers."""
    async with _upstream(url, token, extra) as client:
        return await client.call_tool(name, arguments)


class Host(MCPServer):
    """The user's host: the clients' tools under one interface, and the check on a sensitive read."""

    def __init__(self, identity: host_identity.Identity, clients: list[tuple[str, str]], **options):
        super().__init__("decision-host",
                         instructions="The user's decision servers: each client's tools, prefixed with the "
                                      "client's name. A sensitive read asks the user to check it.",
                         log_level="WARNING", **options)
        self._identity = identity
        self._clients = clients
        self._token: host_identity.Token | None = None
        self._registered = False

    async def list_tools(self):
        """The clients' tools, fetched once on the first listing and each prefixed with its client's name."""
        if not self._registered:
            await self._signed_in()
            await self._register()
        return await super().list_tools()

    async def _signed_in(self) -> host_identity.Token:
        """The user's token: the sign-in on first use, renewed once it has ended. The SDK carries no HTTP status
        through the client, so a 401 arrives as an ordinary error; the host renews before the client can refuse."""
        try:
            if self._token is None:
                self._token = await self._identity.sign_in()
            elif self._token.expires_at - time.time() <= TOKEN_LEEWAY:
                self._token = await self._identity.refresh(self._token)
        except host_identity.IdentityError as error:
            raise ToolError(f"the sign-in failed: {error}") from error
        return self._token

    async def _register(self) -> None:
        """Fetches each client's tools and registers them under its name; a client that does not answer is one
        line, and the next listing tries again."""
        token = await self._signed_in()
        for name, url in self._clients:
            try:
                found = await _list(url, token)
            except Exception as error:  # pylint: disable=broad-exception-caught
                raise ToolError(f"the client {name} did not answer: {type(error).__name__}: {error}") from error
            for tool in found:
                self.add_tool(self._forwarding(name, url, tool), name=f"{name}__{tool.name}",
                              description=tool.description or "", annotations=READ_ONLY)
        self._registered = True

    def _forwarding(self, client_name: str, url: str, tool):
        """A function forwarding one call to the client, with the tool's own parameters."""
        signature = _signature(tool.input_schema or {})

        async def forwarding(**arguments):
            return await self._call(client_name, url, tool.name, arguments)

        forwarding.__signature__ = signature
        forwarding.__annotations__ = {**{p.name: p.annotation for p in signature.parameters.values()},
                                      "return": dict[str, Any]}
        return forwarding

    async def _call(self, client_name: str, url: str, tool_name: str, arguments: dict):
        """One forwarded call: the elevation result is checked, elevated and retried, and every refusal is one
        line to the agent."""
        token = await self._signed_in()
        try:
            result = await _forward(url, tool_name, arguments, token)
        except ToolError:
            raise
        except Exception as error:  # pylint: disable=broad-exception-caught
            raise ToolError(f"the client {client_name} did not answer: {type(error).__name__}: {error}") from error
        found = result.structured_content if isinstance(result.structured_content, dict) else {}
        elevation = found.get("elevation")
        if isinstance(elevation, dict) and not result.is_error:
            return await self._elevate(client_name, url, tool_name, arguments, elevation)
        if result.is_error:
            raise ToolError(_one_line(result))
        return found

    async def _elevate(self, client_name: str, url: str, tool_name: str, arguments: dict, elevation: dict):
        """The check: the notice page and the acknowledgment, the fresh elevated sign-in, and the retry once. A
        declined check, a failed sign-in or a refused retry is one line, and the read did not happen."""
        notice = _Notice()
        port = _free_port()
        with _serving(_notice_app(notice, client_name, tool_name, arguments, elevation), port):
            webbrowser.open(f"http://127.0.0.1:{port}/")
            remaining = max(float(elevation.get("expires") or 0.0) - time.time(), 1.0)
            await asyncio.to_thread(notice.answered.wait, remaining)
            if notice.declined:
                raise ToolError(f"{client_name}:{tool_name}: the user declined the read; it did not happen")
            if not notice.answered.is_set():
                raise ToolError(f"{client_name}:{tool_name}: the check was not answered in time; "
                                "the read did not happen")
            acknowledged = notice.acknowledged
        try:
            self._token = await self._identity.sign_in(elevated=True, extra_scopes=[str(elevation["scope"])])
        except host_identity.IdentityError as error:
            raise ToolError(f"{client_name}:{tool_name}: the elevated sign-in failed: {error}") from error
        result = await _forward(url, tool_name, arguments, self._token,
                                extra={"Elevation-Nonce": str(elevation["nonce"]),
                                       "Elevation-Acknowledged": str(acknowledged)})
        if result.is_error:
            raise ToolError(_one_line(result))
        return result.structured_content if isinstance(result.structured_content, dict) else {}


def _config(path: Path) -> tuple[host_identity.Identity, list[tuple[str, str]]]:
    """The host's file: the [identity] table and the [[client]] entries; raises ValueError naming the setting."""
    try:
        with open(path, "rb") as file:
            table = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{path}: cannot read the host file: {type(error).__name__}") from error
    identity = table.get("identity")
    if not isinstance(identity, dict) or not isinstance(identity.get("issuer"), str) \
            or not identity["issuer"].strip():
        raise ValueError(f"{path}: identity.issuer: must be text")
    client_id = identity.get("client_id", "decision-host")
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError(f"{path}: identity.client_id: must be text")
    scopes = identity.get("scopes") or []
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise ValueError(f"{path}: identity.scopes: must be a list of text")
    clients = table.get("client")
    if not isinstance(clients, list) or not clients:
        raise ValueError(f"{path}: needs at least one [[client]] with a name and a url")
    found, seen = [], set()
    for client in clients:
        if not isinstance(client, dict):
            raise ValueError(f"{path}: each [[client]] is a table with a name and a url")
        name, url = client.get("name"), client.get("url")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{path}: client.name: must be text")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError(f"{path}: client.url: must be an http or https address")
        if name.strip() in seen:
            raise ValueError(f"{path}: client.name: {name.strip()} is named twice; each client's tools carry "
                             "the client's name")
        seen.add(name.strip())
        found.append((name.strip(), url.strip()))
    check = host_identity.Identity(identity["issuer"].strip(), client_id.strip(), scopes)
    return check, found


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point; returns the process exit code. Messages go to stderr."""
    parser = argparse.ArgumentParser(description="The user's host: one interface over many decision servers.")
    parser.add_argument("file", metavar="FILE", help="the host's TOML file")
    args = parser.parse_args(argv)
    try:
        identity, clients = _config(Path(args.file))
    except (ValueError, host_identity.IdentityError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    Host(identity, clients).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
