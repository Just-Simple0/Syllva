"""The single v1 portability envelope used before export publication and restore."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from syllva.library.blobs import DEFAULT_MAX_BYTES


class BackupError(RuntimeError):
    """Stable, path- and content-free result suitable for a native UI."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BackupSummary:
    blob_count: int
    blob_bytes: int


SCHEMA = 20  # A new migration needs an explicit portability review.
MAX_SQLITE_VALUE = 16 << 20
MAX_BLOB = DEFAULT_MAX_BYTES
MAX_DB = 512 << 20
MAX_ARCHIVE = 16 << 30
MAX_BLOBS = 32_768
MAX_INDEX = 8 << 20
MAX_MANIFEST = 4096
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BLOB = re.compile(r"blobs/([0-9a-f]{2})/([0-9a-f]{64})")
_FIELDS = {"format", "version", "schema", "database_sha256", "blob_count", "blob_bytes"}


class _LimitedReader(io.BufferedReader):
    """Bound ZipFile's eager central-directory read *before* it allocates."""

    indexing = True

    def read(self, size: int | None = -1, /) -> bytes:
        if size is None or size < 0:
            size = max(0, os.fstat(self.fileno()).st_size - self.tell())
        if self.indexing and size > MAX_INDEX:
            raise BackupError("BACKUP_LIMIT")
        return super().read(size)


@contextmanager
def read_archive(fd: int) -> Iterator[zipfile.ZipFile]:
    # Include all local headers, member bytes, central directory and ZIP64
    # trailer. Payload totals alone cannot establish the outer size.
    if os.fstat(fd).st_size > MAX_ARCHIVE:
        raise BackupError("BACKUP_LIMIT")
    with _LimitedReader(io.FileIO(fd, "rb", closefd=False)) as stream, zipfile.ZipFile(stream) as archive:
        stream.indexing = False
        yield archive


def _unique(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise BackupError("INVALID_BACKUP")
    return result


def index(archive: zipfile.ZipFile) -> tuple[str, dict[str, int], BackupSummary]:
    entries = archive.infolist()
    if len(entries) > MAX_BLOBS + 2:
        raise BackupError("BACKUP_LIMIT")
    names, payloads = set(), {}
    for item in entries:
        name = item.filename
        if (name != item.orig_filename or name in names or item.is_dir() or item.flag_bits != 0
                or item.compress_type != zipfile.ZIP_STORED or item.compress_size != item.file_size
                or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise BackupError("INVALID_BACKUP")
        names.add(name)
        match = _BLOB.fullmatch(name)
        if name == "state.sqlite3":
            limit = MAX_DB
        elif name == "manifest.json":
            limit = MAX_MANIFEST
        elif match and match[1] == match[2][:2]:
            limit = MAX_BLOB
            payloads[match[2]] = item.file_size
        else:
            raise BackupError("INVALID_BACKUP")
        if item.file_size > limit:
            raise BackupError("BACKUP_LIMIT")
    if "manifest.json" not in names or "state.sqlite3" not in names or archive.comment:
        raise BackupError("INVALID_BACKUP")
    raw = json.loads(archive.read("manifest.json").decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(raw, dict) or set(raw) != _FIELDS:
        raise BackupError("INVALID_BACKUP")
    if (raw["format"] != "syllva-portable-library" or type(raw["version"]) is not int or raw["version"] != 1
            or type(raw["schema"]) is not int or raw["schema"] != SCHEMA):
        raise BackupError("UNSUPPORTED_BACKUP")
    digest = raw["database_sha256"]
    summary = BackupSummary(len(payloads), sum(payloads.values()))
    if (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
            or type(raw["blob_count"]) is not int or raw["blob_count"] != summary.blob_count
            or type(raw["blob_bytes"]) is not int or raw["blob_bytes"] != summary.blob_bytes):
        raise BackupError("INVALID_BACKUP")
    if summary.blob_bytes > MAX_ARCHIVE:
        raise BackupError("BACKUP_LIMIT")
    return digest, payloads, summary
