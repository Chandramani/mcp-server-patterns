"""The server: every tool, resource and notification, wired to the stores.

`build_server(workspace, skills)` returns a ready MCPServer. The patterns it
shows, each marked with a "Pattern:" comment where it happens:

- Tool hints, so a client knows which tools only read and which destroy.
- Structured output, so results are typed data and not prose to parse.
- Errors the model can act on, raised, never returned as text.
- Confirmation by elicitation, with a fallback for clients that can't ask.
- Telling clients when tools are added, removed or changed.
- Upload and download, whole and in parts, with a link in place of bytes.
- Long work two ways: inline with progress, and as a background job.
- Skills served as resources, and their scripts run behind an approval.
- Skills discovered through the Skills-over-MCP protocol methods.
- OAuth on the HTTP transport, with a permission (scope) for every tool.

Tools that start or cancel background work are `async def`. The SDK runs a plain
`def` tool in a worker thread, where it can't touch the event loop.

No `from __future__ import annotations` here: the SDK reads the tool
signatures at registration, and the resolver functions are local to
`build_server`.
"""
import base64
import contextlib
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import anyio
import anyio.to_thread
from pydantic import BaseModel, Field

from mcp.server import MCPServer
from mcp.server.extension import Extension
from mcp.server.mcpserver import AcceptedElicitation, Context, Elicit, ElicitationResult, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import InMemorySubscriptionBus, ResourceUpdated
from mcp.types import CallToolResult, ResourceLink, TextContent, ToolAnnotations

from .auth import TOOL_SCOPES, AuthConfig, JWTVerifier, Permissions
from .files import FileError, FileStore
from .jobs import Job, JobError, JobManager
from .skills import SkillError, SkillLibrary
from .skills_protocol import SkillsExtension

logger = logging.getLogger("mcp_patterns")   # Pattern: log with Python logging, to stderr. Never print() on stdio.

INSTRUCTIONS = """A file workspace with background jobs and skills.

Files: list_files, then upload_file for small files or begin_upload / upload_part / finish_upload for large ones.
To hand a file to the user, call get_download_link and pass the link on; read it yourself only if you need the contents.
Long work: start_export_job returns at once with a job id; check it with get_job.
Skills: call list_skills, read a skill's SKILL.md resource before using it, and follow its steps.
Destructive tools ask the user to confirm. If you are told to confirm, ask the user first; do not confirm for them."""

# Pattern: tool hints. They are advice to the client about how careful to be, not security.
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ADDITIVE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
REPLACES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)
RUNS_CODE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)
CONFIG = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


# Pattern: structured output. A typed return value becomes the tool's output schema.
class FileInfo(BaseModel):
    name: str
    size: int = Field(description="Size in bytes.")
    sha256: str
    mime_type: str
    uri: str = Field(description="Resource URI to read the file's bytes from.")


class UploadStatus(BaseModel):
    upload_id: str
    name: str
    received: int = Field(description="Bytes received so far.")
    total_size: int
    max_part_bytes: int = Field(description="Largest part the server accepts, before base64 encoding.")


class FilePart(BaseModel):
    name: str
    offset: int
    length: int = Field(description="Bytes in this part.")
    total_size: int
    done: bool = Field(description="True when this part reaches the end of the file.")
    content_base64: str


class DeleteResult(BaseModel):
    name: str
    deleted: bool
    reason: str = ""


class JobInfo(BaseModel):
    id: str
    kind: str
    status: str = Field(description="queued, running, succeeded, failed or cancelled.")
    progress: float = Field(description="From 0 to 1.")
    message: str
    result: dict | None = None
    error: str | None = None
    uri: str = Field(description="Resource URI for this job. Subscribe to it to be told when it changes.")


class SkillFile(BaseModel):
    path: str
    size: int
    sha256: str


class SkillInfo(BaseModel):
    name: str
    description: str
    uri: str = Field(description="Read this resource for the skill's instructions.")
    files: list[SkillFile]
    scripts: list[str] = Field(description="Scripts run_skill_script may run for this skill.")
    digest: str
    approved_to_run: bool


class ScriptResult(BaseModel):
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    truncated: bool


class ToolChange(BaseModel):
    changed: bool
    tools: list[str] = Field(description="Names of the tools affected.")


class Confirmation(BaseModel):
    confirm: bool = Field(description="Set to true to go ahead.")


@dataclass
class AppState:
    files: FileStore
    jobs: JobManager
    skills: SkillLibrary
    bus: InMemorySubscriptionBus
    cleanups: int = 0   # counts inline tasks that tidied up after themselves; read by the tests


def supports_elicitation(ctx: Context) -> bool:
    capabilities = ctx.client_capabilities
    return bool(capabilities and capabilities.elicitation is not None)


def confirmed(answer: object) -> bool:
    """True only for an explicit yes. Declining, cancelling and "confirm: false" are all a no."""
    if isinstance(answer, AcceptedElicitation):
        answer = answer.data
    return isinstance(answer, Confirmation) and answer.confirm


class ToolPermissions(Extension):
    """Pattern: one place decides who may call what. Every `tools/call` passes through here before
    the tool runs. The scope for each tool comes from one table, and a tool missing from the table
    is refused, so adding a tool can't accidentally open it to everyone."""

    identifier = "io.github.chandramani/tool-permissions"

    def __init__(self, permissions: Permissions):
        self.permissions = permissions

    def settings(self) -> dict:
        return {"scopes": TOOL_SCOPES}   # advertised, so a client can see what each tool needs

    async def intercept_tool_call(self, params, ctx, call_next):
        reason = self.permissions.missing(TOOL_SCOPES.get(params.name))
        if reason:
            logger.warning("Refused %s for %s: %s", params.name, self.permissions.subject(), reason)
            return CallToolResult(is_error=True, content=[TextContent(type="text", text=reason)])
        return await call_next(ctx)


def build_server(workspace: str | Path, skills: str | Path, name: str = "workspace",
                 auth: AuthConfig | None = None) -> MCPServer:
    """Build the server. Pass `auth` to require OAuth access tokens on the HTTP transport."""
    bus = InMemorySubscriptionBus()
    permissions = Permissions(enabled=auth is not None)

    async def job_changed(job: Job) -> None:
        # Pattern: resource-updated events from outside a request. The job runs in the background,
        # so it publishes straight to the bus; subscribers to jobs://<id> refetch.
        await bus.publish(ResourceUpdated(uri=job.uri))

    state = AppState(files=FileStore(workspace), jobs=JobManager(job_changed),
                     skills=SkillLibrary(skills, workspace), bus=bus)

    @contextlib.asynccontextmanager
    async def lifespan(server: MCPServer):
        # Pattern: lifespan owns what must be started and stopped. Background jobs live in this
        # task group, so shutting the server down cancels them instead of leaking them.
        async with anyio.create_task_group() as task_group:
            state.jobs.task_group = task_group
            try:
                yield state
            finally:
                task_group.cancel_scope.cancel()
                state.jobs.task_group = None

    # Pattern: skills over MCP. Clients that support the extension discover skills with
    # skills/list and skills/get; the list_skills tool below is the fallback for those that don't.
    extensions = [SkillsExtension(state.skills, check=lambda: permissions.require("skills:read"))]
    oauth = {}
    if auth:
        # Pattern: OAuth. The SDK answers unauthenticated requests with 401 and serves the metadata
        # that tells a client where to sign in; the verifier checks every token; the extension
        # above checks the scope for every tool call.
        extensions.append(ToolPermissions(permissions))
        oauth = {"token_verifier": JWTVerifier(auth), "auth": auth.settings()}
    mcp = MCPServer(name, instructions=INSTRUCTIONS, lifespan=lifespan, subscriptions=bus,
                    extensions=extensions, **oauth)
    mcp.state = state   # for tests and for code that embeds the server

    # ------------------------------------------------------------------ files

    @mcp.tool(title="List files", annotations=READ_ONLY)
    def list_files() -> list[FileInfo]:
        """List every file in the workspace with its size, checksum and resource URI."""
        return [FileInfo(**info) for info in state.files.list()]

    def upload_description() -> str:
        limit = state.files.max_part_bytes
        return (f"Upload a whole file in one call. For files up to {limit:,} bytes. "
                "Larger files must use begin_upload, upload_part and finish_upload. "
                "content_base64 is the file's bytes, base64 encoded.")

    def upload_file(name: str, content_base64: str, overwrite: bool = False) -> FileInfo:
        # Pattern: errors. A mistake the model can fix is raised as ToolError with what to do next.
        # Never return an error as normal text: the is_error flag is what the client acts on.
        try:
            data = state.files.decode(content_base64)
            if len(data) > state.files.max_part_bytes:
                raise FileError(f"{len(data):,} bytes is too big for one call. Use begin_upload, "
                                "upload_part and finish_upload.")
            return FileInfo(**state.files.write(name, data, overwrite))
        except FileError as error:
            raise ToolError(str(error)) from error

    mcp.add_tool(upload_file, title="Upload a file", description=upload_description(), annotations=REPLACES)

    @mcp.tool(title="Begin a large upload", annotations=ADDITIVE)
    def begin_upload(name: str, total_size: int, sha256: str | None = None, overwrite: bool = False) -> UploadStatus:
        """Start uploading a large file in parts. Returns an upload_id for upload_part and finish_upload.

        total_size is the file's size in bytes. sha256, if given, is checked when the upload finishes.
        """
        try:
            upload_id = state.files.begin(name, total_size, sha256, overwrite)
        except FileError as error:
            raise ToolError(str(error)) from error
        return UploadStatus(upload_id=upload_id, name=name, received=0, total_size=total_size,
                            max_part_bytes=state.files.max_part_bytes)

    @mcp.tool(title="Upload one part", annotations=ADDITIVE)
    def upload_part(upload_id: str, index: int, content_base64: str) -> UploadStatus:
        """Send one part of a large upload. Parts are numbered from 0. Sending a part again replaces it."""
        try:
            upload = state.files.add_part(upload_id, index, state.files.decode(content_base64))
        except FileError as error:
            raise ToolError(str(error)) from error
        return UploadStatus(upload_id=upload_id, name=upload.name, received=upload.received,
                            total_size=upload.total_size, max_part_bytes=state.files.max_part_bytes)

    @mcp.tool(title="Finish a large upload", annotations=REPLACES)
    def finish_upload(upload_id: str) -> FileInfo:
        """Join the parts, check the size and checksum, and save the file."""
        try:
            return FileInfo(**state.files.finish(upload_id))
        except FileError as error:
            raise ToolError(str(error)) from error

    # Pattern: download. Three ways, cheapest for the model first.
    @mcp.tool(title="Get a download link", annotations=READ_ONLY)
    def get_download_link(name: str) -> ResourceLink:
        """Get a link to a file without loading its contents. Pass the link to the user or another tool."""
        try:
            info = state.files.info(name)
        except FileError as error:
            raise ToolError(str(error)) from error
        return ResourceLink(type="resource_link", name=info["name"], uri=info["uri"],
                            mime_type=info["mime_type"], size=info["size"])

    @mcp.resource("workspace://files/{name}", mime_type="application/octet-stream",
                  description="The bytes of a file in the workspace.")
    def file_bytes(name: str) -> bytes:
        permissions.require("files:read")   # resources are not tool calls, so they check for themselves
        return state.files.read(name)

    @mcp.tool(title="Download one part", annotations=READ_ONLY)
    def download_part(name: str, offset: int = 0, length: int = 262_144) -> FilePart:
        """Read part of a file as base64, for files too large to read at once. Repeat until done is true."""
        try:
            info = state.files.info(name)
            length = min(length, state.files.max_part_bytes)
            data = state.files.read(name, offset, length)
        except FileError as error:
            raise ToolError(str(error)) from error
        return FilePart(name=name, offset=offset, length=len(data), total_size=info["size"],
                        done=offset + len(data) >= info["size"], content_base64=base64.b64encode(data).decode())

    # Pattern: confirmation by elicitation. The question is asked by a resolver, before the tool
    # body runs, and works on old and new protocol versions. A client that can't show a question
    # isn't failed: the tool tells the model to ask the user and call again with confirm=true.
    async def ask_before_delete(name: str, confirm: bool, ctx: Context) -> Confirmation | Elicit[Confirmation]:
        try:
            exists = state.files.exists(name)
        except FileError:
            exists = False
        if confirm or not exists:
            return Confirmation(confirm=confirm)   # nothing to ask: already confirmed, or nothing to delete
        if supports_elicitation(ctx):
            return Elicit(f"Delete {name!r} from the workspace? This can't be undone.", Confirmation)
        return Confirmation(confirm=False)

    @mcp.tool(title="Delete a file", annotations=DESTRUCTIVE)
    async def delete_file(name: str, decision: Annotated[ElicitationResult[Confirmation], Resolve(ask_before_delete)],
                          confirm: bool = False) -> DeleteResult:
        """Delete a file. The user is asked to confirm. Only pass confirm=true after the user has said yes."""
        try:
            if not state.files.exists(name):
                return DeleteResult(name=name, deleted=False, reason="No such file.")
        except FileError as error:
            raise ToolError(str(error)) from error
        if not confirmed(decision):
            return DeleteResult(name=name, deleted=False,
                                reason="Not confirmed. Ask the user, then call again with confirm=true.")
        state.files.delete(name)
        return DeleteResult(name=name, deleted=True)

    # ------------------------------------------------- tools that come and go

    # Pattern: telling clients the tool list changed. Change the tools, then publish the event.
    # Clients listening for it refetch the list. Three cases: added, removed, and updated.
    async def ask_before_purge(confirm: bool, ctx: Context) -> Confirmation | Elicit[Confirmation]:
        if confirm or not supports_elicitation(ctx):
            return Confirmation(confirm=confirm)
        return Elicit("Delete every file in the workspace? This can't be undone.", Confirmation)

    async def purge_workspace(decision: Annotated[ElicitationResult[Confirmation], Resolve(ask_before_purge)],
                              confirm: bool = False) -> int:
        """Delete every file in the workspace. Returns how many were deleted."""
        if not confirmed(decision):
            raise ToolError("Not confirmed. Ask the user, then call again with confirm=true.")
        names = [info["name"] for info in state.files.list()]
        for file_name in names:
            state.files.delete(file_name)
        return len(names)

    def tool_names() -> set[str]:
        return {tool.name for tool in mcp._tool_manager.list_tools()}

    @mcp.tool(title="Turn admin tools on", annotations=CONFIG)
    async def enable_admin_tools(ctx: Context) -> ToolChange:
        """Add the admin tools (purge_workspace) to this server. Clients are told the tool list changed."""
        if "purge_workspace" in tool_names():
            return ToolChange(changed=False, tools=["purge_workspace"])   # idempotent: no event for no change
        mcp.add_tool(purge_workspace, title="Delete every file", annotations=DESTRUCTIVE)
        await ctx.notify_tools_changed()
        return ToolChange(changed=True, tools=["purge_workspace"])

    @mcp.tool(title="Turn admin tools off", annotations=CONFIG)
    async def disable_admin_tools(ctx: Context) -> ToolChange:
        """Remove the admin tools. Clients are told the tool list changed."""
        if "purge_workspace" not in tool_names():
            return ToolChange(changed=False, tools=["purge_workspace"])
        mcp.remove_tool("purge_workspace")
        await ctx.notify_tools_changed()
        return ToolChange(changed=True, tools=["purge_workspace"])

    @mcp.tool(title="Set the single-call upload limit", annotations=CONFIG)
    async def set_upload_limit(max_kilobytes: int, ctx: Context) -> ToolChange:
        """Change how large a file upload_file accepts in one call. upload_file's description is
        updated to match, and clients are told the tool list changed."""
        if not 1 <= max_kilobytes <= 4096:
            raise ToolError("max_kilobytes must be between 1 and 4096.")
        if state.files.max_part_bytes == max_kilobytes * 1024:
            return ToolChange(changed=False, tools=["upload_file"])
        state.files.max_part_bytes = max_kilobytes * 1024
        mcp.remove_tool("upload_file")   # an updated tool is the old one replaced, then announced
        mcp.add_tool(upload_file, title="Upload a file", description=upload_description(), annotations=REPLACES)
        await ctx.notify_tools_changed()
        return ToolChange(changed=True, tools=["upload_file"])

    # -------------------------------------------------------------- long work

    # Pattern: long work, inline. Right when the caller is willing to wait: report progress so the
    # client can show it, and tidy up in `finally` so a cancelled call leaves nothing behind.
    @mcp.tool(title="Verify every file", annotations=READ_ONLY)
    async def verify_files(ctx: Context, pause_seconds: float = 0.0) -> dict[str, str]:
        """Recompute the checksum of every file, reporting progress. Returns file name to sha256.

        pause_seconds adds a wait per file, to make the progress visible when trying this out.
        """
        names = [info["name"] for info in state.files.list()]
        marker = state.files.root / ".verify-in-progress"
        marker.write_text("running")
        checksums = {}
        try:
            for position, file_name in enumerate(names, start=1):
                await anyio.sleep(min(max(pause_seconds, 0.0), 5.0))   # a cancelled call stops here
                checksums[file_name] = hashlib.sha256(state.files.read(file_name)).hexdigest()
                await ctx.report_progress(position, len(names), f"Verified {file_name}")
        finally:
            marker.unlink(missing_ok=True)   # runs on success, on error and on cancellation
            state.cleanups += 1
        return checksums

    # Pattern: long work, as a job. Right when the work may outlast the caller's patience: return
    # an id at once, keep working in the background, and let the client poll or subscribe.
    @mcp.tool(title="Start an export job", annotations=ADDITIVE)
    async def start_export_job(pause_seconds: float = 0.0) -> JobInfo:   # async: it starts a task on the event loop
        """Start building a manifest of the workspace in the background. Returns at once with a job id.

        Check it with get_job, or subscribe to the job's uri. The result names the manifest file.
        """
        pause = min(max(pause_seconds, 0.0), 5.0)

        async def export(job: Job) -> dict:
            entries = []
            files = state.files.list()
            for position, info in enumerate(files, start=1):
                await anyio.sleep(pause)
                entries.append({"name": info["name"], "size": info["size"], "sha256": info["sha256"]})
                await job.update(position / max(len(files), 1), f"Listed {info['name']}")
            manifest = f"export-{job.id}.json"
            saved = state.files.write(manifest, json.dumps(entries, indent=2).encode(), overwrite=True)
            return {"file": manifest, "uri": saved["uri"], "files_listed": len(entries)}

        try:
            return JobInfo(**state.jobs.start("export", export).public())
        except JobError as error:
            raise ToolError(str(error)) from error

    @mcp.tool(title="Check a job", annotations=READ_ONLY)
    def get_job(job_id: str) -> JobInfo:
        """Get a job's status, progress and, once it has succeeded, its result."""
        try:
            return JobInfo(**state.jobs.get(job_id).public())
        except JobError as error:
            raise ToolError(str(error)) from error

    @mcp.tool(title="Cancel a job", annotations=DESTRUCTIVE)
    async def cancel_job(job_id: str) -> JobInfo:   # async: cancelling must happen on the event loop
        """Ask a running job to stop. A job that has already finished is returned unchanged."""
        try:
            return JobInfo(**state.jobs.cancel(job_id).public())
        except JobError as error:
            raise ToolError(str(error)) from error

    @mcp.resource("jobs://{job_id}", mime_type="application/json",
                  description="A background job's status. Subscribe to be told when it changes.")
    def job_resource(job_id: str) -> dict:
        permissions.require("files:read")
        return state.jobs.get(job_id).public()

    # ----------------------------------------------------------------- skills

    # Pattern: skills. Listing is cheap (names and descriptions). The instructions are a resource,
    # loaded only when a skill is used, so unused skills cost the model nothing.
    @mcp.tool(title="List skills", annotations=READ_ONLY)
    def list_skills() -> list[SkillInfo]:
        """List the skills available, with each one's description, files and whether it may run scripts.

        Read a skill's uri for its instructions before using it.
        """
        return [SkillInfo(**skill.summary(state.skills.is_approved(skill.name)))
                for skill in state.skills.skills.values()]

    @mcp.resource("skill://{name}/{+path}", description="A file from a skill, such as SKILL.md.")
    def skill_file(name: str, path: str) -> str:
        permissions.require("skills:read")
        return state.skills.read_file(name, path).decode("utf-8", errors="replace")

    @mcp.tool(title="Reload skills", annotations=CONFIG)
    async def reload_skills(ctx: Context) -> dict[str, list[str]]:
        """Rescan the skills folder. Returns the skills added, removed and changed.

        Clients are told the resource list changed if anything did. A changed skill loses its
        approval to run scripts.
        """
        changes = state.skills.reload()
        if any(changes.values()):
            await ctx.notify_resources_changed()
        return changes

    # Pattern: running external code behind an approval. The user approves a skill once; the
    # approval covers exactly the files they approved and lapses if any of them changes.
    async def ask_before_running(skill: str, approve: bool, ctx: Context) -> Confirmation | Elicit[Confirmation]:
        if state.skills.is_approved(skill) or skill not in state.skills.skills:
            return Confirmation(confirm=True)    # already approved, or the tool will report the bad name
        if approve or not supports_elicitation(ctx):
            return Confirmation(confirm=approve)
        loaded = state.skills.get(skill)
        return Elicit(f"Allow the skill {skill!r} to run its scripts on this machine? "
                      f"Scripts: {', '.join(loaded.allowed_scripts) or 'none'}. "
                      f"Skill digest: {loaded.digest[:12]}.", Confirmation)

    @mcp.tool(title="Run a skill's script", annotations=RUNS_CODE)
    async def run_skill_script(skill: str, script: str,
                               decision: Annotated[ElicitationResult[Confirmation], Resolve(ask_before_running)],
                               arguments: list[str] | None = None, approve: bool = False) -> ScriptResult:
        """Run one of a skill's declared scripts and return its output.

        The user must approve a skill before its first run. Only pass approve=true after the user
        has said yes. Scripts run with a time limit and can read the workspace.
        """
        try:
            state.skills.get(skill)
            if not state.skills.is_approved(skill):
                if not confirmed(decision):
                    raise SkillError(f"The user has not approved running scripts from {skill!r}. "
                                     "Ask them, then call again with approve=true.")
                state.skills.approve(skill)
                logger.info("Skill %s approved to run scripts", skill)
            # The script blocks, so it runs in a worker thread and the server stays responsive.
            result = await anyio.to_thread.run_sync(state.skills.run_script, skill, script, list(arguments or []))
        except SkillError as error:
            raise ToolError(str(error)) from error
        return ScriptResult(**result)

    return mcp
