"""Tests for the host's identity: the sign-in with PKCE, the elevated ask, the denial, the refresh."""
# Test names say what they check, and pytest fixtures are used by repeating their names.
# pylint: disable=missing-function-docstring,redefined-outer-name
import asyncio
import base64
import hashlib
import socket
import time
from urllib.parse import urlsplit

import httpx
import pytest
from conftest import free_port, serving
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

from mcp_decision_server import host_identity


def _s256(verifier):
    """The S256 challenge of a verifier, as RFC 7636 says: base64url of the SHA-256, without padding."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class Issuer:
    """A fake OIDC issuer for the sign-in: discovery, an authorize that records its query and answers a code
    (or a denial), and a token endpoint that checks the code against the challenge and answers a token."""

    def __init__(self):
        self.queries, self.forms, self.codes = [], [], {}
        self.deny, self.count, self.grants = False, 0, 0

    def app(self, issuer_url):
        # The issuer's paths, as a real one serves them: under the issuer's own path prefix
        prefix = urlsplit(issuer_url).path.rstrip("/")

        async def discovery(_request):
            return JSONResponse({"issuer": issuer_url,
                                 "authorization_endpoint": f"{issuer_url}/authorize",
                                 "token_endpoint": f"{issuer_url}/token"})

        async def authorize(request):
            query = dict(request.query_params)
            self.queries.append(query)
            if self.deny:
                return RedirectResponse(f"{query['redirect_uri']}?error=access_denied&state={query['state']}")
            self.count += 1
            self.codes[f"code{self.count}"] = query.get("code_challenge", "")
            return RedirectResponse(f"{query['redirect_uri']}?code=code{self.count}&state={query['state']}")

        async def token(request):
            form = dict(await request.form())
            self.forms.append(form)
            if form.get("grant_type") != "refresh_token":
                challenge = self.codes.pop(form.get("code", ""), None)
                if challenge is None or _s256(form.get("code_verifier", "")) != challenge:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
            self.grants += 1
            return JSONResponse({"access_token": f"access{self.grants}", "token_type": "Bearer", "expires_in": 300,
                                 "refresh_token": f"refresh{self.grants}", "scope": "openid decide"})

        return Starlette(routes=[Route(f"{prefix}/.well-known/openid-configuration", discovery),
                                 Route(f"{prefix}/authorize", authorize),
                                 Route(f"{prefix}/token", token, methods=["POST"])])


def _browser(url):
    """What the browser does: follow the authorize URL, which lands on the callback."""
    with httpx.Client(follow_redirects=True) as http:
        http.get(url)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def identity(monkeypatch):
    """A fake issuer and an Identity pointed at it, the browser answered without one; -> (Identity, the fake)."""
    issuer_port, callback_port = free_port(), free_port()
    fake = Issuer()
    issuer_url = f"http://127.0.0.1:{issuer_port}/realms/clm"
    check = host_identity.Identity(issuer_url, "decision-host", ["decide"],
                                   redirect=f"http://127.0.0.1:{callback_port}/callback")
    monkeypatch.setattr(host_identity.webbrowser, "open", _browser)
    with serving(fake.app(issuer_url), issuer_port):
        yield check, fake


@pytest.mark.anyio
async def test_a_sign_in_exchanges_the_code_with_pkce(identity):
    check, fake = identity
    tok = await check.sign_in()
    assert tok.access and tok.refresh and tok.scopes == ["openid", "decide"] and tok.expires_at > time.time()
    query = fake.queries[-1]
    assert (query["response_type"], query["client_id"], query["code_challenge_method"]) == \
        ("code", "decision-host", "S256")
    # The authorize request carried the challenge and never the verifier
    assert query["code_challenge"] and "code_verifier" not in query and "prompt" not in query
    # The verifier travelled on the token exchange only, and the fake checked it against the challenge
    form = fake.forms[-1]
    assert form["grant_type"] == "authorization_code" and form["code_verifier"]


@pytest.mark.anyio
async def test_an_elevated_sign_in_asks_for_a_fresh_login(identity):
    check, fake = identity
    await check.sign_in(elevated=True, extra_scopes=["read:suppliers"])
    query = fake.queries[-1]
    assert query["prompt"] == "login" and query["scope"] == "decide read:suppliers"
    await check.sign_in()
    plain = fake.queries[-1]
    assert "prompt" not in plain and plain["scope"] == "decide"


@pytest.mark.anyio
async def test_a_denied_callback_is_one_line(identity):
    check, fake = identity
    fake.deny = True
    with pytest.raises(host_identity.IdentityError) as refused:
        await asyncio.wait_for(check.sign_in(), timeout=10)
    assert "access_denied" in str(refused.value) and "\n" not in str(refused.value)


@pytest.mark.anyio
async def test_a_refresh_renews_the_token(identity):
    check, fake = identity
    first = await check.sign_in()
    renewed = await check.refresh(first)
    assert renewed.access != first.access and renewed.refresh
    form = fake.forms[-1]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == first.refresh


def test_the_issuer_must_be_secure():
    with pytest.raises(host_identity.IdentityError):
        host_identity.Identity("http://login.example.test/realms/clm", "decision-host", ["decide"])
    # http on this computer is secure, as oauth.is_secure rules
    host_identity.Identity("http://127.0.0.1:8080/realms/clm", "decision-host", ["decide"])


def test_a_callback_port_in_use_is_one_line():
    """The listener that cannot open its port refuses with one line naming the redirect."""
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]
    check = host_identity.Identity("http://127.0.0.1:8080/realms/clm", "decision-host", ["decide"],
                                   redirect=f"http://127.0.0.1:{port}/callback")
    with pytest.raises(host_identity.IdentityError) as refused:
        # pylint: disable-next=protected-access
        check._listen()
    assert str(port) in str(refused.value) and "\n" not in str(refused.value)
    taken.close()
