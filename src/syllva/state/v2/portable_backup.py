"""Core-only, local library backup v1. No renderer route or restore operation.

The input Database is owned by the running Core. A native save dialog supplies
the destination and its directory identity; never accept these from the web view.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PureWindowsPath
from typing import IO, BinaryIO

from syllva.library.blobs import InvalidBlobKey, validate_key
from syllva.state.v2 import migrate
from syllva.state.v2 import portable_format as fmt
from syllva.state.v2.database import Database
from syllva.state.v2.portable_format import BackupError, BackupSummary

__all__ = ["BackupError", "BackupSummary", "export_backup"]

_SCHEMA = fmt.SCHEMA
_CHUNK = 1 << 20
_REFERENCES = """
  SELECT blob_sha256 FROM source_versions UNION SELECT blob_sha256 FROM derivatives
  UNION SELECT body_blob_sha256 FROM ai_artifacts UNION SELECT body_blob_sha256 FROM user_notes
  UNION SELECT previous_blob_sha256 FROM user_edits WHERE previous_blob_sha256 IS NOT NULL
  UNION SELECT sha256 FROM blob_refs
"""
_SUGGESTION = frozenset({"course_hint", "archive_review_reason", "canvas_replacement", "blockers",
                         "suggested_course_key", "suggested_kind", "suggested_date", "suggested_week",
                         "suggestion_source", "suggestion_note", "canvas_basis", "error"})


def _check(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise BackupError("CANCELLED")


def _schema(db: sqlite3.Connection) -> list[tuple[object, ...]]:
    return db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()


def _valid_name(name: object) -> bool:
    return (isinstance(name, str) and bool(name) and name not in (".", "..") and not PureWindowsPath(name).drive
            and not any(ch in name for ch in ("/", "\\", "\x00")))


def _validate_database(db: sqlite3.Connection) -> None:
    # Compare the actual schema (including columns/triggers), not only its
    # self-reported version. Unknown data must not become a portable archive.
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as reference:
        migrations = migrate.bundled_migrations()
        if [m.version for m in migrations] != list(range(1, _SCHEMA + 1)):
            raise BackupError("UNSUPPORTED_LIBRARY")
        migrate.migrate(reference, migrations)
        if (_schema(reference) != _schema(db) or
                dict(db.execute("SELECT version,checksum FROM schema_migrations")) !=
                {m.version: m.checksum for m in migrations}):
            raise BackupError("UNSUPPORTED_LIBRARY")
    if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or
            db.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise BackupError("INCOMPLETE_LIBRARY")
    if db.execute("SELECT 1 FROM checkpoints LIMIT 1").fetchone():
        # Opaque worker state has no portable contract in v020.
        raise BackupError("UNSUPPORTED_LIBRARY")
    if (db.execute("SELECT 1 FROM source_versions WHERE source_hash != 'sha256:' || blob_sha256 LIMIT 1").fetchone() or
            db.execute("SELECT 1 FROM blobs WHERE typeof(sha256) != 'text' OR typeof(size_bytes) != 'integer' LIMIT 1").fetchone()):
        raise BackupError("INCOMPLETE_LIBRARY")


def _metadata(db: sqlite3.Connection, *, project: bool) -> None:
    names = ("SELECT display_name FROM source_files UNION ALL SELECT display_name FROM intake_candidates "
             "UNION ALL SELECT display_name FROM canvas_files WHERE display_name IS NOT NULL")
    if any(not _valid_name(name) for (name,) in db.execute(names)):
        raise BackupError("NONPORTABLE_METADATA")
    for (raw,) in db.execute("SELECT attachment_json FROM canvas_items"):
        attachment = json.loads(raw)
        if not isinstance(attachment, list):
            raise BackupError("NONPORTABLE_METADATA")
        for item in attachment:
            if (not isinstance(item, dict) or set(item) - {"id", "display_name", "content_type", "size", "updated_at", "locked"}
                    or item.get("display_name") is not None and not _valid_name(item["display_name"])):
                raise BackupError("NONPORTABLE_METADATA")
    suggestions = ("SELECT id,channel,state,material_id,replaces_material,suggestion_json "
                   "FROM intake_candidates WHERE suggestion_json IS NOT NULL ORDER BY id")
    for key, channel, state, material, replacement, raw in db.execute(suggestions):
        info = json.loads(raw)
        if not isinstance(info, dict) or info.keys() - _SUGGESTION:
            raise BackupError("NONPORTABLE_METADATA")
        # Live credential generations and unbounded exception text (which may
        # include a local file path) are not academic history.
        if not project and ("error" in info or "canvas_basis" in info):
            raise BackupError("NONPORTABLE_METADATA")
        info.pop("error", None)
        info.pop("canvas_basis", None)
        # Only known scalar hints and the two fields of a historical version
        # link are portable. Never re-emit unknown nested metadata or raw JSON.
        for name, value in info.items():
            if name == "canvas_replacement":
                if (not isinstance(value, dict) or value.keys() != {"material_id", "version_id"}
                        or not _valid_name(value["material_id"]) or type(value["version_id"]) is not int):
                    raise BackupError("NONPORTABLE_METADATA")
            elif name == "blockers":
                if not isinstance(value, list) or not all(_valid_name(item) for item in value):
                    raise BackupError("NONPORTABLE_METADATA")
            elif name == "suggested_week":
                if value is not None and type(value) is not int:
                    raise BackupError("NONPORTABLE_METADATA")
            elif value is not None and not _valid_name(value):
                raise BackupError("NONPORTABLE_METADATA")
        blockers = info.get("blockers", [])
        if (state in ("RECEIVED", "CLASSIFYING", "NEEDS_REVIEW") and
                ("canvas_replacement" in info or info.get("archive_review_reason") == "REPLACES_VERIFIED"
                 or "REPLACES_VERIFIED" in blockers)):
            # The archived revision is valid bytes and stays available. Only
            # the old connection's *pending* replace action becomes manual
            # intake, never confirmation or a change to the active version.
            if not project or channel != "CANVAS" or material is not None or replacement is not None:
                raise BackupError("NONPORTABLE_METADATA")
            info.pop("canvas_replacement", None)
            if info.get("archive_review_reason") == "REPLACES_VERIFIED":
                info.pop("archive_review_reason")
            info["blockers"] = [b for b in blockers if b not in ("REPLACES_VERIFIED", "OFFLINE_MANUAL_REVIEW")]
            info["blockers"].append("OFFLINE_MANUAL_REVIEW")
            # Use only state-machine transitions allowed by the v020 schema;
            # this detached candidate will not be automatically processed.
            if state == "RECEIVED":
                db.execute("UPDATE intake_candidates SET state='CLASSIFYING' WHERE id=?", (key,))
            db.execute("UPDATE intake_candidates SET state='NEEDS_REVIEW' WHERE id=?", (key,))
        if project:
            db.execute("UPDATE intake_candidates SET suggestion_json=? WHERE id=?", (json.dumps(info, ensure_ascii=False), key))


def _project(db: sqlite3.Connection) -> None:
    _validate_database(db)
    _metadata(db, project=True)
    db.execute("UPDATE intake_candidates SET reason_message=NULL WHERE reason_message IS NOT NULL")
    # This mirrors forgetting the connection *only in the detached copy*;
    # never call the runtime disconnect/recovery service or access a keychain.
    db.execute("DELETE FROM canvas_inbox_baselines")
    db.execute("DELETE FROM canvas_courses")
    db.execute("DELETE FROM canvas_profile")
    # Keep the grouping and complete-briefing receipts (schema 007 requires
    # non-null generations); these inert namespaces can never match a new
    # connection's 32-hex generation. Do not erase an old collection's content.
    for column in ("profile_generation", "link_generation"):
        db.execute(f"WITH old(value,slot) AS MATERIALIZED (SELECT DISTINCT {column}, dense_rank() OVER (ORDER BY {column}) "
                   f"FROM canvas_collections WHERE {column} IS NOT NULL) UPDATE canvas_collections SET {column}="
                   f"(SELECT 'offline-' || slot FROM old WHERE value=canvas_collections.{column}) WHERE {column} IS NOT NULL")
    db.execute(f"DELETE FROM blobs WHERE sha256 NOT IN ({_REFERENCES})")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise BackupError("INCOMPLETE_LIBRARY")


def _snapshot(live: Database, destination: Path, cancelled: Callable[[], bool]) -> None:
    if not live.lock.held:
        raise BackupError("LIBRARY_NOT_OPEN")
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as copy:
        copy.execute("PRAGMA temp_store=MEMORY")
        if not live.writer().snapshot_to(copy, lambda *_: _check(cancelled)):
            raise BackupError("LIBRARY_BUSY")
        copy.execute("PRAGMA trusted_schema=OFF")
        copy.execute("PRAGMA foreign_keys=ON")
        copy.set_progress_handler(lambda: int(cancelled()), 10000)
        _project(copy)
        # The online backup initially contains free pages. Export *only* a fresh
        # compacted database from the sanitized in-memory snapshot, never its raw pages.
        copy.execute("VACUUM INTO ?", (str(destination),))


@contextmanager
def _directory(path: str | Path, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _blob(tree: int, key: str, expected: int) -> Iterator[BinaryIO]:
    try:
        validate_key(key)
    except InvalidBlobKey:
        raise BackupError("INCOMPLETE_LIBRARY") from None
    with _directory(key[:2], tree) as bucket:
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=bucket)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != expected:
                raise BackupError("INCOMPLETE_LIBRARY")
            yield stream


def _transfer(src: IO[bytes], out: IO[bytes] | None, size: int, cancelled: Callable[[], bool]) -> str:
    digest = hashlib.sha256()
    left = size
    while left:
        _check(cancelled)
        part = src.read(min(left, _CHUNK))
        if not part:
            raise BackupError("INCOMPLETE_LIBRARY")
        digest.update(part)
        if out is not None:
            out.write(part)
        left -= len(part)
    if src.read(1):
        raise BackupError("INCOMPLETE_LIBRARY")
    return digest.hexdigest()


def _portable_inventory(db: sqlite3.Connection, size: int, cancelled: Callable[[], bool]) -> dict[str, int]:
    """Validate the same detached DB before publishing an export or accepting a restore."""
    if size > fmt.MAX_DB:
        raise BackupError("BACKUP_LIMIT")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, fmt.MAX_SQLITE_VALUE)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.set_progress_handler(lambda: int(cancelled()), 10_000)
    try:
        _validate_database(db)
        if size > fmt.MAX_SQLITE_VALUE:
            # Named columns come exclusively from the already verified reference
            # schema. Inspect lengths in SQLite rather than loading library text.
            for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
                columns = [name for (name,) in db.execute("SELECT name FROM pragma_table_info(?)", (table,))]
                lengths = "+".join(f'coalesce(length(CAST("{col}" AS BLOB)),0)' for col in columns)
                if db.execute(f'SELECT 1 FROM "{table}" WHERE {lengths} > ? LIMIT 1', (fmt.MAX_SQLITE_VALUE,)).fetchone():
                    raise BackupError("BACKUP_LIMIT")
        _metadata(db, project=False)
        if (db.execute("PRAGMA freelist_count").fetchone() != (0,)
                or db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0] != size):
            raise BackupError("INVALID_BACKUP")
        if (any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in
                ("canvas_profile", "canvas_courses", "canvas_inbox_baselines"))
                or db.execute("SELECT 1 FROM intake_candidates WHERE reason_message IS NOT NULL LIMIT 1").fetchone()):
            raise BackupError("NONPORTABLE_METADATA")
        generations = ("SELECT profile_generation FROM canvas_collections UNION "
                       "SELECT link_generation FROM canvas_collections")
        for (key,) in db.execute(generations):
            if key is not None and (not isinstance(key, str) or not re.fullmatch(r"offline-[1-9][0-9]*", key)):
                raise BackupError("NONPORTABLE_METADATA")
        if db.execute("SELECT count(*) FROM blobs").fetchone()[0] > fmt.MAX_BLOBS:
            raise BackupError("BACKUP_LIMIT")
        if db.execute(f"SELECT sha256 FROM blobs EXCEPT SELECT * FROM ({_REFERENCES}) LIMIT 1").fetchone():
            raise BackupError("INCOMPLETE_LIBRARY")
        rows = dict(db.execute("SELECT sha256,size_bytes FROM blobs ORDER BY sha256"))
        if any(length > fmt.MAX_BLOB for length in rows.values()) or size + sum(rows.values()) > fmt.MAX_ARCHIVE:
            raise BackupError("BACKUP_LIMIT")
        return rows
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_TOOBIG:
            raise BackupError("BACKUP_LIMIT") from None
        raise


def _build(live: Database, out: BinaryIO, db_file: Path, cancelled: Callable[[], bool]) -> BackupSummary:
    # Read the compacted file itself, not the transient DB, when enumerating
    # payloads. Foreign-key owners are authoritative even if blob_refs lags.
    with (closing(sqlite3.connect(db_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as portable,
          _directory(live.layout.blobs_dir) as tree):
        size = db_file.stat().st_size
        rows = _portable_inventory(portable, size, cancelled)
        total = BackupSummary(len(rows), sum(rows.values()))
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:
            with db_file.open("rb") as src, archive.open("state.sqlite3", "w", force_zip64=True) as dest:
                digest = _transfer(src, dest, size, cancelled)
            for key, length in rows.items():
                try:
                    with _blob(tree, key, length) as source, archive.open(f"blobs/{key[:2]}/{key}", "w", force_zip64=True) as dest:
                        if _transfer(source, dest, length, cancelled) != key:
                            raise BackupError("INCOMPLETE_LIBRARY")
                except (FileNotFoundError, NotADirectoryError) as exc:
                    raise BackupError("INCOMPLETE_LIBRARY") from exc
            manifest = json.dumps({"format": "syllva-portable-library", "version": 1, "schema": _SCHEMA,
                                   "database_sha256": digest, "blob_count": total.blob_count,
                                   "blob_bytes": total.blob_bytes}, separators=(",", ":")).encode()
            archive.writestr("manifest.json", manifest)
        out.flush()
        os.fsync(out.fileno())
        with fmt.read_archive(out.fileno()) as check:
            if fmt.index(check) != (digest, rows, total) or check.read("manifest.json") != manifest:
                raise BackupError("INVALID_OUTPUT")
            with check.open("state.sqlite3") as stored:
                if _transfer(stored, None, size, cancelled) != digest:
                    raise BackupError("INVALID_OUTPUT")
            for key, length in rows.items():
                with check.open(f"blobs/{key[:2]}/{key}") as stored:
                    if _transfer(stored, None, length, cancelled) != key:
                        raise BackupError("INVALID_OUTPUT")
    return total


def _remove_owned(parent: int, name: str, expected: os.stat_result, directory: bool = False) -> None:
    """Never remove an entry that replaced our staging name during export."""
    try:
        actual = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if os.path.samestat(actual, expected):
            (os.rmdir if directory else os.unlink)(name, dir_fd=parent)
    except FileNotFoundError:
        pass


def _outside(parent: Path, root: Path) -> None:
    if any(os.path.samefile(folder, root) for folder in (parent, *parent.parents)):
        raise BackupError("INVALID_TARGET")


def _resolve(path: Path, error: str) -> Path:
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        # CPython 3.11/3.12 reports a symlink cycle as RuntimeError. Catch it
        # only here, not around unrelated snapshot or filesystem operations.
        raise BackupError(error) from None


def _assert_selected(destination: Path, selected: int, root: Path) -> None:
    parent = _resolve(destination.parent, "TARGET_CHANGED")
    try:
        matches = os.path.samestat(os.stat(destination.parent), os.fstat(selected))
    except OSError:
        raise BackupError("TARGET_CHANGED") from None
    if not matches:
        raise BackupError("TARGET_CHANGED")
    _outside(parent, root)


def _verify_published(destination: Path, selected: int, expected: os.stat_result) -> None:
    """Check the user's exact path, not just the anchored directory entry."""
    try:
        parent_matches = os.path.samestat(os.stat(destination.parent), os.fstat(selected))
        entry = os.stat(destination, follow_symlinks=False)
    except OSError:
        raise BackupError("PUBLISHED_TARGET_CHANGED") from None
    if not parent_matches or not os.path.samestat(entry, expected) or entry.st_size != expected.st_size:
        raise BackupError("PUBLISHED_TARGET_CHANGED")


def export_backup(
    live: Database, destination: Path | None, *, cancelled: Callable[[], bool] = lambda: False,
    expected_parent: tuple[int, int] | None = None,
) -> BackupSummary:
    """Make a new exact local file. Unsupported filesystem primitives fail closed.

    POSIX native/Core foundation; do not expose to the renderer or use fallback
    copy/rename publication on filesystems without atomic non-replacing links.
    Cancellation is honoured up to the atomic publication point.
    """
    if destination is None:
        raise BackupError("CANCELLED")
    _check(cancelled)
    if os.name != "posix":
        raise BackupError("UNSUPPORTED_FILESYSTEM")
    if not destination.is_absolute() or ".." in destination.parts or not _valid_name(destination.name):
        raise BackupError("INVALID_TARGET")
    published = False
    try:
        parent = _resolve(destination.parent, "INVALID_TARGET")
        _outside(parent, live.layout.root)
        _outside(_resolve(Path(tempfile.gettempdir()), "BACKUP_FAILED"), live.layout.root)
        with _directory(parent) as selected, ExitStack() as clean:
            info = os.fstat(selected)
            if expected_parent is not None and (info.st_dev, info.st_ino) != expected_parent:
                raise BackupError("TARGET_CHANGED")
            _assert_selected(destination, selected, live.layout.root)
            # Anchor publication to the chosen directory descriptor. The
            # kernel's link operation refuses existing files, including symlinks.
            try:
                os.stat(destination.name, dir_fd=selected, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise BackupError("TARGET_EXISTS")
            private = ".syllva-backup-" + secrets.token_hex(16)
            os.mkdir(private, 0o700, dir_fd=selected)
            owned = os.stat(private, dir_fd=selected, follow_symlinks=False)
            clean.callback(_remove_owned, selected, private, owned, True)
            staging = clean.enter_context(_directory(private, selected))
            if (not os.path.samestat(owned, os.fstat(staging)) or owned.st_uid != os.geteuid()
                    or stat.S_IMODE(owned.st_mode) & 0o077):
                raise BackupError("TARGET_CHANGED")
            fd = os.open("archive", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=staging)
            clean.callback(_remove_owned, staging, "archive", os.fstat(fd))
            out = clean.enter_context(os.fdopen(fd, "w+b"))
            with tempfile.TemporaryDirectory(prefix="syllva-snapshot-") as scratch:
                db_file = Path(scratch) / "portable.sqlite3"
                _snapshot(live, db_file, cancelled)
                result = _build(live, out, db_file, cancelled)
            expected = os.fstat(fd)
            if not os.path.samestat(expected, os.stat("archive", dir_fd=staging, follow_symlinks=False)):
                raise BackupError("TARGET_CHANGED")
            _assert_selected(destination, selected, live.layout.root)
            out.close()  # a failed close is still a pre-publication failure
            _check(cancelled)
            os.link("archive", destination.name, src_dir_fd=staging, dst_dir_fd=selected, follow_symlinks=False)
            published = True
            try:
                os.fsync(selected)
            except OSError:
                # The complete file is already visible. Never remove a name
                # somebody might have replaced; distinguish this from success.
                raise BackupError("PUBLISHED_SYNC_UNCONFIRMED") from None
            clean.close()
            # The final check follows both sync and private cleanup. Do not
            # undo publication or interpret a new cancellation past the link.
            _verify_published(destination, selected, expected)
            return result
    except BackupError:
        raise
    except (OSError, sqlite3.Error, ValueError, zipfile.BadZipFile, KeyError, MemoryError) as exc:
        # Check the publication boundary before any ordinary failure or cancel
        # mapping. Even EEXIST can originate during directory cleanup (rmdir).
        if published:
            raise BackupError("PUBLISHED_CLEANUP_INCOMPLETE") from None
        if isinstance(exc, FileExistsError):
            raise BackupError("TARGET_EXISTS") from None
        _check(cancelled)
        if (isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", None))
                or isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL):
            raise BackupError("NO_SPACE") from None
        raise BackupError("BACKUP_FAILED") from None
