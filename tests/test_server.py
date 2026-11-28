"""End-to-end tests: a real MCP client talking to the server in memory."""
import asyncio
import base64
import functools
import hashlib
import json
import logging
import shutil
import tempfile
import unittest
from pathlib import Path

from mcp import Client, MCPError
from mcp.types import ElicitResult, ResourceLink

from mcp_patterns.server import build_server
from mcp_patterns.skills_protocol import (GetSkillParams, GetSkillRequest, GetSkillResult,
                                          ListSkillsRequest, ListSkillsResult)

ROOT = Path(__file__).resolve().parent.parent
logging.disable(logging.CRITICAL)   # the server logs every refused call; keep test output readable


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class ServerTestCase(unittest.IsolatedAsyncioTestCase):
    """Each test runs inside one client session, opened and closed in the test's own task."""

    answer = "accept"            # how the pretend user answers a question: accept, decline or cancel
    can_be_asked = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for name, method in list(vars(cls).items()):
            if name.startswith("test_"):
                setattr(cls, name, cls._in_session(method))

    @staticmethod
    def _in_session(method):
        @functools.wraps(method)
        async def run(self):
            with tempfile.TemporaryDirectory() as tmp:
                self.skills_dir = Path(tmp) / "skills"
                shutil.copytree(ROOT / "skills", self.skills_dir)
                self.server = build_server(Path(tmp) / "workspace", self.skills_dir)
                self.questions = []

                async def on_question(context, params):
                    self.questions.append(params.message)
                    content = {"confirm": True} if self.answer == "accept" else None
                    return ElicitResult(action=self.answer, content=content)

                callback = on_question if self.can_be_asked else None
                async with Client(self.server, elicitation_callback=callback) as self.client:
                    await self.prepare()
                    await method(self)
        return run

    async def prepare(self):
        """Per-class setup that needs the client."""

    async def call(self, tool, **arguments):
        return await self.client.call_tool(tool, arguments)

    async def data(self, tool, **arguments):
        result = await self.call(tool, **arguments)
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def error(self, tool, **arguments):
        result = await self.call(tool, **arguments)
        self.assertTrue(result.is_error, result.structured_content)
        return result.content[0].text

    async def tools(self):
        return {tool.name: tool for tool in (await self.client.list_tools(cache_mode="refresh")).tools}


class HintTests(ServerTestCase):
    async def test_every_tool_declares_its_hints_title_and_description(self):
        tools = await self.tools()
        self.assertEqual(len(tools), 18)
        for name, tool in tools.items():
            self.assertIsNotNone(tool.annotations, name)
            self.assertIsNotNone(tool.annotations.read_only_hint, name)
            self.assertTrue(tool.title and tool.description, name)

    async def test_hints_match_what_the_tools_do(self):
        tools = await self.tools()
        read_only = {name for name, tool in tools.items() if tool.annotations.read_only_hint}
        self.assertEqual(read_only, {"list_files", "get_download_link", "download_part", "verify_files",
                                     "get_job", "list_skills"})
        destructive = {name for name, tool in tools.items()
                       if not tool.annotations.read_only_hint and tool.annotations.destructive_hint}
        self.assertEqual(destructive, {"upload_file", "finish_upload", "delete_file", "cancel_job", "run_skill_script"})
        self.assertTrue(tools["run_skill_script"].annotations.open_world_hint)
        self.assertFalse(tools["delete_file"].annotations.open_world_hint)

    async def test_typed_tools_publish_an_output_schema_and_hide_resolved_arguments(self):
        tools = await self.tools()
        self.assertEqual(set(tools["upload_file"].output_schema["properties"]), {"name", "size", "sha256", "mime_type", "uri"})
        self.assertEqual(set(tools["delete_file"].input_schema["properties"]), {"name", "confirm"})
        self.assertIsNone(tools["get_download_link"].output_schema)   # it returns a link, not data

    async def test_server_gives_instructions(self):
        self.assertIn("get_download_link", self.client.instructions)


class FileTests(ServerTestCase):
    async def test_upload_then_download_three_ways(self):
        payload = bytes(range(256)) * 3
        info = await self.data("upload_file", name="data.bin", content_base64=b64(payload))
        self.assertEqual((info["size"], info["sha256"]), (768, hashlib.sha256(payload).hexdigest()))

        link = (await self.call("get_download_link", name="data.bin")).content[0]
        self.assertIsInstance(link, ResourceLink)
        self.assertEqual((link.uri, link.size, link.mime_type), ("workspace://files/data.bin", 768, "application/octet-stream"))

        read = await self.client.read_resource(link.uri)
        self.assertEqual(base64.b64decode(read.contents[0].blob), payload)

        received, offset = b"", 0
        while True:
            part = await self.data("download_part", name="data.bin", offset=offset, length=300)
            received += base64.b64decode(part["content_base64"])
            offset += part["length"]
            if part["done"]:
                break
        self.assertEqual(received, payload)

    async def test_large_file_goes_up_in_parts(self):
        payload = b"x" * 2_500_000
        status = await self.data("begin_upload", name="big.bin", total_size=len(payload),
                                 sha256=hashlib.sha256(payload).hexdigest())
        size = status["max_part_bytes"]
        for index in range(0, len(payload), size):
            status = await self.data("upload_part", upload_id=status["upload_id"], index=index // size,
                                     content_base64=b64(payload[index:index + size]))
        self.assertEqual(status["received"], len(payload))
        self.assertEqual((await self.data("finish_upload", upload_id=status["upload_id"]))["size"], len(payload))
        too_big = await self.error("upload_file", name="big2.bin", content_base64=b64(payload))
        self.assertIn("begin_upload", too_big)

    async def test_mistakes_come_back_as_errors_that_say_what_to_do(self):
        self.assertIn("not a valid file name", await self.error("upload_file", name="../escape", content_base64="aGk="))
        self.assertIn("not valid base64", await self.error("upload_file", name="a.txt", content_base64="***"))
        await self.data("upload_file", name="a.txt", content_base64="aGk=")
        self.assertIn("overwrite=true", await self.error("upload_file", name="a.txt", content_base64="aGk="))
        self.assertIn("list_files", await self.error("get_download_link", name="missing.txt"))
        self.assertIn("begin_upload first", await self.error("upload_part", upload_id="nope", index=0, content_base64="aGk="))

    async def test_resource_reads_cannot_leave_the_workspace(self):
        for uri in ["workspace://files/../../etc/passwd", "workspace://files/%2e%2e%2fsecret",
                    "skill://word-count/../../README.md", "skill://word-count/%2e%2e/release-notes/SKILL.md"]:
            with self.assertRaises(MCPError, msg=uri):
                await self.client.read_resource(uri)


class ConfirmationTests(ServerTestCase):
    async def prepare(self):
        await self.data("upload_file", name="a.txt", content_base64="aGk=")

    async def test_user_is_asked_and_yes_deletes(self):
        result = await self.data("delete_file", name="a.txt")
        self.assertEqual(result["deleted"], True)
        self.assertEqual(len(self.questions), 1)
        self.assertIn("'a.txt'", self.questions[0])

    async def test_declining_or_cancelling_keeps_the_file(self):
        for answer in ("decline", "cancel"):
            self.answer = answer
            result = await self.data("delete_file", name="a.txt")
            self.assertFalse(result["deleted"], answer)
        self.assertEqual([f["name"] for f in (await self.data("list_files"))["result"]], ["a.txt"])

    async def test_nothing_is_asked_when_there_is_nothing_to_delete(self):
        result = await self.data("delete_file", name="missing.txt")
        self.assertEqual((result["deleted"], result["reason"]), (False, "No such file."))
        self.assertEqual(self.questions, [])


class NoElicitationTests(ServerTestCase):
    can_be_asked = False

    async def test_client_that_cannot_be_asked_is_told_to_confirm_explicitly(self):
        await self.data("upload_file", name="a.txt", content_base64="aGk=")
        refused = await self.data("delete_file", name="a.txt")
        self.assertFalse(refused["deleted"])
        self.assertIn("confirm=true", refused["reason"])
        self.assertTrue((await self.data("delete_file", name="a.txt", confirm=True))["deleted"])

    async def test_scripts_need_explicit_approval_too(self):
        refused = await self.error("run_skill_script", skill="word-count", script="scripts/count.py")
        self.assertIn("approve=true", refused)


class ToolChangeTests(ServerTestCase):
    async def next_event(self, subscription):
        return await asyncio.wait_for(anext(aiter(subscription)), timeout=5)

    async def test_added_and_removed_tools_are_announced(self):
        async with self.client.listen(tools_list_changed=True) as subscription:
            self.assertNotIn("purge_workspace", await self.tools())
            self.assertTrue((await self.data("enable_admin_tools"))["changed"])
            self.assertEqual(type(await self.next_event(subscription)).__name__, "ToolsListChanged")
            self.assertIn("purge_workspace", await self.tools())

            self.assertFalse((await self.data("enable_admin_tools"))["changed"])   # no change, so no event
            self.assertTrue((await self.data("disable_admin_tools"))["changed"])
            self.assertEqual(type(await self.next_event(subscription)).__name__, "ToolsListChanged")
            self.assertNotIn("purge_workspace", await self.tools())
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(anext(aiter(subscription)), timeout=0.2)    # only two events were sent

    async def test_updated_tool_is_announced_and_its_description_changes(self):
        before = (await self.tools())["upload_file"].description
        async with self.client.listen(tools_list_changed=True) as subscription:
            await self.data("set_upload_limit", max_kilobytes=2)
            await self.next_event(subscription)
        after = (await self.tools())["upload_file"].description
        self.assertIn("1,048,576", before)
        self.assertIn("2,048", after)
        self.assertIn("too big", await self.error("upload_file", name="a.bin", content_base64=b64(b"x" * 3000)))
        self.assertIn("between 1 and 4096", await self.error("set_upload_limit", max_kilobytes=0))

    async def test_added_tool_works_and_asks_before_destroying(self):
        await self.data("upload_file", name="a.txt", content_base64="aGk=")
        await self.data("enable_admin_tools")
        self.answer = "decline"
        self.assertIn("Not confirmed", await self.error("purge_workspace"))
        self.answer = "accept"
        self.assertEqual((await self.data("purge_workspace"))["result"], 1)

    async def test_event_published_from_outside_a_request_reaches_listeners(self):
        from mcp.server.subscriptions import ToolsListChanged
        async with self.client.listen(tools_list_changed=True) as subscription:
            await self.server.state.bus.publish(ToolsListChanged())
            self.assertEqual(type(await self.next_event(subscription)).__name__, "ToolsListChanged")


class LongWorkTests(ServerTestCase):
    async def prepare(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            await self.data("upload_file", name=name, content_base64=b64(name.encode()))

    async def test_inline_work_reports_progress(self):
        seen = []

        async def on_progress(progress, total, message):
            seen.append((progress, total, message))

        result = await self.client.call_tool("verify_files", {}, progress_callback=on_progress)
        self.assertEqual(result.structured_content["a.txt"], hashlib.sha256(b"a.txt").hexdigest())
        self.assertEqual([(p, t) for p, t, _ in seen], [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(seen[-1][2], "Verified c.txt")

    async def test_cancelled_inline_work_cleans_up(self):
        marker = self.server.state.files.root / ".verify-in-progress"
        task = asyncio.create_task(self.client.call_tool("verify_files", {"pause_seconds": 2}))
        for _ in range(100):
            if marker.exists():
                break
            await asyncio.sleep(0.02)
        self.assertTrue(marker.exists())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        for _ in range(100):
            if not marker.exists():
                break
            await asyncio.sleep(0.02)
        self.assertFalse(marker.exists())
        self.assertEqual(self.server.state.cleanups, 1)

    async def test_job_returns_at_once_and_finishes_in_the_background(self):
        job = await self.data("start_export_job", pause_seconds=0.05)
        self.assertIn(job["status"], ("queued", "running"))
        self.assertIsNone(job["result"])
        statuses = []
        async with self.client.listen(resource_subscriptions=[job["uri"]]) as subscription:
            async for _ in subscription:   # each event is a cue to refetch
                current = await self.data("get_job", job_id=job["id"])
                statuses.append(current["status"])
                if current["status"] == "succeeded":
                    break
        self.assertEqual(current["progress"], 1.0)
        self.assertEqual(current["result"]["files_listed"], 3)
        manifest = await self.client.read_resource(current["result"]["uri"])
        self.assertEqual([e["name"] for e in json.loads(base64.b64decode(manifest.contents[0].blob))],
                         ["a.txt", "b.txt", "c.txt"])
        as_resource = json.loads((await self.client.read_resource(job["uri"])).contents[0].text)
        self.assertEqual(as_resource["status"], "succeeded")

    async def test_job_can_be_cancelled(self):
        job = await self.data("start_export_job", pause_seconds=2)
        await asyncio.sleep(0.05)
        await self.data("cancel_job", job_id=job["id"])
        for _ in range(100):
            current = await self.data("get_job", job_id=job["id"])
            if current["status"] == "cancelled":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(current["status"], "cancelled")
        self.assertIsNone(current["result"])
        self.assertEqual((await self.data("cancel_job", job_id=job["id"]))["status"], "cancelled")  # harmless to repeat

    async def test_unknown_job_and_too_many_jobs(self):
        self.assertIn("No job with id", await self.error("get_job", job_id="nope"))
        for _ in range(4):
            await self.data("start_export_job", pause_seconds=2)
        self.assertIn("already running", await self.error("start_export_job", pause_seconds=2))


class SkillServerTests(ServerTestCase):
    async def prepare(self):
        await self.data("upload_file", name="notes.txt", content_base64=b64(b"the cat and the hat\n"))

    async def test_listing_is_cheap_and_instructions_are_loaded_on_demand(self):
        listed = {s["name"]: s for s in (await self.data("list_skills"))["result"]}
        self.assertEqual(set(listed), {"release-notes", "word-count"})
        self.assertEqual(listed["word-count"]["scripts"], ["scripts/count.py"])
        self.assertFalse(listed["word-count"]["approved_to_run"])
        self.assertNotIn("Use this skill when", json.dumps(listed))      # the body is not in the listing
        body = (await self.client.read_resource(listed["word-count"]["uri"])).contents[0].text
        self.assertIn("Use this skill when", body)
        script = (await self.client.read_resource("skill://word-count/scripts/count.py")).contents[0].text
        self.assertEqual(hashlib.sha256(script.encode()).hexdigest(), listed["word-count"]["files"][1]["sha256"])

    async def test_first_run_asks_for_approval_and_later_runs_do_not(self):
        result = await self.data("run_skill_script", skill="word-count", script="scripts/count.py", arguments=["notes.txt"])
        self.assertEqual(json.loads(result["stdout"])["words"], 5)
        self.assertEqual(len(self.questions), 1)
        self.assertIn("scripts/count.py", self.questions[0])
        await self.data("run_skill_script", skill="word-count", script="scripts/count.py", arguments=["notes.txt"])
        self.assertEqual(len(self.questions), 1)
        listed = {s["name"]: s for s in (await self.data("list_skills"))["result"]}
        self.assertTrue(listed["word-count"]["approved_to_run"])

    async def test_declined_approval_runs_nothing(self):
        self.answer = "decline"
        self.assertIn("has not approved", await self.error("run_skill_script", skill="word-count", script="scripts/count.py"))

    async def test_bad_requests_are_refused_without_asking(self):
        self.assertIn("No skill named", await self.error("run_skill_script", skill="nope", script="x.py"))
        self.assertIn("not a script this skill allows",
                      await self.error("run_skill_script", skill="release-notes", script="scripts/x.py"))

    async def test_new_and_changed_skills_are_announced_and_change_withdraws_approval(self):
        await self.data("run_skill_script", skill="word-count", script="scripts/count.py", arguments=["notes.txt"])
        new = self.skills_dir / "greeting"
        new.mkdir()
        (new / "SKILL.md").write_text("---\nname: greeting\ndescription: Say hello.\n---\nSay hello.\n")
        script = self.skills_dir / "word-count" / "scripts" / "count.py"
        script.write_text(script.read_text() + "\n# edited\n")
        async with self.client.listen(resources_list_changed=True) as subscription:
            changes = await self.data("reload_skills")
            event = await asyncio.wait_for(anext(aiter(subscription)), timeout=5)
        self.assertEqual(type(event).__name__, "ResourcesListChanged")
        self.assertEqual(changes, {"added": ["greeting"], "removed": [], "changed": ["word-count"]})
        self.assertEqual(await self.data("reload_skills"), {"added": [], "removed": [], "changed": []})
        await self.data("run_skill_script", skill="word-count", script="scripts/count.py", arguments=["notes.txt"])
        self.assertEqual(len(self.questions), 2)   # asked again, because the files changed


class SkillsProtocolTests(ServerTestCase):
    async def request(self, request, result_type):
        return await self.client.session.send_request(request, result_type)

    async def test_extension_is_advertised(self):
        self.assertIn("io.modelcontextprotocol/skills", self.client.server_capabilities.extensions)

    async def test_skills_list_gives_front_matter_and_a_verifiable_manifest(self):
        listed = await self.request(ListSkillsRequest(), ListSkillsResult)
        skills = {skill.frontmatter["name"]: skill for skill in listed.skills}
        self.assertEqual(set(skills), {"release-notes", "word-count"})
        skill = skills["word-count"]
        self.assertEqual(skill.uri, "skill://word-count/SKILL.md")
        self.assertEqual([r.uri for r in skill.resources],
                         ["skill://word-count/SKILL.md", "skill://word-count/scripts/count.py"])
        self.assertIn("Count the words", skill.frontmatter["description"])
        for resource in skill.resources:   # what a careful client does: check each file against the manifest
            text = (await self.client.read_resource(resource.uri)).contents[0].text.encode()
            self.assertEqual((f"sha256:{hashlib.sha256(text).hexdigest()}", len(text)), (resource.digest, resource.size))

    async def test_skills_get_returns_one_skill_and_rejects_unknown_ones(self):
        got = await self.request(GetSkillRequest(params=GetSkillParams(uri="skill://release-notes/SKILL.md")), GetSkillResult)
        self.assertEqual(got.skill.frontmatter["name"], "release-notes")
        self.assertEqual(len(got.skill.resources), 1)
        for uri in ["skill://no-such-skill/SKILL.md", "skill://word-count/scripts/count.py", "file:///etc/passwd"]:
            with self.assertRaises(MCPError, msg=uri):
                await self.request(GetSkillRequest(params=GetSkillParams(uri=uri)), GetSkillResult)

    async def test_badly_named_skills_are_not_served(self):
        for folder, name in [("Bad_Name", "Bad_Name"), ("double--hyphen", "double--hyphen"), ("x" * 65, "x" * 65)]:
            directory = self.skills_dir / folder
            directory.mkdir()
            (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\n")
        long = self.skills_dir / "long-description"
        long.mkdir()
        (long / "SKILL.md").write_text(f"---\nname: long-description\ndescription: {'d' * 1025}\n---\n")
        await self.data("reload_skills")
        listed = await self.request(ListSkillsRequest(), ListSkillsResult)
        self.assertEqual({skill.frontmatter["name"] for skill in listed.skills}, {"release-notes", "word-count"})

    async def test_protocol_listing_and_fallback_tool_agree(self):
        by_protocol = {s.frontmatter["name"] for s in (await self.request(ListSkillsRequest(), ListSkillsResult)).skills}
        by_tool = {s["name"] for s in (await self.data("list_skills"))["result"]}
        self.assertEqual(by_protocol, by_tool)


if __name__ == "__main__":
    unittest.main()
