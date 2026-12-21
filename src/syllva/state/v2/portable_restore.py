"""Restore one explicitly selected portable backup into a *new*, inactive library.

Core only. No user-profile lookup, credential service, automatic recovery,
renderer path input, live database access, application launch or migration.
"""

from __future__ import annotations

import errno
import io
import json
import os
import re
import sqlite3
import stat
import sys
import zipfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO

from syllva.library.blobs import DEFAULT_MAX_BYTES
from syllva.library.paths import DataLayout
from syllva.state.v2 import portable_backup as v1
from syllva.state.v2.portable_backup import BackupError, BackupSummary
from syllva.state.v2.portable_restore_tree import Tree, new_workspace

_MAX_DB = 512 << 20
_MAX_ARCHIVE = 16 << 30
_MAX_BLOBS = 32_768
_MAX_INDEX = 8 << 20
_MAX_MANIFEST = 4096
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BLOB = re.compile(r"blobs/([0-9a-f]{2})/([0-9a-f]{64})")
_OFFLINE = re.compile(r"offline-[1-9][0-9]*")
_FIELDS = {"format", "version", "schema", "database_sha256", "blob_count", "blob_bytes"}


class _LimitedReader(io.BufferedReader):
    """Bound ZipFile's eager central-directory read *before* it allocates."""

    def read(self, size: int | None = -1, /) -> bytes:
        if size is None or size < 0:
            size = max(0, os.fstat(self.fileno()).st_size - self.tell())
        if size > _MAX_INDEX:
            raise BackupError("BACKUP_LIMIT")
        return super().read(size)


@contextmanager
def _source(path: Path, root: Path) -> Iterator[_LimitedReader]:
    parent = v1._resolve(path.parent, "INVALID_BACKUP")
    v1._outside(parent, root)
    with v1._directory(parent) as selected:
        v1._assert_selected(path, selected, root)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=selected)
        try:
            original = os.fstat(fd)
            if not stat.S_ISREG(original.st_mode):
                raise BackupError("INVALID_BACKUP")
            if original.st_size > _MAX_ARCHIVE:
                raise BackupError("BACKUP_LIMIT")
            with _LimitedReader(io.FileIO(fd, "rb", closefd=False)) as stream:
                yield stream
            v1._assert_selected(path, selected, root)
            try:
                current = os.stat(path.name, dir_fd=selected, follow_symlinks=False)
            except FileNotFoundError:
                raise BackupError("BACKUP_CHANGED") from None
            if (not os.path.samestat(original, current) or current.st_size != original.st_size
                    or current.st_mtime_ns != original.st_mtime_ns or current.st_ctime_ns != original.st_ctime_ns):
                raise BackupError("BACKUP_CHANGED")
        finally:
            os.close(fd)


def _unique(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise BackupError("INVALID_BACKUP")
    return result


def _index(archive: zipfile.ZipFile) -> tuple[str, dict[str, int], BackupSummary]:
    entries = archive.infolist()
    if len(entries) > _MAX_BLOBS + 2:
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
            limit = _MAX_DB
        elif name == "manifest.json":
            limit = _MAX_MANIFEST
        elif match and match[1] == match[2][:2]:
            limit = DEFAULT_MAX_BYTES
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
            or type(raw["schema"]) is not int or raw["schema"] != v1._SCHEMA):
        raise BackupError("UNSUPPORTED_BACKUP")
    digest = raw["database_sha256"]
    summary = BackupSummary(len(payloads), sum(payloads.values()))
    if (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
            or type(raw["blob_count"]) is not int or raw["blob_count"] != summary.blob_count
            or type(raw["blob_bytes"]) is not int or raw["blob_bytes"] != summary.blob_bytes):
        raise BackupError("INVALID_BACKUP")
    if summary.blob_bytes > _MAX_ARCHIVE:
        raise BackupError("BACKUP_LIMIT")
    return digest, payloads, summary


def _database(fd: int, payloads: dict[str, int], cancelled: Callable[[], bool]) -> None:
    # Both OSes provide this handle view. A renamed Finder folder cannot redirect
    # validation to a different pathname. SQLite is read-only without journals.
    path = "/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"
    with closing(sqlite3.connect(f"file:{path}/{fd}?immutable=1&mode=ro", uri=True)) as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 << 20)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.set_progress_handler(lambda: int(cancelled()), 10_000)
        v1._validate_database(db)  # exact schema and applied migrations, integrity and FKs
        v1._metadata(db, project=False)  # verify, never sanitize/edit the received library
        if (db.execute("PRAGMA freelist_count").fetchone() != (0,)
                or db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
                != os.fstat(fd).st_size):
            raise BackupError("INVALID_BACKUP")
        if (any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in
                ("canvas_profile", "canvas_courses", "canvas_inbox_baselines"))
                or db.execute("SELECT 1 FROM intake_candidates WHERE reason_message IS NOT NULL LIMIT 1").fetchone()):
            raise BackupError("NONPORTABLE_METADATA")
        generations = ("SELECT profile_generation FROM canvas_collections UNION "
                       "SELECT link_generation FROM canvas_collections")
        if any(key is not None and (not isinstance(key, str) or not _OFFLINE.fullmatch(key))
               for (key,) in db.execute(generations)):
            raise BackupError("NONPORTABLE_METADATA")
        if (db.execute(f"SELECT sha256 FROM blobs EXCEPT SELECT * FROM ({v1._REFERENCES}) LIMIT 1").fetchone()
                or db.execute("SELECT count(*) FROM blobs").fetchone()[0] != len(payloads)
                or any(payloads.get(key) != length for key, length in db.execute("SELECT sha256,size_bytes FROM blobs"))):
            raise BackupError("INCOMPLETE_LIBRARY")


def _copy(archive: zipfile.ZipFile, name: str, stream: BinaryIO, expected: str,
          cancelled: Callable[[], bool], *, readonly: bool) -> None:
    size = archive.getinfo(name).file_size
    with archive.open(name) as src:
        if v1._transfer(src, stream, size, cancelled) != expected:
            raise BackupError("INVALID_BACKUP")
    stream.flush()
    if readonly:
        os.fchmod(stream.fileno(), 0o444)
    os.fsync(stream.fileno())
    stream.seek(0)
    if v1._transfer(stream, None, size, cancelled) != expected:
        raise BackupError("RESTORE_VERIFICATION_FAILED")


def _unpack(archive: zipfile.ZipFile, fd: int, tree: Tree, db_hash: str, payloads: dict[str, int],
            cancelled: Callable[[], bool]) -> None:
    with tree.file(fd, "state.sqlite3") as db:
        _copy(archive, "state.sqlite3", db, db_hash, cancelled, readonly=False)
        _database(db.fileno(), payloads, cancelled)
    for name in ("backups", "logs", "tmp"):
        with tree.directory(fd, name):
            pass
    with tree.directory(fd, "blobs") as (blobs, store):
        for key in sorted(payloads):
            v1._check(cancelled)
            with store.directory(blobs, key[:2]) as (bucket, group), group.file(bucket, key) as stream:
                _copy(archive, f"blobs/{key[:2]}/{key}", stream, key, cancelled, readonly=True)


def restore_backup(active: DataLayout, source: Path | None, destination: Path | None, *,
                   cancelled: Callable[[], bool] = lambda: False) -> BackupSummary:
    """Create a new inactive library. The existing Core layout is an exclusion boundary only."""
    if source is None or destination is None:
        raise BackupError("CANCELLED")
    v1._check(cancelled)
    if sys.platform not in ("darwin", "linux"):
        raise BackupError("UNSUPPORTED_FILESYSTEM")
    if not source.is_absolute() or ".." in source.parts or not v1._valid_name(source.name):
        raise BackupError("INVALID_BACKUP")
    try:
        root = v1._resolve(active.root, "INVALID_TARGET")
        # Exit closes and rechecks the input first; only then may the workspace
        # context publish the completed tree.
        with (new_workspace(destination, root, cancelled) as (fd, tree), _source(source, root) as stream,
              zipfile.ZipFile(stream) as archive):
            db_hash, payloads, summary = _index(archive)
            _unpack(archive, fd, tree, db_hash, payloads, cancelled)
        return summary
    except BackupError:
        raise
    except OSError as exc:
        v1._check(cancelled)
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise BackupError("NO_SPACE") from None
        raise BackupError("RESTORE_FAILED") from None
    except sqlite3.Error as exc:
        v1._check(cancelled)
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_TOOBIG:
            raise BackupError("BACKUP_LIMIT") from None
        raise BackupError("INVALID_BACKUP") from None
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError,
            NotImplementedError, zipfile.BadZipFile, EOFError):
        v1._check(cancelled)
        raise BackupError("INVALID_BACKUP") from None
