"""A stand-in OIDC issuer for examples/sensitive_reads only.

It asks no questions: /authorize redirects straight back with a code, and /token signs a token for anyone who
completes the PKCE exchange. It exists so the host, the client and the sensitive-read check run end to end on one
machine; it is never for real use. The claims it signs match what tests/test_elevation_end_to_end.py's issuer signs,
so the real server accepts them: audience `decision-server`, a fixed subject, the scopes asked for.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import time

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

AUDIENCE = "decision-server"
SUBJECT = "user-1"
DEFAULT_CLIENT = "decision-host"
KID = "k1"
LIFETIME = 300


def _s256(verifier: str) -> str:
    """The verifier's S256 challenge, as host_identity says: base64url of the SHA-256, without padding."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class FakeIssuer:
    """The stand-in: discovery and JWKS for the server, authorize and token for the host."""

    def __init__(self, port: int):
        self.issuer_url = f"http://127.0.0.1:{port}/realms/clm"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.codes: dict[str, tuple[str, str]] = {}
        self.count = 0

    def _jwks(self) -> dict:
        return {"keys": [{**jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True),
                          "kid": KID, "use": "sig", "alg": "RS256"}]}

    def _signed(self, scope: str, client_id: str) -> str:
        now = int(time.time())
        claims = {"iss": self.issuer_url, "aud": AUDIENCE, "sub": SUBJECT, "azp": client_id,
                  "iat": now, "exp": now + LIFETIME, "scope": scope}
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": KID})

    def app(self) -> Starlette:
        async def discovery(_request):
            return JSONResponse({"issuer": self.issuer_url, "jwks_uri": f"{self.issuer_url}/certs",
                                 "authorization_endpoint": f"{self.issuer_url}/authorize",
                                 "token_endpoint": f"{self.issuer_url}/token"})

        async def certs(_request):
            return JSONResponse(self._jwks())

        async def authorize(request):
            query = dict(request.query_params)
            self.count += 1
            self.codes[f"code{self.count}"] = (query.get("code_challenge", ""), query.get("scope", ""))
            return RedirectResponse(f"{query['redirect_uri']}?code=code{self.count}&state={query['state']}")

        async def token(request):
            form = dict(await request.form())
            client_id = form.get("client_id") or DEFAULT_CLIENT
            if form.get("grant_type") == "refresh_token":
                scope = "decide"
            elif form.get("grant_type") == "authorization_code":
                held = self.codes.pop(form.get("code", ""), None)
                if held is None or _s256(form.get("code_verifier", "")) != held[0]:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                scope = held[1]
            else:
                return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
            self.count += 1
            return JSONResponse({"access_token": self._signed(scope, client_id), "token_type": "Bearer",
                                 "expires_in": LIFETIME, "refresh_token": f"refresh{self.count}", "scope": scope})

        prefix = "/realms/clm"
        return Starlette(routes=[Route(f"{prefix}/.well-known/openid-configuration", discovery),
                                 Route(f"{prefix}/certs", certs),
                                 Route(f"{prefix}/authorize", authorize),
                                 Route(f"{prefix}/token", token, methods=["POST"])])


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point; returns the process exit code. Messages go to stderr."""
    parser = argparse.ArgumentParser(description="A stand-in OIDC issuer for the sensitive-reads example; "
                                                 "never for real use.")
    parser.add_argument("--port", type=int, default=8085, help="the port to serve on (default 8085)")
    args = parser.parse_args(argv)
    issuer = FakeIssuer(args.port)
    print(f"Serving a fake issuer at {issuer.issuer_url} — a stand-in for the example only, never for real use",
          flush=True)
    uvicorn.run(issuer.app(), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
