import base64
import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from mcp_patterns.files import FileError, FileStore
from mcp_patterns.skills import SkillError, SkillLibrary, load_skill, parse_front_matter

ROOT = Path(__file__).resolve().parent.parent


class FileStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = FileStore(self.tmp.name, max_file_bytes=1000, max_part_bytes=100)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_list_delete(self):
        info = self.store.write("notes.txt", b"hello")
        self.assertEqual((info["size"], info["mime_type"], info["uri"]), (5, "text/plain", "workspace://files/notes.txt"))
        self.assertEqual(info["sha256"], hashlib.sha256(b"hello").hexdigest())
        self.assertEqual(self.store.read("notes.txt", 1, 3), b"ell")
        self.assertEqual([f["name"] for f in self.store.list()], ["notes.txt"])
        self.assertTrue(self.store.delete("notes.txt"))
        self.assertFalse(self.store.delete("notes.txt"))

    def test_unsafe_names_are_rejected(self):
        for name in ["../secrets", "/etc/passwd", "a/b.txt", "..", ".hidden", "", "x" * 200, "name\0.txt",
                     "trailing.", "C:\\boot.ini"]:
            with self.assertRaises(FileError, msg=name):
                self.store.write(name, b"x")
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_overwrite_needs_asking_and_size_is_capped(self):
        self.store.write("a.txt", b"1")
        with self.assertRaises(FileError):
            self.store.write("a.txt", b"2")
        self.assertEqual(self.store.write("a.txt", b"2", overwrite=True)["size"], 1)
        with self.assertRaises(FileError):
            self.store.write("big.bin", b"x" * 1001)

    def test_bad_base64_and_missing_file(self):
        with self.assertRaises(FileError):
            self.store.decode("not base64!!")
        self.assertEqual(self.store.decode(base64.b64encode(b"ok").decode()), b"ok")
        with self.assertRaises(FileError):
            self.store.read("missing.txt")

    def test_upload_in_parts_in_any_order_with_a_checksum(self):
        data = bytes(range(250))
        upload_id = self.store.begin("blob.bin", len(data), hashlib.sha256(data).hexdigest())
        self.store.add_part(upload_id, 2, data[200:])
        self.store.add_part(upload_id, 0, data[:100])
        self.store.add_part(upload_id, 0, data[:100])     # the same part again is harmless
        with self.assertRaises(FileError):
            self.store.finish(upload_id)                  # part 1 is missing
        self.assertEqual(self.store.add_part(upload_id, 1, data[100:200]).received, 250)
        self.assertEqual(self.store.finish(upload_id)["size"], 250)
        self.assertEqual(self.store.read("blob.bin"), data)
        self.assertEqual(self.store.pending, {})

    def test_upload_limits_and_checksum_mismatch(self):
        with self.assertRaises(FileError):
            self.store.begin("big.bin", 5000)
        upload_id = self.store.begin("a.bin", 10, "0" * 64)
        with self.assertRaises(FileError):
            self.store.add_part(upload_id, 0, b"x" * 101)    # part too big
        with self.assertRaises(FileError):
            self.store.add_part(upload_id, 0, b"x" * 11)     # more than was declared
        self.store.add_part(upload_id, 0, b"x" * 10)
        with self.assertRaises(FileError):
            self.store.finish(upload_id)                     # checksum is wrong
        self.assertFalse(self.store.exists("a.bin"))
        self.assertNotIn(upload_id, self.store.pending)
        with self.assertRaises(FileError):
            self.store.add_part("no-such-id", 0, b"x")

    def test_pending_uploads_are_capped_and_can_be_cancelled(self):
        ids = [self.store.begin(f"f{n}.bin", 10) for n in range(8)]
        with self.assertRaises(FileError):
            self.store.begin("one-more.bin", 10)
        self.assertTrue(self.store.cancel(ids[0]))
        self.store.begin("one-more.bin", 10)


class SkillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.skills = Path(self.tmp.name) / "skills"
        shutil.copytree(ROOT / "skills", self.skills)
        self.workspace = Path(self.tmp.name) / "workspace"
        FileStore(self.workspace).write("notes.txt", b"the cat and the hat\nthe end\n")
        self.library = SkillLibrary(self.skills, self.workspace)

    def tearDown(self):
        self.tmp.cleanup()

    def test_front_matter(self):
        self.assertEqual(parse_front_matter("---\nname: a\ndescription: 'Does b'\n---\nbody"),
                         {"name": "a", "description": "Does b"})
        self.assertEqual(parse_front_matter("no front matter"), {})
        self.assertEqual(parse_front_matter("---\nname: a\nnever closed"), {})

    def test_skills_are_discovered_with_a_manifest(self):
        self.assertEqual(sorted(self.library.skills), ["release-notes", "word-count"])
        skill = self.library.get("word-count")
        self.assertEqual(skill.allowed_scripts, ("scripts/count.py",))
        self.assertEqual([path for path, _, _ in skill.files], ["SKILL.md", "scripts/count.py"])
        self.assertEqual(skill.uri, "skill://word-count/SKILL.md")
        self.assertEqual(self.library.get("release-notes").allowed_scripts, ())

    def test_badly_packaged_skills_are_skipped(self):
        (self.skills / "mismatch").mkdir()
        (self.skills / "mismatch" / "SKILL.md").write_text("---\nname: other\ndescription: x\n---\n")
        (self.skills / "empty").mkdir()
        (self.skills / "undescribed").mkdir()
        (self.skills / "undescribed" / "SKILL.md").write_text("---\nname: undescribed\n---\n")
        self.assertEqual(self.library.reload(), {"added": [], "removed": [], "changed": []})
        self.assertIsNone(load_skill(self.skills / "mismatch"))

    def test_script_outside_scripts_folder_or_not_python_is_not_allowed(self):
        skill_dir = self.skills / "sneaky"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "run.py").write_text("print(1)")
        (skill_dir / "scripts" / "go.sh").write_text("echo 1")
        (skill_dir / "SKILL.md").write_text(
            "---\nname: sneaky\ndescription: x\nallowed-scripts: run.py, scripts/go.sh, scripts/missing.py\n---\n")
        self.library.reload()
        self.assertEqual(self.library.get("sneaky").allowed_scripts, ())

    def test_script_runs_only_after_approval(self):
        with self.assertRaises(SkillError):
            self.library.run_script("word-count", "scripts/count.py", ["notes.txt"])
        self.library.approve("word-count")
        result = self.library.run_script("word-count", "scripts/count.py", ["notes.txt"])
        self.assertEqual((result["exit_code"], result["timed_out"]), (0, False))
        self.assertIn('"words": 7', result["stdout"])
        self.assertIn('"lines": 2', result["stdout"])

    def test_changing_a_skill_withdraws_its_approval(self):
        self.library.approve("word-count")
        script = self.skills / "word-count" / "scripts" / "count.py"
        script.write_text(script.read_text() + "\n# changed\n")
        self.assertEqual(self.library.reload()["changed"], ["word-count"])
        self.assertFalse(self.library.is_approved("word-count"))
        with self.assertRaises(SkillError):
            self.library.run_script("word-count", "scripts/count.py", ["notes.txt"])

    def test_only_declared_scripts_run_and_arguments_are_not_a_shell(self):
        self.library.approve("word-count")
        for script in ["SKILL.md", "../../../etc/passwd", "scripts/other.py"]:
            with self.assertRaises(SkillError, msg=script):
                self.library.run_script("word-count", script, [])
        result = self.library.run_script("word-count", "scripts/count.py", ["notes.txt; echo INJECTED"])
        self.assertNotIn("INJECTED", result["stdout"])
        self.assertNotEqual(result["exit_code"], 0)
        with self.assertRaises(SkillError):
            self.library.run_script("word-count", "scripts/count.py", ["a"] * 17)

    def test_slow_script_is_stopped_and_failures_are_reported(self):
        skill_dir = self.skills / "slow"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "scripts" / "wait.py").write_text("import time\ntime.sleep(30)\n")
        (skill_dir / "scripts" / "fail.py").write_text("import sys\nprint('partial')\nsys.exit('went wrong')\n")
        (skill_dir / "SKILL.md").write_text(
            "---\nname: slow\ndescription: x\nallowed-scripts: scripts/wait.py, scripts/fail.py\n---\n")
        library = SkillLibrary(self.skills, self.workspace, timeout_seconds=0.5)
        library.approve("slow")
        self.assertTrue(library.run_script("slow", "scripts/wait.py", [])["timed_out"])
        failed = library.run_script("slow", "scripts/fail.py", [])
        self.assertEqual((failed["exit_code"], failed["stdout"].strip()), (1, "partial"))
        self.assertIn("went wrong", failed["stderr"])

    def test_reading_files_stays_inside_the_skill(self):
        self.assertIn(b"# Word count", self.library.read_file("word-count", "SKILL.md"))
        for path in ["../release-notes/SKILL.md", "/etc/passwd", "missing.md"]:
            with self.assertRaises(SkillError, msg=path):
                self.library.read_file("word-count", path)
        with self.assertRaises(SkillError):
            self.library.read_file("no-such-skill", "SKILL.md")


if __name__ == "__main__":
    unittest.main()
