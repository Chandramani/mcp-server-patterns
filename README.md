# mcp-server-patterns

A reference MCP server that shows, in working code, the practices that make a server safe and pleasant for an AI client to use: tool hints, confirmation by elicitation, telling clients when tools change, file upload and download, long-running work, and skills with scripts.

It is one small server (a file workspace with background jobs and skills) so every pattern has something real to act on. Each pattern is marked in `mcp_patterns/server.py` with a `# Pattern:` comment.

Built on the official MCP Python SDK, version 2 (`mcp` 2.3, protocol `2026-07-28`). Every pattern is tested end to end through a real client session.

## Run it

Python 3.10 or later.

```
pip install -r requirements.txt
python -m mcp_patterns                       # stdio, for a local client
python -m mcp_patterns --http --port 8000    # streamable HTTP on localhost
python -m unittest discover -s tests         # 43 tests
```

To use it from a client that launches servers over stdio, point it at `python -m mcp_patterns --workspace /path/to/files --skills /path/to/skills`.

## The patterns

| Pattern | Tools and resources that show it |
|---|---|
| [Tool hints](#1-tool-hints) | every tool |
| [Structured output](#2-structured-output) | `list_files`, `upload_file`, `get_job` and others |
| [Errors the model can act on](#3-errors-the-model-can-act-on) | every tool |
| [Confirmation by elicitation](#4-confirmation-by-elicitation) | `delete_file`, `purge_workspace`, `run_skill_script` |
| [Telling clients when tools change](#5-telling-clients-when-tools-change) | `enable_admin_tools`, `disable_admin_tools`, `set_upload_limit` |
| [Uploading files](#6-uploading-files) | `upload_file`, `begin_upload`, `upload_part`, `finish_upload` |
| [Downloading files](#7-downloading-files) | `get_download_link`, `workspace://files/{name}`, `download_part` |
| [Long-running work](#8-long-running-work) | `verify_files`, `start_export_job`, `get_job`, `cancel_job`, `jobs://{id}` |
| [Skills and running their scripts](#9-skills-and-running-their-scripts) | `list_skills`, `skill://{name}/{path}`, `run_skill_script`, `reload_skills` |
| [Server basics](#10-server-basics) | instructions, lifespan, logging, transport security |

### 1. Tool hints

Every tool declares what kind of action it is, so a client can decide how careful to be: run read-only tools freely, ask the user before destructive ones.

```python
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)

@mcp.tool(title="Delete a file", annotations=DESTRUCTIVE)
```

| Hint | Meaning | Example here |
|---|---|---|
| `read_only_hint` | Changes nothing | `list_files`, `get_job` |
| `destructive_hint` | May overwrite or delete | `delete_file`, `upload_file` (it can overwrite) |
| `idempotent_hint` | Calling twice is the same as once | `delete_file` yes, `start_export_job` no |
| `open_world_hint` | Reaches outside the server's own data | `run_skill_script` |

Hints are advice to the client, not security. The server still checks everything itself. Every tool also has a `title` for people and a description written for the model.

### 2. Structured output

Tools return typed data, not prose for the model to parse. A Pydantic return type becomes the tool's published output schema, and the result is validated against it.

```python
class FileInfo(BaseModel):
    name: str
    size: int = Field(description="Size in bytes.")
    sha256: str
    mime_type: str
    uri: str = Field(description="Resource URI to read the file's bytes from.")

def upload_file(name: str, content_base64: str, overwrite: bool = False) -> FileInfo: ...
```

### 3. Errors the model can act on

A mistake the model can fix is raised as `ToolError` with a message that says what to do next. It is never returned as ordinary text, because the `is_error` flag is what the client acts on.

```python
raise ToolError("'report.pdf' already exists. Pass overwrite=true to replace it.")
```

Anything unexpected surfaces to the model as a bare "Error executing tool", with the detail in the server's log and not in the model's context.

### 4. Confirmation by elicitation

Before a destructive action, the server asks the user, through the client, with a typed question. The question is asked by a resolver that runs before the tool body:

```python
async def ask_before_delete(name: str, confirm: bool, ctx: Context) -> Confirmation | Elicit[Confirmation]:
    if confirm or not state.files.exists(name):
        return Confirmation(confirm=confirm)          # nothing to ask
    if supports_elicitation(ctx):
        return Elicit(f"Delete {name!r} from the workspace? This can't be undone.", Confirmation)
    return Confirmation(confirm=False)

@mcp.tool(annotations=DESTRUCTIVE)
async def delete_file(name: str, decision: Annotated[ElicitationResult[Confirmation], Resolve(ask_before_delete)],
                      confirm: bool = False) -> DeleteResult: ...
```

What this gets right:

- **Works on old and new protocol versions.** On `2026-07-28` the server can't call the client mid-request, so asking inline with `ctx.elicit()` fails. A resolver works on both.
- **The resolved argument is hidden from the model.** `decision` isn't in the tool's input schema, so the model can't supply the user's answer itself.
- **Decline and cancel both mean no.** Only an explicit accept with `confirm: true` goes ahead.
- **Nothing is asked when there's nothing to ask about**, such as deleting a file that doesn't exist.
- **Clients that can't show a question still work.** The tool refuses and tells the model to ask the user and call again with `confirm=true`.
- **Questions are flat forms.** Elicitation schemas allow only simple fields. Never use one to collect a password or key; the SDK has a separate URL mode for that.

### 5. Telling clients when tools change

When the set of tools changes, the server publishes an event and listening clients refetch the list. Three cases are shown:

| Case | Tool | What happens |
|---|---|---|
| Added | `enable_admin_tools` | `mcp.add_tool(...)`, then `await ctx.notify_tools_changed()` |
| Removed | `disable_admin_tools` | `mcp.remove_tool(...)`, then notify |
| Updated | `set_upload_limit` | `upload_file` is removed and re-added with a new description, then notify |

The client side:

```python
async with client.listen(tools_list_changed=True) as subscription:
    async for event in subscription:
        tools = await client.list_tools(cache_mode="refresh")
```

- **No event when nothing changed.** Enabling tools that are already on is a no-op.
- **Events from outside a request** go through the subscription bus: `await bus.publish(ToolsListChanged())`. Background jobs use the same route to announce progress.
- **The in-memory bus is one process.** Several replicas need a shared bus, which the SDK leaves to you.

### 6. Uploading files

MCP has no upload primitive, so files arrive as base64 in tool arguments. Two paths:

- **Small files:** `upload_file(name, content_base64)` in one call.
- **Large files:** `begin_upload` (declaring the size and an optional SHA-256), `upload_part` repeatedly, then `finish_upload`, which checks the size and checksum before saving.

Everything a client sends is treated as hostile:

| Risk | Defence |
|---|---|
| Path traversal in the name | Names must match a strict pattern, with no folders, then pass the SDK's `safe_join` |
| Oversized files | A cap per call, per part and per file |
| Corrupt or partial uploads | Size and checksum verified on finish. A mismatch discards the upload. |
| Half-written files | Written to a temporary file, then renamed into place |
| Accidental overwrite | Refused unless `overwrite=true` |
| Abandoned uploads | The number in progress is capped |

Parts can arrive in any order, and sending a part twice is harmless, so a client can retry safely.

### 7. Downloading files

Three ways, cheapest for the model first:

1. **A link, not the bytes.** `get_download_link` returns a `ResourceLink` with the name, size and type. The model passes it on without the file ever entering its context.
2. **A resource read.** `workspace://files/{name}` returns the bytes to a client that wants them.
3. **In parts.** `download_part(name, offset, length)` for files too large to read at once.

### 8. Long-running work

Two patterns, for two situations.

**Inline, with progress** (`verify_files`). Use when the caller is willing to wait. The tool reports progress as it goes and cleans up in `finally`, so a call the client cancels leaves nothing behind.

```python
try:
    for position, file_name in enumerate(names, start=1):
        ...
        await ctx.report_progress(position, len(names), f"Verified {file_name}")
finally:
    marker.unlink(missing_ok=True)   # runs on success, on error and on cancellation
```

**As a background job** (`start_export_job`). Use when the work may outlast the caller's patience. The tool returns a job id at once. The client then polls `get_job`, or subscribes to the job's resource and refetches on each event:

```python
job = (await client.call_tool("start_export_job", {})).structured_content
async with client.listen(resource_subscriptions=[job["uri"]]) as subscription:
    async for _ in subscription:
        status = (await client.call_tool("get_job", {"job_id": job["id"]})).structured_content
        if status["status"] in ("succeeded", "failed", "cancelled"):
            break
```

- Jobs can be cancelled with `cancel_job`, and cancelling a finished job is harmless.
- The number of running jobs is capped.
- Jobs live in a task group owned by the server's lifespan, so shutting down cancels them.
- A job's result is a pointer to a file, not the file's contents.

**About MCP tasks.** The specification's built-in task support was removed and is returning as an extension, which the Python SDK does not implement yet. The job pattern here is what to use until it does. Jobs are held in memory, so they are lost on restart and don't work across several server processes. Use a shared store and queue for that.

### 9. Skills and running their scripts

A skill is a folder with a `SKILL.md` whose front matter gives a name and description, plus optional scripts. Two samples are in `skills/`.

- **Listing is cheap.** `list_skills` returns names, descriptions and a file manifest with checksums, not the instructions.
- **Instructions load on demand.** Each file is a resource at `skill://<name>/<path>`. The model reads `SKILL.md` only when it decides to use the skill, so unused skills cost nothing.
- **New and changed skills are announced.** `reload_skills` rescans the folder and publishes a resources-changed event if anything changed.

Running a skill's script is the riskiest thing this server does, so `run_skill_script` is fenced in:

| Guard | What it does |
|---|---|
| Declared scripts only | Only scripts named in the skill's `allowed-scripts`, under `scripts/`, and only Python |
| User approval | The user is asked before a skill's first run, and shown the scripts and a digest |
| Approval tied to content | Approval covers the exact files approved. Change any file and it lapses. |
| No shell | Arguments are passed as a list, so they can't be read as commands |
| Isolation | Isolated interpreter (`-I`), minimal environment, temporary working directory |
| Limits | A time limit and an output limit |
| Off the event loop | The script runs in a worker thread, so the server stays responsive |

**These limits reduce damage. They are not a sandbox.** An approved script can read and write whatever the server's user can. To run skills you don't trust, run the server in a container or virtual machine with only the workspace mounted.

The SDK's documentation describes a Skills extension (`skills/list`, `skills/get`) that is not in the released version used here. This server follows the same convention, `SKILL.md` files served as `skill://` resources, with plain tools and resources.

### 10. Server basics

- **Instructions.** The server tells the client how its tools fit together (`MCPServer(instructions=...)`).
- **Lifespan.** Startup and shutdown live in one place, and background work can't outlive the server.
- **Logging.** Python `logging` to stderr. On stdio, stdout carries the protocol, so the server never prints.
- **Async where it matters.** The SDK runs a plain `def` tool in a worker thread. Tools that start or cancel background work are `async def` so they run on the event loop.
- **Transport security.** Over HTTP only localhost is accepted by default, which blocks DNS rebinding. A public host name has to be allowed by name with `--allowed-host`.
- **Resource paths.** The SDK rejects `..`, absolute paths and null bytes in resource URIs before a handler runs. The stores check again.

## Layout

| File | Contents |
|---|---|
| `mcp_patterns/server.py` | Every tool, resource and notification |
| `mcp_patterns/files.py` | The file store: safe names, limits, uploads in parts |
| `mcp_patterns/jobs.py` | Background jobs: start, status, cancel |
| `mcp_patterns/skills.py` | Skill discovery, manifests, approvals and the script runner |
| `mcp_patterns/__main__.py` | stdio and HTTP entry point |
| `skills/` | Two sample skills, one with a script |
| `tests/` | Unit tests for the stores, and end-to-end tests through a client |

## Not included

- **Authentication.** The server has none. The SDK supports acting as an OAuth resource server (`token_verifier=` and `auth=`). Add it before exposing this over a network, and scope the workspace per user.
- **Multi-process state.** Jobs, pending uploads, skill approvals and the subscription bus are in memory.
- **A real sandbox** for scripts. See above.
- **Sampling, prompts and completions.** Left out to keep the server focused.
- **Pagination.** `MCPServer` returns lists in one page. Paginating needs the SDK's low-level server.
- **Older SDK versions.** This targets `mcp` 2.x. Version 1 used different names (`FastMCP`, camel-case fields).

## What has and hasn't been tested

- Tested: all patterns through the SDK's in-memory client on protocol `2026-07-28`, and a startup and tool call over real stdio.
- Not tested: a live HTTP deployment, a legacy-protocol client, or any specific desktop or IDE client. Client support for elicitation, subscriptions and resource links varies, so check the ones you care about.
