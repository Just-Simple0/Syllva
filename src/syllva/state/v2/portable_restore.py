"""Restore one explicitly selected portable backup into a *new*, inactive library.

Core only. No user-profile lookup, credential service, automatic recovery,
renderer path input, live database access, application launch or migration.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import sys
import zipfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import BinaryIO

from syllva.library.paths import DataLayout
from syllva.state.v2 import portable_backup as v1
from syllva.state.v2 import portable_format as fmt
from syllva.state.v2.portable_backup import BackupError, BackupSummary
from syllva.state.v2.portable_restore_tree import Tree, new_workspace

SourceIdentity = tuple[int, int, int, int, int]


def _identity(info: os.stat_result) -> SourceIdentity:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _source(path: Path, root: Path, expected: SourceIdentity | None) -> Iterator[int]:
    parent = v1._resolve(path.parent, "INVALID_BACKUP")
    v1._outside(parent, root)
    with v1._directory(parent) as selected:
        v1._assert_selected(path, selected, root)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=selected)
        try:
            original = os.fstat(fd)
            if not stat.S_ISREG(original.st_mode):
                raise BackupError("INVALID_BACKUP")
            if expected is not None and _identity(original) != expected:
                raise BackupError("BACKUP_CHANGED")
            yield fd
            v1._assert_selected(path, selected, root)
            try:
                current = os.stat(path.name, dir_fd=selected, follow_symlinks=False)
            except FileNotFoundError:
                raise BackupError("BACKUP_CHANGED") from None
            if _identity(original) != _identity(current):
                raise BackupError("BACKUP_CHANGED")
        finally:
            os.close(fd)


def _database(fd: int, payloads: dict[str, int], cancelled: Callable[[], bool]) -> None:
    # Both OSes provide this handle view. A renamed Finder folder cannot redirect
    # validation to a different pathname. SQLite is read-only without journals.
    path = "/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"
    with closing(sqlite3.connect(f"file:{path}/{fd}?immutable=1&mode=ro", uri=True)) as db:
        if v1._portable_inventory(db, os.fstat(fd).st_size, cancelled) != payloads:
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
    # Publish the same inode ordinary Core would flock. It is never acquired
    # or populated during restore, and it is not a portable archive member.
    with tree.file(fd, "db.lock") as lock:
        os.fsync(lock.fileno())
    for name in ("backups", "logs", "tmp"):
        with tree.directory(fd, name):
            pass
    with tree.directory(fd, "blobs") as (blobs, store):
        for key in sorted(payloads):
            v1._check(cancelled)
            with store.directory(blobs, key[:2]) as (bucket, group), group.file(bucket, key) as stream:
                _copy(archive, f"blobs/{key[:2]}/{key}", stream, key, cancelled, readonly=True)


def restore_backup(active: DataLayout, source: Path | None, destination: Path | None, *,
                   cancelled: Callable[[], bool] = lambda: False, expected_source: SourceIdentity | None = None,
                   expected_parent: tuple[int, int] | None = None) -> BackupSummary:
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
        # Bind the selected source and index before making a workspace.
        # Close and recheck the source before the only publication point.
        with ExitStack() as inputs:
            archive_fd = inputs.enter_context(_source(source, root, expected_source))
            archive = inputs.enter_context(fmt.read_archive(archive_fd))
            db_hash, payloads, summary = fmt.index(archive)
            with new_workspace(destination, root, cancelled, expected_parent=expected_parent) as (fd, tree):
                _unpack(archive, fd, tree, db_hash, payloads, cancelled)
                inputs.close()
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
