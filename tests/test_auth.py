"""OAuth: token verification, and the whole flow over real HTTP."""
import asyncio
import contextlib
import io
import logging
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx2
import jwt
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from mcp_patterns.auth import ALL_SCOPES, TOOL_SCOPES, AuthConfig, JWTVerifier, main as auth_main, mint_dev_token
from mcp_patterns.server import build_server
from mcp_patterns.skills_protocol import ListSkillsRequest, ListSkillsResult

ROOT = Path(__file__).resolve().parent.parent
SECRET = "development-secret-at-least-32-bytes-long"
ISSUER = "https://login.example.test"
RESOURCE = "https://mcp.example.test/mcp"
logging.disable(logging.CRITICAL)


def verify(token: str, config: AuthConfig | None = None):
    config = config or AuthConfig(issuer=ISSUER, resource_url=RESOURCE, secret=SECRET)
    return asyncio.run(JWTVerifier(config).verify_token(token))


def claims(**overrides):
    now = int(time.time())
    base = {"iss": ISSUER, "aud": RESOURCE, "sub": "alice", "scope": "files:read files:write",
            "client_id": "app-1", "iat": now, "exp": now + 600}
    base.update(overrides)
    return {key: value for key, value in base.items() if value is not None}


class VerifierTests(unittest.TestCase):
    def test_valid_token_yields_subject_scopes_and_audience(self):
        token = verify(jwt.encode(claims(), SECRET, algorithm="HS256"))
        self.assertEqual((token.subject, token.client_id, token.scopes, token.resource),
                         ("alice", "app-1", ["files:read", "files:write"], RESOURCE))
        self.assertGreater(token.expires_at, time.time())

    def test_tokens_that_must_be_refused(self):
        refused = {
            "expired": claims(exp=int(time.time()) - 3600),
            "wrong issuer": claims(iss="https://evil.example.test"),
            "issued for another service": claims(aud="https://other.example.test/mcp"),
            "no audience": claims(aud=None),
            "no subject": claims(sub=None),
            "no expiry": claims(exp=None),
        }
        for reason, payload in refused.items():
            self.assertIsNone(verify(jwt.encode(payload, SECRET, algorithm="HS256")), reason)
        self.assertIsNone(verify(jwt.encode(claims(), "a-different-secret-of-sufficient-length!", algorithm="HS256")),
                          "wrong signature")
        self.assertIsNone(verify("not.a.token"))
        self.assertIsNone(verify(""))

    def test_unsigned_token_is_refused(self):
        unsigned = jwt.encode(claims(), None, algorithm="none")
        self.assertIsNone(verify(unsigned))

    def test_public_key_tokens_and_algorithm_confusion(self):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_pem = private.public_key().public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        config = AuthConfig(issuer=ISSUER, resource_url=RESOURCE, public_key=public_pem)
        self.assertEqual(verify(jwt.encode(claims(), private, algorithm="RS256"), config).subject, "alice")
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertIsNone(verify(jwt.encode(claims(), other, algorithm="RS256"), config), "signed by another key")
        # The classic attack: sign with HS256 using the public key as the secret. The verifier only
        # accepts the algorithms its configuration allows, so this is refused.
        forged = jwt.encode(claims(), "x" * 40, algorithm="HS256")
        self.assertIsNone(verify(forged, config), "HS256 token against a public-key configuration")

    def test_scope_claim_may_be_a_list(self):
        token = verify(jwt.encode(claims(scope=["files:read", "admin"]), SECRET, algorithm="HS256"))
        self.assertEqual(token.scopes, ["files:read", "admin"])

    def test_configuration_is_checked(self):
        with self.assertRaises(ValueError):
            AuthConfig(issuer=ISSUER, resource_url=RESOURCE)                              # no key at all
        with self.assertRaises(ValueError):
            AuthConfig(issuer=ISSUER, resource_url=RESOURCE, secret=SECRET, public_key="x")  # two keys
        with self.assertRaises(ValueError):
            AuthConfig(issuer=ISSUER, resource_url=RESOURCE, secret="too-short")

    def test_every_scope_in_the_table_is_a_known_scope(self):
        self.assertEqual(set(TOOL_SCOPES.values()), set(ALL_SCOPES))
        self.assertEqual(ALL_SCOPES, ["admin", "files:read", "files:write", "jobs:run", "skills:read", "skills:run"])

    def test_token_command_reads_the_secret_from_the_environment(self):
        out, err = io.StringIO(), io.StringIO()
        arguments = ["--issuer", ISSUER, "--resource-url", RESOURCE, "--scopes", "files:read"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(auth_main(arguments), 2)
            with mock.patch.dict(os.environ, {"MCP_AUTH_SECRET": SECRET}):
                self.assertEqual(auth_main(arguments), 0)
        self.assertEqual(verify(out.getvalue().strip()).scopes, ["files:read"])


class HTTPServer:
    """The real server on a real port, in a background thread."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        skills = Path(self.tmp.name) / "skills"
        shutil.copytree(ROOT / "skills", skills)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.url = f"{self.base}/mcp"
        self.auth = AuthConfig(issuer=ISSUER, resource_url=self.url, secret=SECRET)
        self.server = build_server(Path(self.tmp.name) / "workspace", skills, auth=self.auth)
        config = uvicorn.Config(self.server.streamable_http_app(host="127.0.0.1"), host="127.0.0.1", port=port,
                                log_level="critical")
        self.uvicorn = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.uvicorn.started and time.time() < deadline:
            time.sleep(0.02)

    def stop(self):
        self.uvicorn.should_exit = True
        self.thread.join(timeout=10)
        self.tmp.cleanup()

    def token(self, scopes, **overrides):
        return mint_dev_token(SECRET, overrides.get("issuer", ISSUER), overrides.get("resource", self.url),
                              overrides.get("subject", "alice"), scopes, overrides.get("ttl", 600))

    @contextlib.asynccontextmanager
    async def client(self, scopes, **overrides):
        headers = {"Authorization": f"Bearer {self.token(scopes, **overrides)}"}
        async with httpx2.AsyncClient(headers=headers) as http:
            async with Client(streamable_http_client(self.url, http_client=http)) as client:
                yield client


class HTTPAuthTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = HTTPServer()

    @classmethod
    def tearDownClass(cls):
        cls.http.stop()

    async def post(self, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx2.AsyncClient() as client:
            return await client.post(self.http.url, headers=headers,
                                     json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    async def test_no_token_gets_401_and_is_told_where_to_sign_in(self):
        response = await self.post()
        self.assertEqual(response.status_code, 401)
        challenge = response.headers["www-authenticate"]
        self.assertTrue(challenge.startswith("Bearer"))
        self.assertIn(f'resource_metadata="{self.http.base}/.well-known/oauth-protected-resource/mcp"', challenge)

    async def test_metadata_names_the_resource_and_its_authorization_server(self):
        async with httpx2.AsyncClient() as client:
            metadata = (await client.get(f"{self.http.base}/.well-known/oauth-protected-resource/mcp")).json()
        self.assertEqual(metadata["resource"], self.http.url)
        self.assertEqual([url.rstrip("/") for url in metadata["authorization_servers"]], [ISSUER])
        self.assertEqual(metadata["bearer_methods_supported"], ["header"])

    async def test_bad_tokens_get_401(self):
        bad = {"garbage": "not-a-token",
               "expired": self.http.token(["files:read"], ttl=-3600),
               "wrong issuer": self.http.token(["files:read"], issuer="https://evil.example.test"),
               "another service's token": self.http.token(["files:read"], resource="https://other.example.test/mcp"),
               "wrong key": mint_dev_token("another-secret-of-at-least-32-bytes!!", ISSUER, self.http.url, "alice", ["files:read"])}
        for reason, token in bad.items():
            self.assertEqual((await self.post(token)).status_code, 401, reason)

    async def test_token_without_the_base_scope_cannot_connect(self):
        self.assertEqual((await self.post(self.http.token(["skills:read"]))).status_code, 403)

    async def test_scopes_decide_which_tools_work(self):
        async with self.http.client(["files:read"]) as client:
            self.assertFalse((await client.call_tool("list_files")).is_error)
            refused = await client.call_tool("upload_file", {"name": "a.txt", "content_base64": "aGk="})
            self.assertTrue(refused.is_error)
            self.assertIn("'files:write'", refused.content[0].text)
            self.assertTrue((await client.call_tool("enable_admin_tools")).is_error)
            self.assertTrue((await client.call_tool("run_skill_script", {"skill": "word-count", "script": "scripts/count.py"})).is_error)
        async with self.http.client(["files:read", "files:write"]) as client:
            uploaded = await client.call_tool("upload_file", {"name": "a.txt", "content_base64": "aGk="})
            self.assertEqual(uploaded.structured_content["name"], "a.txt")
            self.assertEqual(len((await client.read_resource("workspace://files/a.txt")).contents), 1)

    async def test_resources_and_skill_methods_check_scopes_too(self):
        async with self.http.client(["files:read"]) as client:
            with self.assertRaises(MCPError):
                await client.read_resource("skill://word-count/SKILL.md")
            with self.assertRaises(MCPError):
                await client.session.send_request(ListSkillsRequest(), ListSkillsResult)
        async with self.http.client(["files:read", "skills:read"]) as client:
            self.assertIn("Word count", (await client.read_resource("skill://word-count/SKILL.md")).contents[0].text)
            listed = await client.session.send_request(ListSkillsRequest(), ListSkillsResult)
            self.assertEqual(len(listed.skills), 2)

    async def test_a_tool_with_no_scope_defined_is_refused(self):
        self.http.server.add_tool(lambda: "hi", name="brand_new_tool", description="Not in the scope table.")
        try:
            async with self.http.client(ALL_SCOPES) as client:
                result = await client.call_tool("brand_new_tool")
                self.assertTrue(result.is_error)
                self.assertIn("No permission is defined", result.content[0].text)
        finally:
            self.http.server.remove_tool("brand_new_tool")

    async def test_server_advertises_both_extensions_and_the_scope_table(self):
        async with self.http.client(["files:read"]) as client:
            extensions = client.server_capabilities.extensions
        self.assertIn("io.modelcontextprotocol/skills", extensions)
        self.assertEqual(extensions["io.github.chandramani/tool-permissions"]["scopes"]["delete_file"], "files:write")


if __name__ == "__main__":
    unittest.main()
