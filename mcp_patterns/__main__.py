"""Run the server.

    python -m mcp_patterns                                  # stdio, for a local client
    python -m mcp_patterns --http --port 8000               # streamable HTTP on localhost
    python -m mcp_patterns --http --allowed-host mcp.example.com --allowed-origin https://app.example.com

With OAuth (HTTP only). The server verifies access tokens issued by your identity provider:

    python -m mcp_patterns --http --public-url https://mcp.example.com/mcp \\
        --auth-issuer https://login.example.com --auth-jwks-url https://login.example.com/.well-known/jwks.json

For local development, a shared secret read from an environment variable:

    MCP_AUTH_SECRET=... python -m mcp_patterns --http --public-url http://127.0.0.1:8000/mcp \\
        --auth-issuer http://127.0.0.1:9000 --auth-secret-env MCP_AUTH_SECRET
"""
import argparse
import logging
import os
import sys
from pathlib import Path

from .auth import AuthConfig
from .server import build_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mcp_patterns", description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", default="workspace", help="folder that holds the files")
    parser.add_argument("--skills", default="skills", help="folder that holds the skills")
    parser.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--allowed-host", action="append", default=[],
                        help="public host name to accept, when not on localhost (repeatable)")
    parser.add_argument("--allowed-origin", action="append", default=[],
                        help="browser origin to accept (repeatable)")
    parser.add_argument("--public-url", help="this server's public URL, such as https://mcp.example.com/mcp; "
                        "tokens must be issued for it")
    parser.add_argument("--auth-issuer", help="turn OAuth on: the authorization server that issues the tokens")
    parser.add_argument("--auth-jwks-url", help="the issuer's JWKS endpoint, for RS256 or ES256 tokens")
    parser.add_argument("--auth-public-key-file", help="a PEM public key, in place of a JWKS URL")
    parser.add_argument("--auth-secret-env", help="development only: environment variable holding an HS256 shared secret")
    args = parser.parse_args(argv)

    # Logs go to stderr. On stdio, stdout carries the protocol and must stay clean.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    auth = None
    if args.auth_issuer:
        if not args.http or not args.public_url:
            parser.error("--auth-issuer needs --http and --public-url. stdio has no sign-in: the client "
                         "launches the server as the same user.")
        # The secret is read from the environment, never from the command line, where it would be
        # visible to other processes and saved in shell history.
        secret = os.environ.get(args.auth_secret_env) if args.auth_secret_env else None
        key = Path(args.auth_public_key_file).read_text() if args.auth_public_key_file else None
        try:
            auth = AuthConfig(issuer=args.auth_issuer, resource_url=args.public_url, secret=secret,
                              public_key=key, jwks_url=args.auth_jwks_url)
        except ValueError as error:
            parser.error(str(error))
    server = build_server(args.workspace, args.skills, auth=auth)
    if not args.http:
        server.run("stdio")
        return 0

    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    # By default only localhost is accepted, which blocks DNS rebinding. A public host name
    # has to be allowed by name; binding to 0.0.0.0 does not allow it.
    security = None
    if args.allowed_host or args.allowed_origin:
        hosts = [h for name in args.allowed_host for h in (name, f"{name}:*")]
        security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=args.allowed_origin)
    uvicorn.run(server.streamable_http_app(transport_security=security, host=args.host),
                host=args.host, port=args.port, log_config=None)
    # Without --auth-issuer the HTTP server accepts anyone who can reach it. Keep it on localhost.
    return 0


if __name__ == "__main__":
    sys.exit(main())
