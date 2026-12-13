"""The host's identity: the OIDC sign-in, a public client with PKCE, tokens in memory only.

The host signs the user in against the shared issuer before it forwards a call, and signs in again —
with the elevated scope, and `prompt=login` so the issuer may require a fresh credential — when a
sensitive read asks for it. The tokens live in the host's memory for the invocation and are never
written to disk; an error says one line and never names token material.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import socket
import time
import webbrowser
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from . import oauth

# How long the callback server waits for the browser to come back
CALLBACK_TIMEOUT = 300


class IdentityError(Exception):
    """The sign-in could not be completed: one line, never naming token material."""


@dataclass(frozen=True)
class Token:
    """What the issuer answered: the access token, its refresh when it gave one, the scopes, and when it ends."""
    access: str
    refresh: str | None
    scopes: list[str]
    expires_at: float


def _challenge(verifier: str) -> str:
    """The verifier's S256 challenge: base64url of the SHA-256, without padding, as RFC 7636 says."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class Identity:
    """The user's sign-in: discovery, the authorization code flow with PKCE, and the refresh grant."""

    def __init__(self, issuer: str, client_id: str, scopes: list[str],
                 redirect: str = "http://127.0.0.1:8401/callback"):
        if not oauth.is_secure(issuer):
            raise IdentityError(f"the issuer must be https (or http on this computer: localhost, 127.0.0.1, ::1), "
                                f"not {issuer}")
        self.issuer, self.client_id, self.scopes, self.redirect = issuer, client_id, scopes, redirect

    async def _endpoints(self) -> tuple[str, str]:
        """The discovery document's authorize and token endpoints, each checked as oauth.is_secure rules."""
        url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        try:
            document = await oauth.fetch_json(url)
        except oauth.OAuthError as error:
            raise IdentityError(f"cannot sign in: {error}") from error
        if document.get("issuer") != self.issuer:
            raise IdentityError(f"the discovery document names issuer {document.get('issuer')!r}, "
                                f"not {self.issuer!r}")
        endpoints = []
        for name in ("authorization_endpoint", "token_endpoint"):
            value = document.get(name)
            if not isinstance(value, str) or not value.strip():
                raise IdentityError(f"the discovery document has no {name}")
            if not oauth.is_secure(value):
                raise IdentityError(f"the discovery document's {name} {value!r} is not https")
            endpoints.append(value)
        return endpoints[0], endpoints[1]

    def _listen(self) -> socket.socket:
        """The callback's listener, bound and listening before the browser is opened, so no answer arrives at
        a closed door; a port that cannot be opened refuses with one line."""
        parts = urlsplit(self.redirect)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        listener = socket.socket()
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((host, port))
            listener.listen(1)
        except OSError as error:
            listener.close()
            raise IdentityError(f"the sign-in cannot listen on {self.redirect}: {error}") from error
        listener.settimeout(CALLBACK_TIMEOUT)
        return listener

    def _accept_and_answer(self, listener: socket.socket) -> dict:
        """One connection on the listener: read the browser's GET until its query is complete, answer it with
        one short page, and close. -> the callback's query."""
        try:
            connection, _address = listener.accept()
        except TimeoutError as error:
            listener.close()
            raise IdentityError("the sign-in was not completed in time") from error
        try:
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 8192:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\r\n", 1)[0].decode(errors="replace")
            target = line.split(" ")[1] if len(line.split(" ")) > 1 else ""
            query = {name: values[0] for name, values in parse_qs(urlsplit(target).query).items()}
            page = ("<!doctype html><meta charset=utf-8><p>Sign-in finished; you may close this window.").encode()
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: "
                               + str(len(page)).encode() + b"\r\nConnection: close\r\n\r\n" + page)
        except TimeoutError as error:
            raise IdentityError("the sign-in was not completed in time") from error
        finally:
            connection.close()
            listener.close()
        return query

    async def _exchange(self, endpoint: str, form: dict) -> Token:
        """POST the grant to the issuer's token endpoint; a refusal is one line, never naming token material."""
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                response = await http.post(endpoint, data=form)
        except httpx.HTTPError as error:
            raise IdentityError(f"the issuer at {endpoint} could not be reached: {type(error).__name__}") from error
        if response.status_code != 200:
            raise IdentityError(f"the issuer refused the token request: HTTP {response.status_code}")
        try:
            document = response.json()
        except ValueError as error:
            raise IdentityError("the issuer's token answer was not JSON") from error
        access = document.get("access_token")
        if not isinstance(access, str) or not access:
            raise IdentityError("the issuer's token answer carried no access token")
        refresh = document.get("refresh_token")
        try:
            expires_in = float(document.get("expires_in", 300))
        except (TypeError, ValueError):
            expires_in = 300.0
        return Token(access=access, refresh=refresh if isinstance(refresh, str) else None,
                     scopes=str(document.get("scope") or "").split(), expires_at=time.time() + expires_in)

    async def sign_in(self, elevated: bool = False, extra_scopes: list[str] | None = None) -> Token:
        """The user signs in in the browser: the base scopes plus `extra_scopes`, and `prompt=login` when
        elevated, so the issuer may require a fresh credential. The token lives in memory only."""
        authorize, token_endpoint = await self._endpoints()
        verifier = secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(16)
        query = {"client_id": self.client_id, "redirect_uri": self.redirect, "response_type": "code",
                 "scope": " ".join(dict.fromkeys(self.scopes + (extra_scopes or []))), "state": state,
                 "code_challenge": _challenge(verifier), "code_challenge_method": "S256"}
        if elevated:
            query["prompt"] = "login"
        listener = self._listen()
        # The wait starts now, so the listener is listening when the browser comes back
        waiting = asyncio.get_running_loop().run_in_executor(None, self._accept_and_answer, listener)
        webbrowser.open(authorize + "?" + urlencode(query))
        answer = await waiting
        if "error" in answer:
            raise IdentityError(f"the issuer refused the sign-in: {answer['error']}")
        if answer.get("state") != state:
            raise IdentityError("the callback did not carry the state the sign-in asked for")
        if not answer.get("code"):
            raise IdentityError("the callback carried no code")
        return await self._exchange(token_endpoint, {"grant_type": "authorization_code", "code": answer["code"],
                                                      "redirect_uri": self.redirect, "client_id": self.client_id,
                                                      "code_verifier": verifier})

    async def refresh(self, token: Token) -> Token:
        """The refresh grant: a new token from the old one's refresh, or one line refusing."""
        if not token.refresh:
            raise IdentityError("the token carries no refresh to renew it with")
        _authorize, token_endpoint = await self._endpoints()
        return await self._exchange(token_endpoint, {"grant_type": "refresh_token",
                                                      "refresh_token": token.refresh,
                                                      "client_id": self.client_id})
