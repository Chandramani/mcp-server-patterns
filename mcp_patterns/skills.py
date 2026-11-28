"""Skills: packaged instructions, and optionally scripts, that a client can load on demand.

A skill is a folder with a SKILL.md whose front matter names and describes it.
The server lists skills cheaply (name and description only), serves the files as
resources under skill://<name>/<path> so the client loads the body when it needs
it, and can run a skill's scripts on the client's behalf.

Running someone else's script is the riskiest thing this server does, so it is
fenced in:

- Only scripts the skill declares in `allowed-scripts` can run, and only Python.
- A skill must be approved by the user before its first run. Approval is tied to
  a digest of every file in the skill, so changing any file withdraws it.
- The script runs with no shell, an isolated interpreter, a minimal environment,
  a temporary working directory, a time limit and an output limit.

These limits reduce the damage a script can do. They are not a sandbox: an
approved script can still read and write whatever the server's user can.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mcp.shared.path_security import PathEscapeError, safe_join

MAX_SKILL_FILE_BYTES = 512 * 1024
MAX_OUTPUT_CHARS = 20_000
# Naming rules from the Skills-over-MCP convention (SEP-2640): the name is 1 to 64 lowercase
# letters, digits and single hyphens, and matches the folder; the description is 1 to 1,024 characters.
SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_DESCRIPTION_CHARS = 1024


class SkillError(ValueError):
    """A problem the caller can fix: an unknown skill, a script that isn't allowed."""


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path
    files: tuple[tuple[str, int, str], ...]   # (relative path, size, sha256)
    allowed_scripts: tuple[str, ...]
    digest: str                               # over every file; changes when anything in the skill changes
    frontmatter: tuple[tuple[str, str], ...] = ()   # the SKILL.md front matter, as written

    @property
    def uri(self) -> str:
        return f"skill://{self.name}/SKILL.md"

    def summary(self, approved: bool) -> dict:
        return {"name": self.name, "description": self.description, "uri": self.uri,
                "files": [{"path": path, "size": size, "sha256": sha} for path, size, sha in self.files],
                "scripts": list(self.allowed_scripts), "digest": self.digest, "approved_to_run": approved}


def parse_front_matter(text: str) -> dict[str, str]:
    """The key: value lines between the opening and closing '---' of a SKILL.md."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        key, separator, value = line.partition(":")
        if separator and key.strip():
            fields[key.strip().lower()] = value.strip().strip("\"'")
    return {}   # no closing line: not front matter


def load_skill(directory: Path) -> Skill | None:
    """Read one skill folder. Returns None if it isn't a usable skill."""
    manifest = directory / "SKILL.md"
    if not manifest.is_file():
        return None
    fields = parse_front_matter(manifest.read_text(encoding="utf-8", errors="replace"))
    name, description = fields.get("name", ""), fields.get("description", "")
    if name != directory.name or not SKILL_NAME.fullmatch(name) or len(name) > 64:
        return None   # the folder name is the id; a mismatch or a bad name is a packaging mistake
    if not 1 <= len(description) <= MAX_DESCRIPTION_CHARS:
        return None
    files, overall = [], hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        if path.is_symlink() or path.stat().st_size > MAX_SKILL_FILE_BYTES:
            return None   # a skill may not point outside itself or carry huge files
        relative = path.relative_to(directory).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        files.append((relative, path.stat().st_size, digest))
        overall.update(f"{relative}\0{digest}\n".encode())
    listed = {path for path, _, _ in files}
    scripts = tuple(s for s in (part.strip() for part in fields.get("allowed-scripts", "").split(","))
                    if s in listed and s.startswith("scripts/") and s.endswith(".py"))
    return Skill(name, description, directory, tuple(files), scripts, overall.hexdigest(), tuple(fields.items()))


class SkillLibrary:
    def __init__(self, root: str | Path, workspace: str | Path, timeout_seconds: float = 20.0):
        self.root = Path(root).resolve()
        self.workspace = Path(workspace).resolve()
        self.timeout_seconds = timeout_seconds
        self.skills: dict[str, Skill] = {}
        self.approved: dict[str, str] = {}    # skill name -> digest that was approved
        self.reload()

    def reload(self) -> dict:
        """Rescan the folder. Returns what was added, removed and changed."""
        before = self.skills
        found = {}
        if self.root.is_dir():
            for directory in sorted(p for p in self.root.iterdir() if p.is_dir()):
                skill = load_skill(directory)
                if skill:
                    found[skill.name] = skill
        self.skills = found
        return {"added": sorted(set(found) - set(before)), "removed": sorted(set(before) - set(found)),
                "changed": sorted(n for n in set(found) & set(before) if found[n].digest != before[n].digest)}

    def get(self, name: str) -> Skill:
        if name not in self.skills:
            raise SkillError(f"No skill named {name!r}. Call list_skills to see what exists.")
        return self.skills[name]

    def is_approved(self, name: str) -> bool:
        """True only while the files are exactly the ones that were approved."""
        return name in self.skills and self.approved.get(name) == self.skills[name].digest

    def approve(self, name: str) -> None:
        self.approved[name] = self.get(name).digest

    def read_file(self, name: str, relative_path: str) -> bytes:
        skill = self.get(name)
        if relative_path not in {path for path, _, _ in skill.files}:
            raise SkillError(f"Skill {name!r} has no file {relative_path!r}.")
        try:
            return safe_join(skill.directory, relative_path).read_bytes()
        except PathEscapeError as error:
            raise SkillError(f"{relative_path!r} is outside the skill.") from error

    def run_script(self, name: str, script: str, arguments: list[str]) -> dict:
        """Run an allowed, approved script. Blocking: call it from a worker thread."""
        skill = self.get(name)
        if script not in skill.allowed_scripts:
            allowed = ", ".join(skill.allowed_scripts) or "none"
            raise SkillError(f"{script!r} is not a script this skill allows. Allowed: {allowed}.")
        if not self.is_approved(name):
            raise SkillError(f"Skill {name!r} has not been approved to run scripts.")
        if len(arguments) > 16 or any(len(a) > 500 or "\0" in a for a in arguments):
            raise SkillError("Too many arguments, or an argument is too long.")
        path = safe_join(skill.directory, script)
        with tempfile.TemporaryDirectory(prefix="skill-run-") as scratch:
            try:
                # No shell, so arguments can't be read as commands. -I isolates the interpreter
                # from the user's site-packages and from PYTHON* environment variables.
                done = subprocess.run([sys.executable, "-I", str(path), *arguments], cwd=scratch,
                                      env={"WORKSPACE_DIR": str(self.workspace), "PATH": ""},
                                      capture_output=True, text=True, timeout=self.timeout_seconds,
                                      stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                return {"exit_code": None, "timed_out": True, "stdout": "", "truncated": False,
                        "stderr": f"Stopped after {self.timeout_seconds:g} seconds."}
        truncated = len(done.stdout) > MAX_OUTPUT_CHARS or len(done.stderr) > MAX_OUTPUT_CHARS
        return {"exit_code": done.returncode, "timed_out": False, "stdout": done.stdout[:MAX_OUTPUT_CHARS],
                "stderr": done.stderr[:MAX_OUTPUT_CHARS], "truncated": truncated}
