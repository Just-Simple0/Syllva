"""Prepare or observe the synthetic native library A2 fixture. Never launch Syllva."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PARENT = Path("/private/tmp")
PREFIX = "syllva-native-a2-"
MARKER = ".syllva-native-a2"
MARKER_BYTES = b"synthetic native library A2 fixture v1\n"
ARCHIVE = "a2-synthetic.syllvabackup"
SNAPSHOT_ROLES = ("ordinary", "ordinary-quiescent", "reference", "archive", "restored")
RESTORED = re.compile(r"Syllva-복원-[0-9a-f]{16}\Z")
SEED_TEST = REPO / "tests/contract/v2/test_v2_recovered_view.py"
SEED_NODE = "test_view_round_trip_is_detached_read_only_and_never_opens_default"
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)


class FixtureError(ValueError):
    """A path-free diagnostic for a non-fixture or unsafe layout."""


@contextmanager
def _open(entry: str | Path, flags: int, parent: int | None = None) -> Iterator[int]:
    fd = os.open(entry, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _root(path: Path) -> Iterator[int]:
    if path.parent != PARENT or not path.name.startswith(PREFIX):
        raise FixtureError("Expected a fresh case made by this tool under /private/tmp.")
    with _open(path, DIR_FLAGS) as root:
        info = os.fstat(root)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise FixtureError("Expected an owner-only fixture directory.")
        with _open(MARKER, FILE_FLAGS, root) as marker:
            info = os.fstat(marker)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or os.read(marker, 128) != MARKER_BYTES):
                raise FixtureError("Expected this tool's synthetic fixture marker.")
        yield root


def _seed() -> Path:
    root = Path(tempfile.mkdtemp(prefix=PREFIX, dir=PARENT))
    for name in ("home", "tmp", "exports", "restores", "evidence"):
        (root / name).mkdir(mode=0o700)
    base = root / "fixture-work"
    # Pass ONLY a unique, absent base. Pytest may delete a previously
    # existing --basetemp, so never let the operator choose this path.
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
        "PYTHONPATH": str(REPO / "src"), "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", base,
         f"{SEED_TEST}::{SEED_NODE}"], cwd=REPO, env=env, timeout=90, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0 or "1 passed" not in result.stdout:
        raise FixtureError("The unchanged synthetic recovery contract did not pass; no case is authorized.")
    choices = [p for p in base.glob("*/ordinary") if p.is_dir() and not p.is_symlink() and not p.parent.is_symlink()]
    if len(choices) != 1:
        raise FixtureError("The seed contract did not produce exactly one ordinary fixture.")
    ordinary = choices[0]
    reference = ordinary.parent / "restored"
    if not reference.is_dir() or reference.is_symlink():
        raise FixtureError("The synthetic restored control is missing.")
    # Only move this test's generated trees, never a user-provided path.
    shutil.move(ordinary, root / "ordinary")
    shutil.move(reference, root / "reference")
    for kind in ("ordinary", "reference"):
        path = root / kind / "state.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            counts = db.execute("SELECT (SELECT count(*) FROM canvas_profile), "
                                "(SELECT count(*) FROM canvas_courses)").fetchone()
            if counts != (0, 0):
                raise FixtureError("A synthetic library unexpectedly contains a Canvas profile or link.")
    fd = os.open(root / MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(MARKER_BYTES)
    return root


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _record(name: str, fd: int, *, tree: bool, skip_runtime: bool = False) -> Iterator[dict[str, Any]]:
    first = os.fstat(fd)
    row = dict(zip(("dev", "ino", "mode", "size", "mtime_ns", "ctime_ns"), _stamp(first), strict=True))
    row["name"] = name
    if tree and stat.S_ISDIR(first.st_mode):
        row["type"] = "directory"
        yield row
        for child in sorted(os.listdir(fd)):
            if skip_runtime and child in {"logs", "tmp"}:
                # Only the seed/ordinary baseline omits normal runtime changes.
                continue
            expected = os.stat(child, dir_fd=fd, follow_symlinks=False)
            is_dir = stat.S_ISDIR(expected.st_mode)
            if not is_dir and not stat.S_ISREG(expected.st_mode):
                raise FixtureError("A fixture contains a link or special file; no snapshot recorded.")
            with _open(child, DIR_FLAGS if is_dir else FILE_FLAGS, fd) as found:
                if _stamp(os.fstat(found)) != _stamp(expected):
                    raise FixtureError("A fixture entry changed during capture; repeat with stable data.")
                yield from _record(f"{name}/{child}", found, tree=is_dir)
            if _stamp(os.stat(child, dir_fd=fd, follow_symlinks=False)) != _stamp(expected):
                raise FixtureError("A fixture entry changed during capture; repeat with stable data.")
    elif stat.S_ISREG(first.st_mode) and first.st_nlink == 1:
        row["type"] = "file"
        with os.fdopen(os.dup(fd), "rb") as stream:
            row["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        yield row
    else:
        raise FixtureError("Expected a regular, non-linked fixture entry.")
    if _stamp(os.fstat(fd)) != _stamp(first):
        raise FixtureError("A fixture changed during capture; repeat with stable data.")


@contextmanager
def _restored(root: int, name: str) -> Iterator[int]:
    if RESTORED.fullmatch(name) is None:
        raise FixtureError("Expected just the new Syllva-generated folder name under restores.")
    with _open("restores", DIR_FLAGS, root) as parent, _open(name, DIR_FLAGS, parent) as chosen:
        yield chosen


def _snapshot(case: Path, role: str, name: str | None) -> dict[str, Any]:
    if role not in SNAPSHOT_ROLES:
        raise FixtureError("Expected a named synthetic snapshot role.")
    if (role == "restored") != (name is not None):
        raise FixtureError("Use the generated folder name only with the restored role.")
    with _root(case) as root:
        if role == "archive":
            with _open("exports", DIR_FLAGS, root) as exports, _open(ARCHIVE, FILE_FLAGS, exports) as opened:
                rows = list(_record(ARCHIVE, opened, tree=False))
        elif role == "restored" and name is not None:
            with _restored(root, name) as opened:
                rows = list(_record("restored", opened, tree=True))
        else:
            directory = "ordinary" if role == "ordinary-quiescent" else role
            with _open(directory, DIR_FLAGS, root) as opened:
                rows = list(_record(directory, opened, tree=True, skip_runtime=role == "ordinary"))
    return {"role": role, "entries": rows}


def _hold_lock(case: Path, name: str) -> None:
    import fcntl

    with _root(case) as root, _restored(root, name) as chosen, _open("db.lock", FILE_FLAGS, chosen) as lock:
        info = os.fstat(lock)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or info.st_size != 0 or stat.S_IMODE(info.st_mode) != 0o600):
            raise FixtureError("Expected the exact empty lock of a fresh synthetic restore.")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print("Synthetic restored library lock held. Press Enter to release.", flush=True)
        sys.stdin.readline()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_subparsers(dest="command", required=True)
    mode.add_parser("seed")
    snap = mode.add_parser("snapshot")
    snap.add_argument("case", type=Path)
    snap.add_argument("role", choices=SNAPSHOT_ROLES)
    snap.add_argument("restored_folder", nargs="?")
    hold = mode.add_parser("hold-lock")
    hold.add_argument("case", type=Path)
    hold.add_argument("restored_folder")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.exit(1, "The A2 fixture is for a dedicated macOS test environment.\n")
    try:
        if args.command == "seed":
            print(_seed())
        elif args.command == "snapshot":
            print(json.dumps(_snapshot(args.case, args.role, args.restored_folder), ensure_ascii=False, sort_keys=True))
        else:
            _hold_lock(args.case, args.restored_folder)
    except FixtureError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        parser.exit(1, "Synthetic fixture operation not confirmed; do not use the result as evidence.\n")


if __name__ == "__main__":
    main()
