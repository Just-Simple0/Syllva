"""Bounded, course-scoped reads of Canvas attachments. No URLs leave this module."""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Protocol

_IDS = re.compile(r"[0-9]{1,64}\Z")
_MIMES = {
    ".pdf": frozenset({"application/pdf"}),
    ".txt": frozenset({"text/plain"}),
    ".md": frozenset({"text/markdown", "text/plain"}),
}
_LOCKS = ("locked", "locked_for_user", "hidden", "hidden_for_user")
READ_SECONDS = 30.0


class AttachmentError(Exception):
    """The reason is fixed at the validation site; never include provider values."""



class FileReader(Protocol):
    def file_metadata(self, course_id: int, file_id: str, token: str, *,
                      deadline: float | None = None) -> Any: ...

    def download(self, url: str, token: str, *, course_id: int, file_id: str,
                 expected_size: int, deadline: float, file_hosts: Iterable[str]) -> bytes: ...


@dataclass(frozen=True)
class FileReference:
    file_id: str
    display_name: str | None = None
    size: int | None = None
    updated_at: str | None = None
    locked: bool = False


@dataclass(frozen=True)
class FileMetadata:
    file_id: str
    display_name: str
    size: int
    mime_type: str
    updated_at: str | None


@dataclass(frozen=True)
class FileContent:
    metadata: FileMetadata
    sha256: str
    data: bytes = field(repr=False)


def references(collected: Mapping[str, list[dict[str, Any]]]) -> dict[str, tuple[FileReference, ...]]:
    """Group all proven declarations by file ID, retaining constraints from each reference."""

    found: dict[str, list[FileReference]] = {}
    for kind in ("ANNOUNCEMENT", "MODULE_ITEM"):
        for row in collected.get(kind, []):
            if kind == "MODULE_ITEM" and row.get("item_type") != "File":
                continue
            for item in row.get("attachments", []):
                fid = item.get("id")
                if not isinstance(fid, str) or not _IDS.fullmatch(fid):
                    continue
                ref = FileReference(fid, item.get("display_name"), item.get("size"), item.get("updated_at"),
                                    item.get("locked") is True)
                found.setdefault(fid, [])
                if ref not in found[fid]:
                    found[fid].append(ref)
    return {fid: tuple(refs) for fid, refs in found.items()}


def _stamp(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC).isoformat() if parsed.tzinfo is not None else None


def _metadata(raw: object, refs: tuple[FileReference, ...], max_bytes: int) -> tuple[FileMetadata, str]:
    if not isinstance(raw, dict):
        raise AttachmentError("FILE_METADATA_INVALID")
    fid = raw.get("id")
    if isinstance(fid, bool) or not isinstance(fid, (int, str)) or str(fid) != refs[0].file_id:
        raise AttachmentError("FILE_METADATA_MISMATCH")
    if any(ref.locked for ref in refs) or any(raw.get(key, False) is not False for key in _LOCKS):
        raise AttachmentError("FILE_LOCKED")
    name = raw.get("display_name")
    if (not isinstance(name, str) or not 1 <= len(name) <= 200 or not name.strip() or name != name.strip()
            or "/" in name or "\\" in name or any(unicodedata.category(c).startswith("C") for c in name)):
        raise AttachmentError("FILE_BAD_NAME")
    size = raw.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= max_bytes:
        raise AttachmentError("FILE_SIZE_UNSUPPORTED")
    mime = raw.get("content-type") or raw.get("content_type")
    ext = PurePosixPath(name).suffix.lower()
    if not isinstance(mime, str) or mime not in _MIMES.get(ext, ()):
        raise AttachmentError("FILE_TYPE_UNSUPPORTED")
    display_name = unicodedata.normalize("NFC", name)
    updated_at = _stamp(raw.get("updated_at") or raw.get("modified_at"))
    for ref in refs:
        if (ref.display_name is not None and unicodedata.normalize("NFC", ref.display_name) != display_name
                or ref.size is not None and ref.size != size
                or ref.updated_at is not None and _stamp(ref.updated_at) != updated_at):
            raise AttachmentError("FILE_METADATA_MISMATCH")
    url = raw.get("url")
    if not isinstance(url, str) or not 1 <= len(url) <= 4096:
        raise AttachmentError("FILE_METADATA_INVALID")
    return FileMetadata(str(fid), display_name, size, mime, updated_at), url


def read_file(reader: FileReader, course_id: str, refs: tuple[FileReference, ...], token: str, *,
              max_bytes: int, file_hosts: Iterable[str] = (), current: Callable[[], bool] = lambda: True,
              monotonic: Callable[[], float] = time.monotonic, stop_at: float = float("inf")) -> FileContent:
    """Re-read metadata and bytes for one proven reference, returning fixed failure codes."""

    if (not refs or not _IDS.fullmatch(course_id) or not _IDS.fullmatch(refs[0].file_id)
            or any(ref.file_id != refs[0].file_id for ref in refs)):
        raise AttachmentError("FILE_METADATA_INVALID")
    fid = refs[0].file_id
    deadline = min(monotonic() + READ_SECONDS, stop_at)

    def check() -> None:
        if not current():
            raise AttachmentError("CONNECTION_CHANGED")
        if monotonic() >= deadline:
            raise AttachmentError("TIME_LIMIT")

    check()
    metadata, url = _metadata(reader.file_metadata(int(course_id), fid, token, deadline=deadline), refs, max_bytes)
    check()
    data = reader.download(url, token, course_id=int(course_id), file_id=fid, expected_size=metadata.size,
                           deadline=deadline, file_hosts=file_hosts)
    if not isinstance(data, bytes) or len(data) != metadata.size:
        raise AttachmentError("SIZE_MISMATCH")
    check()
    latest, _ = _metadata(reader.file_metadata(int(course_id), fid, token, deadline=deadline), refs, max_bytes)
    if latest != metadata:
        raise AttachmentError("FILE_METADATA_MISMATCH")
    check()
    return FileContent(metadata, hashlib.sha256(data).hexdigest(), data)
