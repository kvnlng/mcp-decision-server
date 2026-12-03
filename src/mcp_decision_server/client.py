"""The client: a thin proxy in front of one decision server.

The host talks to the client over Streamable HTTP, as to the server. For each request the proxy opens a fresh
connection to its server carrying that request's Authorization header and, when present, the elevation headers,
and closes it when the answer is back: stateless end to end, so a header is always the one from the call it
belongs to. The proxy verifies no token and holds no state: the server decides, and an upstream failure is
passed through as its one line.
"""
from __future__ import annotations

import argparse
import contextlib
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR

from .connection import is_local

# The timeout the proxy gives its server: the framework's own (connection.py)
TIMEOUT = httpx2.Timeout(30, read=300)
# The headers that belong to the call: the caller's token, and the elevation's, when present
HEADERS = ("authorization", "elevation-nonce", "elevation-acknowledged")


def _headers(ctx) -> dict[str, str]:
    """This request's headers for the server: the caller's token and, when present, the elevation headers."""
    raw = getattr(getattr(ctx, "request", None), "headers", None) or {}
    return {name: raw[name] for name in HEADERS if name in raw}


@contextlib.asynccontextmanager
async def _upstream(url: str, headers: dict[str, str]):
    """A fresh connection to the server for one request, closed when the answer is back."""
    async with httpx2.AsyncClient(headers=headers, timeout=TIMEOUT) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            yield client


def app(upstream_url: str, name: str = "client", host: str = "127.0.0.1"):
    """The proxy's ASGI app: the server's read surface, each request forwarded on a fresh connection; the
    server's answer is the proxy's answer, and a server that cannot be reached is one line."""

    def forward(call):
        async def handler(ctx, params):
            try:
                async with _upstream(upstream_url, _headers(ctx)) as upstream:
                    return await call(upstream, params)
            except MCPError:
                raise
            except Exception as error:  # pylint: disable=broad-exception-caught
                raise MCPError(INTERNAL_ERROR, f"the server at {upstream_url} did not answer: "
                                               f"{type(error).__name__}: {error}") from error
        return handler

    server = Server(name,
                    on_list_tools=forward(lambda upstream, _params: upstream.list_tools()),
                    on_call_tool=forward(lambda upstream, params:
                                         upstream.call_tool(params.name, params.arguments or {})),
                    on_list_resources=forward(lambda upstream, _params: upstream.list_resources()),
                    on_list_resource_templates=forward(lambda upstream, _params:
                                                       upstream.list_resource_templates()),
                    on_read_resource=forward(lambda upstream, params: upstream.read_resource(params.uri)),
                    on_list_prompts=forward(lambda upstream, _params: upstream.list_prompts()),
                    on_get_prompt=forward(lambda upstream, params:
                                          upstream.get_prompt(params.name, params.arguments or {})))
    return server.streamable_http_app(stateless_http=True, host=host)


def _config(path: Path) -> tuple[str, str]:
    """The [client] table: the proxy's name and its server's address; raises ValueError naming the setting."""
    try:
        with open(path, "rb") as file:
            table = tomllib.load(file).get("client")
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"{path}: cannot read the client file: {type(error).__name__}") from error
    if not isinstance(table, dict):
        raise ValueError(f"{path}: needs a [client] table")
    name, server = table.get("name"), table.get("server")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{path}: client.name: must be text")
    if not isinstance(server, str) or not server.startswith(("http://", "https://")):
        raise ValueError(f"{path}: client.server: must be an http or https address")
    return name, server


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point; returns the process exit code. Messages go to stderr."""
    parser = argparse.ArgumentParser(description="A thin proxy in front of one decision server, for the host.")
    parser.add_argument("file", metavar="FILE", help="the client's TOML file")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    args = parser.parse_args(argv)
    try:
        name, upstream_url = _config(Path(args.file))
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if upstream_url.startswith("http://") and not is_local(urlsplit(upstream_url).hostname or ""):
        print(f"warning: the server at {upstream_url} is plain http on another computer: the caller's token "
              "crosses the network unencrypted; put TLS in front", file=sys.stderr)
    import uvicorn  # pylint: disable=import-outside-toplevel
    print(f"Proxying {name} at http://{args.host}:{args.port}/mcp, to {upstream_url}", file=sys.stderr)
    uvicorn.run(app(upstream_url, name, args.host), host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
