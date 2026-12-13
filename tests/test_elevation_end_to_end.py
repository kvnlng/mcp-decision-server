"""The elevation end to end: the agent's call through the host and the client to a sensitive read, the check,
the retry, the audit row, and the replayed nonce refused."""
# Test names say what they check, and pytest fixtures are used by repeating their names.
# pylint: disable=missing-function-docstring,redefined-outer-name
import base64
import hashlib
import sqlite3

import httpx2
import pytest
from conftest import ENV_TOML, free_port, serving
from fake_documents import FakeEmbedder, FakeStore
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route
from test_host import Browser
from test_oauth import AUDIENCE, Issuer as JwksIssuer, token as signed

from mcp_decision_server import client, elevation, host, host_identity, oauth, server
from mcp_decision_server.environment import load_environment
from mcp_decision_server.environment_server import build_environment_server

DOCUMENTS = '''
[documents]
password_env = "TOY_DOCUMENTS_PASSWORD"

[collections.cases]
description = "Court opinions on non-competes"
embedding_model = "toy-embed"
filters = { state = "string", year = "integer" }
'''
SENSITIVE = '\n[sensitive]\ndocument_cases = { scope = "read:cases", classification = "confidential" }\n'
CASES = [{"id": "case-a", "citation": "100 S.W.3d 1", "title": "Case A",
          "metadata": {"state": "TX", "year": 2019},
          "passages": [{"label": "1", "text": "We reform the covenant to the territory he served."}], "cites": []}]
BUILT = {"built_at": "2026-11-03T12:00:00Z", "source": "test", "model": "toy-embed", "dimensions": 26}
JWKS = JwksIssuer().jwks


def _s256(verifier):
    """The verifier's S256 challenge, as host_identity says."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class E2EIssuer:
    """The fake issuer for the whole chain: discovery and JWKS for the server, authorize and token for the host,
    whose token endpoint answers a real JWT the server checks."""

    def __init__(self, issuer_url):
        self.issuer_url = issuer_url
        self.queries, self.codes = [], {}
        self.count = 0

    def app(self):
        async def discovery(_request):
            return JSONResponse({"issuer": self.issuer_url, "jwks_uri": f"{self.issuer_url}/certs",
                                 "authorization_endpoint": f"{self.issuer_url}/authorize",
                                 "token_endpoint": f"{self.issuer_url}/token"})

        async def certs(_request):
            return JSONResponse(JWKS)

        async def authorize(request):
            query = dict(request.query_params)
            self.queries.append(query)
            self.count += 1
            self.codes[f"code{self.count}"] = (query.get("code_challenge", ""), query.get("scope", ""))
            return RedirectResponse(f"{query['redirect_uri']}?code=code{self.count}&state={query['state']}")

        async def token(request):
            form = dict(await request.form())
            if form.get("grant_type") != "refresh_token":
                held = self.codes.pop(form.get("code", ""), None)
                if held is None or _s256(form.get("code_verifier", "")) != held[0]:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                scope = held[1]
            else:
                scope = "decide"
            self.count += 1
            return JSONResponse({"access_token": signed(iss=self.issuer_url, scope=scope),
                                 "token_type": "Bearer", "expires_in": 300,
                                 "refresh_token": f"refresh{self.count}", "scope": scope})

        prefix = self.issuer_url.split("://", 1)[1].split("/", 1)[1]
        return Starlette(routes=[Route(f"/{prefix}/.well-known/openid-configuration", discovery),
                                 Route(f"/{prefix}/certs", certs),
                                 Route(f"/{prefix}/authorize", authorize),
                                 Route(f"/{prefix}/token", token, methods=["POST"])])


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
# The fixture assembles four servers, an identity, a browser and the audit; the locals are the parts.
# pylint: disable=too-many-locals
def stack(monkeypatch, tmp_path, write_environment):
    """The real chain: a sensitive environment over the fake issuer, the client proxy in front of it, and the
    host in front of that; -> (the host's address, the client's address, the issuer's address, the audit file,
    the fake, the browser)."""
    issuer_port, callback_port = free_port(), free_port()
    env_port, client_port, host_port = free_port(), free_port(), free_port()
    issuer_url = f"http://127.0.0.1:{issuer_port}/realms/clm"
    env_url = f"http://127.0.0.1:{env_port}/mcp"
    client_url = f"http://127.0.0.1:{client_port}/mcp"
    fake = E2EIssuer(issuer_url)
    audit = tmp_path / "audit.sqlite3"
    store = FakeStore()
    store.replace("cases", CASES, [], BUILT)
    env = load_environment(write_environment(ENV_TOML + DOCUMENTS + SENSITIVE), store=store,
                           embedder=FakeEmbedder())
    env_server = build_environment_server(env, auth=oauth.oauth(issuer_url, AUDIENCE, ["decide"], env_url),
                                          gate=elevation.Gate(), audit=elevation.AuditLog(audit))
    identity = host_identity.Identity(issuer_url, "decision-host", ["decide"],
                                      redirect=f"http://127.0.0.1:{callback_port}/callback")
    browser = Browser()
    monkeypatch.setattr(host.webbrowser, "open", browser.open)
    with (serving(fake.app(), issuer_port),
          serving(server.http_app(env_server, None), env_port),
          serving(client.app(env_url), client_port),
          serving(host.Host(identity, [("handbook", client_url)]).streamable_http_app(stateless_http=True,
                                                                                    host="127.0.0.1"),
                  host_port)):
        yield (f"http://127.0.0.1:{host_port}/mcp", client_url, issuer_url, audit, fake, browser)


async def call(url, name, arguments=None, token=None, nonce=None):
    """One call on a fresh connection, as the agent or the test makes it."""
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if nonce:
        headers["Elevation-Nonce"] = nonce
    async with httpx2.AsyncClient(headers=headers) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return await client.call_tool(name, arguments or {})


async def listed(url):
    """One tools/list on a fresh connection, as the agent makes it; -> the tool names."""
    async with httpx2.AsyncClient() as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return [tool.name for tool in (await client.list_tools()).tools]


@pytest.mark.anyio
async def test_the_whole_chain(stack):
    url, client_url, issuer_url, audit, fake, _browser = stack
    # The under-privileged call, seen by the test itself: the elevation object, and no data
    asked = (await call(client_url, "document_cases", {"id": "case-a"},
                        token=signed(iss=issuer_url, scope="decide"))).structured_content
    assert asked["elevation"]["scope"] == "read:cases" and asked["elevation"]["classification"] == "confidential"
    # The agent lists, and the host signs the user in with the base scopes
    assert "handbook__document_cases" in await listed(url)
    assert [(query.get("prompt"), query.get("scope")) for query in fake.queries] == [(None, "decide")]
    # The agent asks for the sensitive document; the host checks and retries, and the agent sees the document
    read = await call(url, "handbook__document_cases", {"id": "case-a"})
    assert read.structured_content["document"]["id"] == "case-a" and not read.is_error
    assert [(query.get("prompt"), query.get("scope")) for query in fake.queries] == \
        [(None, "decide"), ("login", "decide read:cases")]
    # The audit holds the read: the user, the record, the nonce and the acknowledged time
    rows = sqlite3.connect(audit).execute("SELECT * FROM reads").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == "user-1" and row[4] == "cases/case-a" and row[8] and row[10] > 0 and row[11] == "read"
    # A second call with the same nonce is refused, and the nonce is spent either way
    again = await call(client_url, "document_cases", {"id": "case-a"},
                       token=signed(iss=issuer_url, scope="decide read:cases"), nonce=row[8])
    assert again.is_error and "the elevation check did not pass" in again.content[0].text
    assert "\n" not in again.content[0].text
