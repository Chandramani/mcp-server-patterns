"""Run the server.

    python -m mcp_patterns                                  # stdio, for a local client
    python -m mcp_patterns --http --port 8000               # streamable HTTP on localhost
    python -m mcp_patterns --http --allowed-host mcp.example.com --allowed-origin https://app.example.com
"""
import argparse
import logging
import sys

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
    args = parser.parse_args(argv)

    # Logs go to stderr. On stdio, stdout carries the protocol and must stay clean.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    server = build_server(args.workspace, args.skills)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
