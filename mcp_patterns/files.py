"""The file store behind the upload and download tools.

Everything a client sends is treated as hostile: names are reduced to a single
safe file name, every path is checked to stay inside the workspace, sizes are
capped, and base64 is validated. Large files move in parts so no single request
has to carry them.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import mimetypes
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from mcp.shared.path_security import PathEscapeError, safe_join

SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,119}")


class FileError(ValueError):
    """A problem the caller can fix: a bad name, a missing file, a file that is too big."""


@dataclass
class PendingUpload:
    name: str
    total_size: int
    sha256: str | None
    overwrite: bool
    parts: dict[int, bytes] = field(default_factory=dict)

    @property
    def received(self) -> int:
        return sum(len(part) for part in self.parts.values())


class FileStore:
    def __init__(self, root: str | Path, max_file_bytes: int = 20 * 1024 * 1024,
                 max_part_bytes: int = 1024 * 1024, max_pending_uploads: int = 8):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_file_bytes = max_file_bytes
        self.max_part_bytes = max_part_bytes
        self.max_pending_uploads = max_pending_uploads
        self.pending: dict[str, PendingUpload] = {}

    def path(self, name: str) -> Path:
        """The path for a file name, or FileError if the name is unsafe."""
        if not SAFE_NAME.fullmatch(name or "") or name in (".", "..") or name.endswith((" ", ".")):
            raise FileError(f"{name!r} is not a valid file name. Use letters, digits, dots, dashes, "
                            "underscores and spaces, with no folders.")
        try:
            return safe_join(self.root, name)
        except PathEscapeError as error:  # the pattern above already prevents this; checked again on purpose
            raise FileError(f"{name!r} is outside the workspace.") from error

    def info(self, name: str) -> dict:
        path = self.path(name)
        if not path.is_file():
            raise FileError(f"No file named {name!r}. Call list_files to see what exists.")
        data = path.read_bytes()
        return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
                "uri": f"workspace://files/{name}"}

    def list(self) -> list[dict]:
        return [self.info(path.name) for path in sorted(self.root.iterdir())
                if path.is_file() and SAFE_NAME.fullmatch(path.name)]

    def exists(self, name: str) -> bool:
        return self.path(name).is_file()

    def read(self, name: str, offset: int = 0, length: int | None = None) -> bytes:
        self.info(name)
        if offset < 0 or (length is not None and length < 0):
            raise FileError("offset and length must not be negative.")
        data = self.path(name).read_bytes()
        return data[offset:] if length is None else data[offset:offset + length]

    @staticmethod
    def decode(content_base64: str) -> bytes:
        try:
            return base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise FileError("content_base64 is not valid base64.") from error

    def write(self, name: str, data: bytes, overwrite: bool = False) -> dict:
        path = self.path(name)
        if len(data) > self.max_file_bytes:
            raise FileError(f"The file is {len(data)} bytes. The limit is {self.max_file_bytes}.")
        if path.exists() and not overwrite:
            raise FileError(f"{name!r} already exists. Pass overwrite=true to replace it.")
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.part")
        temporary.write_bytes(data)
        temporary.replace(path)  # the file appears whole or not at all
        return self.info(name)

    def delete(self, name: str) -> bool:
        path = self.path(name)
        if not path.is_file():
            return False
        path.unlink()
        return True

    # Uploads in parts, for files too big for one request.

    def begin(self, name: str, total_size: int, sha256: str | None = None, overwrite: bool = False) -> str:
        self.path(name)
        if not 0 < total_size <= self.max_file_bytes:
            raise FileError(f"total_size must be between 1 and {self.max_file_bytes} bytes.")
        if self.exists(name) and not overwrite:
            raise FileError(f"{name!r} already exists. Pass overwrite=true to replace it.")
        if len(self.pending) >= self.max_pending_uploads:
            raise FileError("Too many uploads are in progress. Finish or cancel one first.")
        upload_id = secrets.token_urlsafe(12)
        self.pending[upload_id] = PendingUpload(name, total_size, sha256.lower() if sha256 else None, overwrite)
        return upload_id

    def _pending(self, upload_id: str) -> PendingUpload:
        if upload_id not in self.pending:
            raise FileError(f"No upload in progress with id {upload_id!r}. Call begin_upload first.")
        return self.pending[upload_id]

    def add_part(self, upload_id: str, index: int, data: bytes) -> PendingUpload:
        upload = self._pending(upload_id)
        if index < 0:
            raise FileError("index must not be negative.")
        if not data or len(data) > self.max_part_bytes:
            raise FileError(f"A part must be between 1 and {self.max_part_bytes} bytes.")
        already = len(upload.parts.get(index, b""))
        if upload.received - already + len(data) > upload.total_size:
            raise FileError("The parts add up to more than the total_size given to begin_upload.")
        upload.parts[index] = data  # sending the same part twice is harmless
        return upload

    def finish(self, upload_id: str) -> dict:
        upload = self._pending(upload_id)
        if sorted(upload.parts) != list(range(len(upload.parts))):
            raise FileError("Parts are missing. Indexes must run 0, 1, 2 and so on with no gaps.")
        data = b"".join(upload.parts[index] for index in sorted(upload.parts))
        if len(data) != upload.total_size:
            raise FileError(f"Received {len(data)} bytes, expected {upload.total_size}. Send the missing parts.")
        digest = hashlib.sha256(data).hexdigest()
        if upload.sha256 and digest != upload.sha256:
            del self.pending[upload_id]
            raise FileError("The checksum doesn't match, so the upload was discarded. Start again.")
        del self.pending[upload_id]
        return self.write(upload.name, data, upload.overwrite)

    def cancel(self, upload_id: str) -> bool:
        return self.pending.pop(upload_id, None) is not None
