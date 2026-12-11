"""Read-only archived PDF export. The native Shell alone chooses and writes a destination."""
from __future__ import annotations

import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from typing import BinaryIO

from syllva.library.blobs import BlobError, BlobStore
from syllva.state.v2.reader import StateReader

MAX_EXPORT = 200 * 1024 * 1024
_NATIVE_TTL = 300
_DIGEST = re.compile(r"[a-f0-9]{64}")
# A prior positive receipt remains valid when LMS access later disappears. Neither
# a remote listing nor a local upload replacing Canvas bytes is such a receipt.
_LOOKUP = """
SELECT f.display_name, v.source_version, v.blob_sha256, b.size_bytes
FROM materials m JOIN source_files f ON f.id = m.source_file_id
JOIN source_versions v ON v.source_file_id = f.id
JOIN blobs b ON b.sha256 = v.blob_sha256
WHERE m.material_id = ? AND m.kind = 'LECTURE_SLIDES'
  AND f.provider = 'canvas' AND f.origin = 'CANVAS' AND f.deleted_at IS NULL
  AND v.source_version = (SELECT MAX(current.source_version) FROM source_versions current
                          WHERE current.source_file_id = f.id)
  AND v.source_hash = 'sha256:' || v.blob_sha256
  AND EXISTS (
    SELECT 1 FROM canvas_files cf
    LEFT JOIN canvas_revision_acceptances a ON a.archived_candidate_id = cf.candidate_id
    WHERE cf.course_id = m.course_id AND cf.status IN ('STORED', 'UNCHANGED')
      AND cf.mime_type = 'application/pdf' AND cf.size = b.size_bytes
      AND (cf.source_version_id = v.id OR a.applied_version_id = v.id)
  )
"""


@dataclass(frozen=True)
class Original:
    material: str
    title: str
    version: int
    sha256: str
    size: int

    def public(self) -> dict[str, str | int]:
        return {"title": self.title, "version": self.version}

    def native(self, ticket: str) -> dict[str, str | int]:
        return {**asdict(self), "ticket": ticket}


@dataclass(frozen=True)
class Selection:
    original: Original
    ticket: str
    expires: float


class ArchiveExport:
    def __init__(self, reader: StateReader, blobs: BlobStore) -> None:
        self.reader, self.blobs = reader, blobs
        self._lock = threading.Lock()
        # The app has one native main window. Never keep private or expired
        # selections per historical session, and never restore one on reboot.
        self._selection: tuple[str, Selection] | None = None

    def lookup(self, material: str) -> Original | None:
        row = self.reader.fetch_one(_LOOKUP, (material,))
        if row is None or not (0 < row["size_bytes"] <= min(MAX_EXPORT, self.blobs.max_bytes)):
            return None
        sha = row["blob_sha256"]
        if not _DIGEST.fullmatch(sha):
            return None
        return Original(material, row["display_name"], row["source_version"], sha, row["size_bytes"])

    def available(self, material: str) -> Original | None:
        original = self.lookup(material)
        if original is not None:
            handle = self.open(original)
            if handle is not None:
                handle.close()
                return original
        return None

    def select(self, session: str, material: str, version: int) -> bool:
        with self._lock:
            self._selection = None
            original = self.available(material)
            if original is None or original.version != version:
                return False
            self._selection = (session, Selection(original, secrets.token_hex(16), time.monotonic() + _NATIVE_TTL))
            return True

    def current(self, session: str, ticket: str | None = None) -> Selection | None:
        with self._lock:
            if self._selection is None:
                return None
            owner, selected = self._selection
            if owner != session or selected.expires <= time.monotonic():
                return None
            if ticket is not None and ticket != selected.ticket:
                return None
            return selected if self.lookup(selected.original.material) == selected.original else None

    def open(self, original: Original) -> BinaryIO | None:
        fd: int | None = None
        handle: BinaryIO | None = None
        try:
            path = self.blobs.path_for(original.sha256)
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(path, flags)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != original.size:
                return None
            handle = os.fdopen(fd, "rb")
            fd = None  # ownership was transferred only after fdopen succeeded
            if handle.read(5) != b"%PDF-":
                return None
            handle.seek(0)
            original_handle, handle = handle, None
            return original_handle
        except (OSError, BlobError):
            return None
        finally:
            if handle is not None:
                handle.close()
            elif fd is not None:
                os.close(fd)


def chunks(handle: BinaryIO, size: int) -> Iterator[bytes]:
    with handle:
        # At most one extra byte, so the native verifier can detect a growing
        # file rather than accepting the matching prefix of that file.
        left = size + 1
        while left:
            part = handle.read(min(left, 64 * 1024))
            if not part:
                return
            left -= len(part)
            yield part
