"""Private filesystem operations for native, no-replace restoration (no application activation)."""

from __future__ import annotations

import ctypes
import errno
import os
import secrets
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from syllva.state.v2.portable_backup import (
    BackupError,
    _assert_selected,
    _check,
    _directory,
    _outside,
    _remove_owned,
    _resolve,
    _valid_name,
)


def _publish(parent: int, staging: str, destination: str) -> None:
    # POSIX rename(2) silently replaces an existing *empty* directory. Never use
    # a check-then-rename in its place. The flags below are public OS ABI values.
    library = ctypes.CDLL(None, use_errno=True)
    name, flag = ("renameatx_np", 4) if sys.platform == "darwin" else ("renameat2", 1)
    operation = getattr(library, name, None)
    if operation is None:
        raise BackupError("UNSUPPORTED_FILESYSTEM")
    operation.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    operation.restype = ctypes.c_int
    if operation(parent, os.fsencode(staging), parent, os.fsencode(destination), flag):
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise BackupError("TARGET_EXISTS")
        if code in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL, errno.EXDEV):
            raise BackupError("UNSUPPORTED_FILESYSTEM")
        raise OSError(code, "directory publication")


@dataclass
class Tree:
    # Only entries we created are removed on rollback, and only by identity.
    # All writing/cleanup is relative to already-open directory descriptors.
    children: dict[str, tuple[os.stat_result, Tree | None]] = field(default_factory=dict)

    @contextmanager
    def directory(self, fd: int, name: str) -> Iterator[tuple[int, Tree]]:
        if name not in self.children:
            os.mkdir(name, 0o700, dir_fd=fd)
            self.children[name] = (os.stat(name, dir_fd=fd, follow_symlinks=False), Tree())
        expected, subtree = self.children[name]
        with _directory(name, fd) as child:
            if subtree is None or not os.path.samestat(expected, os.fstat(child)):
                raise BackupError("TARGET_CHANGED")
            yield child, subtree

    @contextmanager
    def file(self, fd: int, name: str) -> Iterator[BinaryIO]:
        opened = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(opened, "w+b") as stream:
            self.children[name] = os.fstat(opened), None
            yield stream
            self.children[name] = os.fstat(opened), None

    def finish(self, fd: int, *, discard: bool, cancelled: Callable[[], bool], sync: bool = True) -> None:
        if not discard and set(os.listdir(fd)) != self.children.keys():
            raise BackupError("TARGET_CHANGED")
        for name, (expected, subtree) in self.children.items():
            if not discard:
                _check(cancelled)
            try:
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if discard:
                    continue
                raise BackupError("TARGET_CHANGED") from None
            if not os.path.samestat(expected, current):
                if discard:
                    continue
                raise BackupError("TARGET_CHANGED")
            if subtree is not None:
                with _directory(name, fd) as sub_fd:
                    if not os.path.samestat(expected, os.fstat(sub_fd)):
                        raise BackupError("TARGET_CHANGED")
                    subtree.finish(sub_fd, discard=discard, cancelled=cancelled, sync=sync)
            elif not discard and (current.st_size != expected.st_size or current.st_mtime_ns != expected.st_mtime_ns
                                  or current.st_ctime_ns != expected.st_ctime_ns):
                raise BackupError("TARGET_CHANGED")
            if discard:
                _remove_owned(fd, name, expected, directory=subtree is not None)
        if not discard and sync:
            os.fsync(fd)


@contextmanager
def new_workspace(destination: Path, active_root: Path, cancelled: Callable[[], bool], *,
                  expected_parent: tuple[int, int] | None = None) -> Iterator[tuple[int, Tree]]:
    if not destination.is_absolute() or ".." in destination.parts or not _valid_name(destination.name):
        raise BackupError("INVALID_TARGET")
    parent = _resolve(destination.parent, "INVALID_TARGET")
    _outside(parent, active_root)
    stage = ".syllva-restore-" + secrets.token_hex(16)
    published = False
    try:
        with _directory(parent) as selected:
            info = os.fstat(selected)
            if expected_parent is not None and (info.st_dev, info.st_ino) != expected_parent:
                raise BackupError("TARGET_CHANGED")
            _assert_selected(destination, selected, active_root)
            try:
                os.stat(destination.name, dir_fd=selected, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise BackupError("TARGET_EXISTS")
            os.mkdir(stage, 0o700, dir_fd=selected)
            expected = os.stat(stage, dir_fd=selected, follow_symlinks=False)
            tree = Tree()
            try:
                with _directory(stage, selected) as fd:
                    if (not os.path.samestat(expected, os.fstat(fd)) or expected.st_uid != os.geteuid()
                            or stat.S_IMODE(expected.st_mode) & 0o077):
                        raise BackupError("TARGET_CHANGED")
                    try:
                        yield fd, tree
                        tree.finish(fd, discard=False, cancelled=cancelled)
                        _assert_selected(destination, selected, active_root)
                        if not os.path.samestat(expected, os.stat(stage, dir_fd=selected, follow_symlinks=False)):
                            raise BackupError("TARGET_CHANGED")
                        _check(cancelled)
                        _publish(selected, stage, destination.name)
                        published = True
                        try:
                            os.fsync(selected)
                        except OSError:
                            raise BackupError("PUBLISHED_SYNC_UNCONFIRMED") from None
                        try:
                            # A folder can retain its identity while a file inside it
                            # is moved. Never announce success for an incomplete tree.
                            tree.finish(fd, discard=False, cancelled=lambda: False, sync=False)
                            same_parent = os.path.samestat(os.stat(destination.parent), os.fstat(selected))
                            same_root = os.path.samestat(os.lstat(destination), expected)
                        except (OSError, BackupError):
                            same_parent = same_root = False
                        if not same_parent or not same_root:
                            raise BackupError("PUBLISHED_TARGET_CHANGED")
                    finally:
                        if not published:
                            try:
                                tree.finish(fd, discard=True, cancelled=cancelled)
                            except OSError:
                                raise BackupError("STAGING_CLEANUP_INCOMPLETE") from None
            finally:
                if not published:
                    try:
                        _remove_owned(selected, stage, expected, directory=True)
                    except OSError:
                        raise BackupError("STAGING_CLEANUP_INCOMPLETE") from None
    except (OSError, ValueError, MemoryError):
        if published:
            raise BackupError("PUBLISHED_CLEANUP_INCOMPLETE") from None
        raise
