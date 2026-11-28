"""OAuth for the HTTP transport: this server as an OAuth 2.1 resource server.

In MCP's authorization model the server does not log anyone in. A separate
authorization server (your identity provider) does that and issues access
tokens. This server's job is to:

1. Tell clients where to get a token. The SDK serves the protected-resource
   metadata (RFC 9728) and answers an unauthenticated request with 401 and a
   pointer to it.
2. Verify every token: signature, issuer, expiry, and that the token was issued
   for this server (its audience). The audience check is what stops a token
   meant for another service from being replayed here.
3. Enforce permissions. Each tool needs a scope; a token without it is refused.

`JWTVerifier` handles step 2 for JWT access tokens. It accepts:

- a shared secret (HS256), which is for local development and tests only, or
- a public key or a JWKS URL (RS256 or ES256), which is what a real identity
  provider gives you.

`mint_dev_token` makes HS256 tokens for trying the server out. A real
deployment never mints its own tokens.

stdio needs none of this: the client launches the server as the same user.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass, field

import jwt
from mcp import MCPError
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.types import INVALID_REQUEST

# Scope needed for each tool. A tool that is not listed is refused when auth is on,
# so a new tool is locked until someone decides who may use it.
TOOL_SCOPES = {
    "list_files": "files:read", "get_download_link": "files:read", "download_part": "files:read",
    "verify_files": "files:read", "get_job": "files:read",
    "upload_file": "files:write", "begin_upload": "files:write", "upload_part": "files:write",
    "finish_upload": "files:write", "delete_file": "files:write",
    "start_export_job": "jobs:run", "cancel_job": "jobs:run",
    "list_skills": "skills:read", "run_skill_script": "skills:run",
    "enable_admin_tools": "admin", "disable_admin_tools": "admin", "set_upload_limit": "admin",
    "reload_skills": "admin", "purge_workspace": "admin",
}
ALL_SCOPES = sorted(set(TOOL_SCOPES.values()))
BASE_SCOPE = "files:read"   # the least a token needs to connect at all
ASYMMETRIC = ("RS256", "ES256")


@dataclass
class AuthConfig:
    issuer: str                       # the authorization server, exactly as it appears in the token's "iss"
    resource_url: str                 # this server's public URL, which tokens must name as their audience
    secret: str | None = None         # HS256 shared secret: development only
    public_key: str | None = None     # PEM public key for RS256 / ES256
    jwks_url: str | None = None       # or the identity provider's JWKS endpoint
    leeway_seconds: int = 30          # tolerance for clock differences
    _jwks: jwt.PyJWKClient | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if sum(bool(x) for x in (self.secret, self.public_key, self.jwks_url)) != 1:
            raise ValueError("Give exactly one of: secret, public_key, jwks_url.")
        if self.secret and len(self.secret.encode()) < 32:
            raise ValueError("The shared secret must be at least 32 bytes.")
        if self.jwks_url:
            self._jwks = jwt.PyJWKClient(self.jwks_url)

    def settings(self) -> AuthSettings:
        return AuthSettings(issuer_url=self.issuer, resource_server_url=self.resource_url,
                            required_scopes=[BASE_SCOPE], validate_token_resource=True)


class JWTVerifier(TokenVerifier):
    """Verifies a JWT access token. Returns None for anything it doesn't accept, and never says why
    to the caller, so a probing client learns nothing. The reason goes to the server log."""

    def __init__(self, config: AuthConfig):
        self.config = config

    async def verify_token(self, token: str) -> AccessToken | None:
        config = self.config
        try:
            if config.secret:
                key, algorithms = config.secret, ["HS256"]
            elif config.public_key:
                key, algorithms = config.public_key, list(ASYMMETRIC)
            else:
                key, algorithms = config._jwks.get_signing_key_from_jwt(token).key, list(ASYMMETRIC)
            # `algorithms` is fixed by the server's configuration, never read from the token, so a
            # token can't choose "none" or downgrade an asymmetric key to a shared secret.
            claims = jwt.decode(token, key, algorithms=algorithms, issuer=config.issuer,
                                audience=config.resource_url, leeway=config.leeway_seconds,
                                options={"require": ["exp", "iss", "aud", "sub"]})
        except jwt.PyJWTError:
            return None
        except Exception:   # a JWKS fetch failure or a malformed key must not become a 500
            return None
        scope = claims.get("scope", "")
        scopes = scope.split() if isinstance(scope, str) else [str(s) for s in scope]
        return AccessToken(token=token, client_id=str(claims.get("client_id") or claims.get("azp") or claims["sub"]),
                           scopes=scopes, expires_at=int(claims["exp"]), resource=config.resource_url,
                           subject=str(claims["sub"]), claims=claims)


class Permissions:
    """Checks the caller's scopes. With auth off (stdio, or HTTP on localhost for development)
    every check passes, because there is no caller identity to check."""

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def missing(self, scope: str | None) -> str | None:
        """None if the caller may proceed, otherwise a sentence saying why not."""
        if not self.enabled:
            return None
        token = get_access_token()
        if token is None:
            return "This request is not signed in."
        if scope is None:
            return "No permission is defined for this action, so it is refused."
        if scope not in token.scopes:
            return f"Not permitted: this needs the {scope!r} permission, which your sign-in does not include."
        return None

    def require(self, scope: str) -> None:
        """For resources and protocol methods: refuse the request outright."""
        reason = self.missing(scope)
        if reason:
            raise MCPError(code=INVALID_REQUEST, message=reason)

    def subject(self) -> str | None:
        token = get_access_token() if self.enabled else None
        return token.subject if token else None


def mint_dev_token(secret: str, issuer: str, resource_url: str, subject: str, scopes: list[str],
                   ttl_seconds: int = 3600) -> str:
    """An HS256 access token for local development and tests."""
    now = int(time.time())
    return jwt.encode({"iss": issuer, "aud": resource_url, "sub": subject, "client_id": "dev-client",
                       "scope": " ".join(scopes), "iat": now, "exp": now + ttl_seconds}, secret, algorithm="HS256")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mcp_patterns.auth",
                                     description="Mint a development access token (HS256).")
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--resource-url", required=True, help="the server's public URL, such as http://127.0.0.1:8000/mcp")
    parser.add_argument("--subject", default="dev-user")
    parser.add_argument("--scopes", nargs="+", default=ALL_SCOPES, choices=ALL_SCOPES)
    parser.add_argument("--ttl", type=int, default=3600, help="seconds until the token expires")
    parser.add_argument("--secret-env", default="MCP_AUTH_SECRET", help="environment variable holding the shared secret")
    args = parser.parse_args(argv)
    secret = os.environ.get(args.secret_env)
    if not secret or len(secret.encode()) < 32:
        print(f"Set {args.secret_env} to a secret of at least 32 bytes.", file=sys.stderr)
        return 2
    print(mint_dev_token(secret, args.issuer, args.resource_url, args.subject, args.scopes, args.ttl))
    return 0


if __name__ == "__main__":
    sys.exit(main())
