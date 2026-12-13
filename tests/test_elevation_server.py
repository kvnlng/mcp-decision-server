"""Tests for the gate on a sensitive read: the elevation result, the checked retry, and the audit log."""
# Test names say what they check, and pytest fixtures are used by repeating their names.
# pylint: disable=missing-function-docstring,redefined-outer-name
import json
import sqlite3
import time

import httpx2
import pytest
from conftest import ENV_FUNCTIONS, ENV_TOML, free_port, serving
from fake_documents import FakeStore
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from test_oauth import AUDIENCE, ISSUER, Issuer, token

from mcp_decision_server import elevation
from mcp_decision_server import oauth
from mcp_decision_server import server
from mcp_decision_server.environment import load_environment
from mcp_decision_server.environment_server import build_environment_server

SENSITIVE = (ENV_TOML + '\n[sensitive]\n'
             'query_suppliers = { scope = "read:suppliers", classification = "confidential" }\n')
BASE = "openid decide"
ELEVATED = "openid decide read:suppliers"
# A collection of documents, so a document tool and the resource standing for it are offered
DOCUMENTS = '''
[documents]
password_env = "TOY_DOCUMENTS_PASSWORD"

[collections.cases]
description = "Court opinions on non-competes"
embedding_model = "toy-embed"
filters = { state = "string", year = "integer" }
'''
CASES = [{"id": "case-a", "citation": "100 S.W.3d 1", "title": "Case A",
          "metadata": {"state": "TX", "year": 2019},
          "passages": [{"label": "1", "text": "We reform the covenant to the territory he served."}], "cites": []}]
BUILT = {"built_at": "2026-11-03T12:00:00Z", "source": "test", "model": "toy-embed", "dimensions": 26}
SENSITIVE_DOC = '\n[sensitive]\ndocument_cases = { scope = "read:cases", classification = "confidential" }\n'
ELEVATED_DOC = "openid decide read:cases"


def _serve(path, gate, audit, store=None):
    """The environment at `path` over HTTP with the test issuer, `gate` and `audit`; `store` replaces the
    document store; -> (url, app, port)."""
    port = free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    auth = oauth.oauth(ISSUER, AUDIENCE, ["decide"], url, fetch=Issuer().fetch)
    env_server = build_environment_server(load_environment(path, store=store), auth=auth, gate=gate, audit=audit)
    return url, server.http_app(env_server, None), port


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gated(write_environment, tmp_path):
    """A sensitive environment served over HTTP; -> (url, gate, audit file)."""
    audit = tmp_path / "audit.sqlite3"
    gate = elevation.Gate()
    url, app, port = _serve(write_environment(SENSITIVE), gate, elevation.AuditLog(audit))
    with serving(app, port):
        yield url, gate, audit


async def call(url, tok, extra=None, tool="query_suppliers", arguments=None):
    """One call on a fresh connection, as the host makes each: the token, plus `extra`'s headers."""
    headers = {"Authorization": f"Bearer {tok}"}
    if extra:
        headers.update(extra)
    async with httpx2.AsyncClient(headers=headers) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return await client.call_tool(tool, arguments or {"product": "P1"})


def rows(audit):
    return sqlite3.connect(audit).execute("SELECT * FROM reads").fetchall()


@pytest.mark.anyio
async def test_an_under_privileged_call_gets_the_elevation_result(gated):
    url, _gate, audit = gated
    result = await call(url, token(scope=BASE))
    asked = result.structured_content["elevation"]
    assert asked["scope"] == "read:suppliers" and asked["classification"] == "confidential"
    assert asked["nonce"] and asked["expires"] > time.time()
    assert rows(audit) == []


@pytest.mark.anyio
async def test_the_retry_with_the_nonce_and_elevated_token_reads(gated):
    url, _gate, audit = gated
    asked = (await call(url, token(scope=BASE))).structured_content["elevation"]
    read = await call(url, token(scope=ELEVATED),
                      extra={"Elevation-Nonce": asked["nonce"], "Elevation-Acknowledged": "123.5"})
    assert read.structured_content["rows"][0]["id"] == "S1"
    found = rows(audit)
    assert len(found) == 1
    row = found[0]
    # user, client_id, tool, (arg_hash, record, version), classification, scope, nonce, (iat), ack, outcome
    assert (row[0], row[1], row[2], row[6], row[7], row[8], row[10], row[11]) == \
        ("user-1", "databricks", "query_suppliers", "confidential", "read:suppliers", asked["nonce"], 123.5, "read")


@pytest.mark.anyio
async def test_a_replayed_nonce_is_refused_and_consumed(gated):
    url, _gate, audit = gated
    asked = (await call(url, token(scope=BASE))).structured_content["elevation"]
    extra = {"Elevation-Nonce": asked["nonce"]}
    assert (await call(url, token(scope=ELEVATED), extra=extra)).structured_content["rows"][0]["id"] == "S1"
    again = await call(url, token(scope=ELEVATED), extra=extra)
    assert again.is_error and "the elevation check did not pass" in again.content[0].text
    assert [row[11] for row in rows(audit)] == ["read", "refused"]


@pytest.mark.anyio
async def test_a_nonce_is_the_issuer_users_only(gated):
    url, _gate, _audit = gated
    asked = (await call(url, token(scope=BASE))).structured_content["elevation"]
    other = await call(url, token(scope=ELEVATED, sub="user-2"), extra={"Elevation-Nonce": asked["nonce"]})
    assert other.is_error and "the elevation check did not pass" in other.content[0].text


@pytest.mark.anyio
async def test_an_expired_nonce_is_refused(write_environment, tmp_path):
    clock = [1_000_000.0]
    url, app, port = _serve(write_environment(SENSITIVE),
                            elevation.Gate(ttl=60, now=lambda: clock[0]),
                            elevation.AuditLog(tmp_path / "audit.sqlite3"))
    with serving(app, port):
        asked = (await call(url, token(scope=BASE))).structured_content["elevation"]
        clock[0] += 61
        again = await call(url, token(scope=ELEVATED), extra={"Elevation-Nonce": asked["nonce"]})
    assert again.is_error and "the elevation check did not pass" in again.content[0].text


@pytest.mark.anyio
async def test_an_already_elevated_token_reads_and_is_logged(gated):
    url, _gate, audit = gated
    read = await call(url, token(scope=ELEVATED))
    assert read.structured_content["rows"][0]["id"] == "S1"
    found = rows(audit)
    assert len(found) == 1 and found[0][8] is None and found[0][11] == "read"


@pytest.mark.anyio
async def test_a_marked_resource_answers_with_the_elevation_object(write_environment, tmp_path):
    toml = ENV_TOML + '\n[sensitive]\n"environment://describe" = { scope = "read:toy", classification = "internal" }\n'
    url, app, port = _serve(write_environment(toml), elevation.Gate(), elevation.AuditLog(tmp_path / "audit.sqlite3"))
    with serving(app, port):
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(scope=BASE)}"}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                asked = json.loads((await client.read_resource("environment://describe")).contents[0].text)
        assert asked["elevation"]["scope"] == "read:toy"
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(scope='openid decide read:toy')}"}) \
                as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                described = json.loads((await client.read_resource("environment://describe")).contents[0].text)
    assert described["name"] == "Toy sourcing"


@pytest.mark.anyio
async def test_a_resource_standing_for_a_marked_tool_is_gated(write_environment, tmp_path):
    """Marking the document tool marks the document resource that stands for it, so the data cannot be read
    around the gate: a base token gets the elevation object, an elevated token the document."""
    store = FakeStore()
    store.replace("cases", CASES, [], BUILT)
    url, app, port = _serve(write_environment(ENV_TOML + DOCUMENTS + SENSITIVE_DOC), elevation.Gate(),
                            elevation.AuditLog(tmp_path / "audit.sqlite3"), store=store)
    with serving(app, port):
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(scope=BASE)}"}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                asked = json.loads((await client.read_resource("document://cases/case-a")).contents[0].text)
        assert asked["elevation"]["scope"] == "read:cases" and asked["elevation"]["classification"] == "confidential"
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token(scope=ELEVATED_DOC)}"}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                found = json.loads((await client.read_resource("document://cases/case-a")).contents[0].text)
    assert found["document"]["id"] == "case-a"


@pytest.mark.anyio
async def test_a_scenario_running_a_marked_query_is_gated(gated):
    """Marking the query marks the scenario that runs it: a base token gets the elevation result, an elevated
    token the scenario, and the replayed nonce is refused."""
    url, _gate, audit = gated
    asked = (await call(url, token(scope=BASE), tool="scenario_sourcing",
                        arguments={"product": "P1"})).structured_content
    assert asked["elevation"]["scope"] == "read:suppliers" and asked["elevation"]["classification"] == "confidential"
    nonce = asked["elevation"]["nonce"]
    read = await call(url, token(scope=ELEVATED), tool="scenario_sourcing", arguments={"product": "P1"},
                      extra={"Elevation-Nonce": nonce})
    assert read.structured_content["scenario"] == "sourcing"
    found = rows(audit)
    assert len(found) == 1
    row = found[0]
    # user, client_id, tool, (arg_hash, record, version), classification, scope, nonce, (iat), ack, outcome
    assert (row[2], row[6], row[7], row[8], row[11]) == ("scenario_sourcing", "confidential", "read:suppliers",
                                                         nonce, "read")
    again = await call(url, token(scope=ELEVATED), tool="scenario_sourcing", arguments={"product": "P1"},
                       extra={"Elevation-Nonce": nonce})
    assert again.is_error and "the elevation check did not pass" in again.content[0].text


def test_a_sensitive_environment_refuses_key_auth_and_stdio(write_environment, monkeypatch, capsys):
    toml = write_environment(SENSITIVE)
    monkeypatch.setenv("DECISION_SERVER_KEY", "k" * 20)
    assert server.main([str(toml), "--http", "--auth", "key"]) == 2
    assert "query_suppliers" in capsys.readouterr().err
    assert server.main([str(toml)]) == 2
    assert "query_suppliers" in capsys.readouterr().err


def test_a_sensitive_environment_needs_an_audit_file(write_environment, monkeypatch, capsys):
    toml = write_environment(SENSITIVE)
    monkeypatch.setenv("DECISION_OAUTH_ISSUER", ISSUER)
    assert server.main([str(toml), "--http", "--auth", "oauth", "--audience", AUDIENCE]) == 2
    assert "--audit" in capsys.readouterr().err


@pytest.mark.anyio
async def test_the_owner_names_the_record(write_environment, tmp_path):
    functions = "from mcp_decision_server import elevation\n" + ENV_FUNCTIONS.replace(
        "def suppliers(graph, product):\n    return",
        'def suppliers(graph, product):\n    elevation.name_record("S1")\n    return')
    url, app, port = _serve(write_environment(SENSITIVE, functions=functions), elevation.Gate(),
                            elevation.AuditLog(tmp_path / "audit.sqlite3"))
    with serving(app, port):
        await call(url, token(scope=ELEVATED))
    found = rows(tmp_path / "audit.sqlite3")
    assert len(found) == 1 and found[0][4] == "S1"
