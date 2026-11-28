"""Skills over MCP: the `io.modelcontextprotocol/skills` extension (SEP-2640).

A client that supports the extension discovers skills with two protocol methods
instead of a tool call:

- `skills/list` returns every skill: the URI of its SKILL.md, its front matter,
  and a manifest of its files with a SHA-256 digest and size for each.
- `skills/get` returns one skill by the URI of its SKILL.md.

The files themselves are ordinary resources under `skill://<name>/<path>`, read
with `resources/read`. The client is expected to check what it reads against the
digest in the manifest.

Version note. The TypeScript SDK ships this extension (`@modelcontextprotocol/server`
2.4.0). The Python SDK has it on its main branch (`mcp.server.skills`) but not in
a release as of `mcp` 2.3.0, so it is implemented here on the SDK's public
extension API, with the same identifier, method names and field names. When the
Python SDK releases its own, `SkillsExtension` can be replaced by it.

The `list_skills` tool stays as a fallback for clients without the extension.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel

from mcp import MCPError
from mcp.server.extension import Extension, MethodBinding
from mcp.types import INVALID_PARAMS, PaginatedRequestParams, Request, RequestParams, Result

from .skills import Skill, SkillLibrary

EXTENSION_ID = "io.modelcontextprotocol/skills"
METHOD_LIST = "skills/list"
METHOD_GET = "skills/get"


class SkillResource(BaseModel):
    uri: str
    digest: str   # "sha256:" followed by 64 lowercase hex characters
    size: int


class SkillEntry(BaseModel):
    uri: str                          # the skill's SKILL.md
    frontmatter: dict[str, Any]
    resources: list[SkillResource]    # every file in the skill, SKILL.md included


class ListSkillsParams(PaginatedRequestParams):
    pass


class ListSkillsResult(Result):
    skills: list[SkillEntry]


class GetSkillParams(RequestParams):
    uri: str


class GetSkillResult(Result):
    skill: SkillEntry


class ListSkillsRequest(Request[ListSkillsParams | None, Literal["skills/list"]]):
    method: Literal["skills/list"] = "skills/list"
    params: ListSkillsParams | None = None


class GetSkillRequest(Request[GetSkillParams, Literal["skills/get"]]):
    method: Literal["skills/get"] = "skills/get"
    params: GetSkillParams


def entry(skill: Skill) -> SkillEntry:
    return SkillEntry(uri=skill.uri, frontmatter=dict(skill.frontmatter),
                      resources=[SkillResource(uri=f"skill://{skill.name}/{path}", digest=f"sha256:{digest}", size=size)
                                 for path, size, digest in skill.files])


class SkillsExtension(Extension):
    """Serves `skills/list` and `skills/get` from a SkillLibrary.

    `check` is called before each request and may raise to refuse it, which is
    how the server applies its permission rules to these methods.
    """

    identifier = EXTENSION_ID

    def __init__(self, library: SkillLibrary, check: Callable[[], None] | None = None):
        self.library = library
        self.check = check or (lambda: None)

    def methods(self) -> Sequence[MethodBinding]:
        return [MethodBinding(METHOD_LIST, ListSkillsParams, self._list),
                MethodBinding(METHOD_GET, GetSkillParams, self._get)]

    async def _list(self, ctx: Any, params: ListSkillsParams) -> ListSkillsResult:
        self.check()
        return ListSkillsResult(skills=[entry(skill) for skill in self.library.skills.values()])

    async def _get(self, ctx: Any, params: GetSkillParams) -> GetSkillResult:
        self.check()
        if not params.uri.endswith("/SKILL.md"):
            raise MCPError(code=INVALID_PARAMS, message=f"{params.uri!r} is not the URI of a SKILL.md")
        for skill in self.library.skills.values():
            if skill.uri == params.uri:
                return GetSkillResult(skill=entry(skill))
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown skill: {params.uri}")
