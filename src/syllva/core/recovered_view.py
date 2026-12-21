"""Internal recovered-library reader. Not a launch mode, IPC message or HTTP route.

Only a future Shell/Core transition may call this, after the ordinary Core
has stopped. The chosen folder is input, not the active DataLayout: never run
its SQLite file with the normal VFS, create its lock, migrate it, or initialize
any runtime service. SQLite opens only a detached, locked private snapshot.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, BinaryIO

from syllva.library.dblock import DatabaseLock, DatabaseLocked
from syllva.state.v2 import portable_backup as v1
from syllva.state.v2 import portable_format as fmt
from syllva.study.exam_drafts import EXAM
from syllva.study.practice import Outcome, PracticeRefused
from syllva.study.practice_store import PracticeStore

_VIEW_SLOT = threading.Lock()
_ACTIVE = ("db.lock", "state.sqlite3-wal", "state.sqlite3-shm", "state.sqlite3-journal")
_TEXT_LIMIT = 8 * 1024 * 1024
_PAGE = 50
_IMMUTABLE_CATALOG = """
    SELECT m.material_id, c.course_key, substr(f.display_name,1,255) AS title,
           substr(m.kind,1,80) AS kind, m.processing_status,
           v.source_version, v.blob_sha256,
           (u.verified=1 AND g.id IS NOT NULL) AS recorded_material_verified
    FROM materials m JOIN courses c ON c.id=m.course_id JOIN source_files f ON f.id=m.source_file_id
    JOIN source_versions v ON v.source_file_id=f.id AND v.source_version=(
        SELECT max(n.source_version) FROM source_versions n WHERE n.source_file_id=f.id
    )
    LEFT JOIN material_usage u ON u.material_id=m.id
    LEFT JOIN human_gate_log g ON g.id=u.verified_gate_id AND g.action='VERIFY_MATERIAL'
        AND g.target_kind='material' AND g.target_id=m.material_id
    WHERE f.deleted_at IS NULL AND length(m.material_id) BETWEEN 1 AND 124
        AND length(c.course_key) BETWEEN 1 AND 120
"""


@dataclass(frozen=True)
class RecoveredPDF:
    """Raw validated PDF byte stream, not an indexed or citable locator."""
    stream: BinaryIO
    source_status: str


class RecoveredViewError(RuntimeError):
    """Identified by an operation code, never by a path, SQL error or data text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _inactive(fd: int) -> None:
    for marker in _ACTIVE:
        try:
            os.stat(marker, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        # Even a previously used, empty or stale marker is not a fresh restore.
        # A read-only viewer must not open a potentially live SQLite/WAL pair.
        raise RecoveredViewError("NOT_INACTIVE")


def _identity(path: Path, directory: int) -> None:
    if not os.path.samestat(path.stat(), os.fstat(directory)):
        raise RecoveredViewError("SELECTION_CHANGED")


@contextmanager
def _file(parent: int, name: str) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RecoveredViewError("INCOMPLETE_LIBRARY")
        yield stream, info
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if _stamp(current) != _stamp(info) or _stamp(os.fstat(fd)) != _stamp(info):
            raise RecoveredViewError("SELECTION_CHANGED")


def _label(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and "\x00" not in value


@contextmanager
def _owned_io(code: str) -> Iterator[None]:
    """Translate a specific owned I/O operation, never a caller's work."""
    try:
        yield
    except OSError:
        raise RecoveredViewError(code) from None


def _copy_to_scratch(src: BinaryIO, out: IO[bytes], size: int, cancelled: Callable[[], bool],
                     *, source_error: str) -> str:
    # Only this pair of regular streams is involved. Keep their I/O failures
    # distinct: a full local scratch disk doesn't invalidate a recovered file.
    digest = hashlib.sha256()
    remain = size
    while remain:
        v1._check(cancelled)
        with _owned_io(source_error):
            block = src.read(min(remain, v1._CHUNK))
        if not block:
            raise RecoveredViewError(source_error)
        with _owned_io("VIEW_UNAVAILABLE"):
            if out.write(block) != len(block):
                raise RecoveredViewError("VIEW_UNAVAILABLE")
        digest.update(block)
        remain -= len(block)
    with _owned_io(source_error):
        if src.read(1):
            raise RecoveredViewError(source_error)
    return digest.hexdigest()


def _cleanup(resources: ExitStack, *, report: bool) -> None:
    try:
        resources.close()
    except (OSError, sqlite3.Error):
        # Don't replace a consumer exception (or GeneratorExit on EOF) with a
        # private-resource cleanup diagnosis.
        if report:
            raise RecoveredViewError("VIEW_UNAVAILABLE") from None


class RecoveredView:
    """Material bytes and historical observations only; no generic SQL or path API."""

    def __init__(self, root: Path, root_fd: int, tree: int, database: sqlite3.Connection,
                 original: os.stat_result, inventory: dict[str, int], scratch: Path,
                 cancelled: Callable[[], bool]) -> None:
        self._root, self._root_fd, self._tree = root, root_fd, tree
        self._db, self._original, self._inventory = database, original, inventory
        self._scratch, self._cancelled = scratch, cancelled
        self._closed = self._stale = False
        self._asset = threading.Lock()
        self._stream: BinaryIO | None = None

    def _check(self) -> None:
        if self._closed:
            raise RecoveredViewError("VIEW_CLOSED")
        if self._stale:
            raise RecoveredViewError("SELECTION_CHANGED")
        if self._cancelled():
            raise RecoveredViewError("CANCELLED")
        try:
            _identity(self._root, self._root_fd)
            _inactive(self._root_fd)
            now = os.stat("state.sqlite3", dir_fd=self._root_fd, follow_symlinks=False)
            blobs = os.stat("blobs", dir_fd=self._root_fd, follow_symlinks=False)
            if _stamp(now) != _stamp(self._original) or not os.path.samestat(blobs, os.fstat(self._tree)):
                raise RecoveredViewError("SELECTION_CHANGED")
        except (OSError, RecoveredViewError):
            self._stale = True
            raise RecoveredViewError("SELECTION_CHANGED") from None

    def _query(self, statement: str, parameters: tuple[object, ...]) -> list[sqlite3.Row]:
        # Statements are constants defined in this module, never caller SQL.
        self._check()
        try:
            rows = self._db.execute(statement, parameters).fetchall()
        except sqlite3.Error:
            self._check()
            raise RecoveredViewError("INVALID_RECORD") from None
        self._check()
        return rows

    def catalog(self, after: str = "") -> dict[str, Any]:
        if not isinstance(after, str) or len(after) > 124 or "\x00" in after:
            raise RecoveredViewError("UNKNOWN_RECORD")
        rows = self._query(_IMMUTABLE_CATALOG + " AND m.material_id>? ORDER BY m.material_id LIMIT 51", (after,))
        return {
            "items": [{"material_id": r["material_id"], "course_key": r["course_key"], "title": r["title"],
                       "kind": r["kind"], "source_version": r["source_version"], "status": r["processing_status"],
                       "recorded_material_verified": bool(r["recorded_material_verified"])} for r in rows[:_PAGE]],
            "next_after": rows[_PAGE - 1]["material_id"] if len(rows) > _PAGE else None,
        }

    def _source(self, material: str, version: int) -> sqlite3.Row:
        if not _label(material, 124) or type(version) is not int or not 0 < version < 2**63:
            raise RecoveredViewError("UNKNOWN_RECORD")
        rows = self._query(_IMMUTABLE_CATALOG + " AND m.material_id=? LIMIT 1", (material,))
        if not rows:
            raise RecoveredViewError("UNKNOWN_RECORD")
        row = rows[0]
        if row["source_version"] != version:
            raise RecoveredViewError("SOURCE_STALE")
        return row

    @contextmanager
    def _verified_blob(self, key: str, limit: int) -> Iterator[BinaryIO]:
        self._check()
        length = self._inventory.get(key)
        if length is None:
            raise RecoveredViewError("INCOMPLETE_LIBRARY")
        if length > limit:
            raise RecoveredViewError("BACKUP_LIMIT")
        if not self._asset.acquire(blocking=False):
            raise RecoveredViewError("VIEW_BUSY")
        resources = ExitStack()
        returned = False
        try:
            # A read lease exposes only a verified private copy, never an
            # unverified prefix or a mutable source file descriptor.
            with _owned_io("VIEW_UNAVAILABLE"):
                staged = resources.enter_context(tempfile.NamedTemporaryFile(dir=self._scratch))  # noqa: SIM115 - owned by ExitStack
            try:
                with _owned_io("INCOMPLETE_LIBRARY"), v1._directory(key[:2], self._tree) as bucket, _file(bucket, key) as (src, info):
                    if info.st_size != length or _copy_to_scratch(
                        src, staged.file, length, self._cancelled, source_error="INCOMPLETE_LIBRARY",
                    ) != key:
                        raise RecoveredViewError("INCOMPLETE_LIBRARY")
                    if not os.path.samestat(os.stat(key[:2], dir_fd=self._tree, follow_symlinks=False), os.fstat(bucket)):
                        raise RecoveredViewError("SELECTION_CHANGED")
            except v1.BackupError as exc:
                raise RecoveredViewError(exc.code) from None
            self._check()
            with _owned_io("VIEW_UNAVAILABLE"):
                staged.flush()
                stream = resources.enter_context(open(staged.name, "rb"))  # noqa: SIM115 - owned by ExitStack
            self._stream = stream
            yield stream
            returned = True
        finally:
            self._stream = None
            try:
                _cleanup(resources, report=returned)
            finally:
                self._asset.release()

    @contextmanager
    def pdf(self, material: str, version: int) -> Iterator[RecoveredPDF]:
        """Read an exact original without promoting it to citable evidence."""
        row = self._source(material, version)
        if row["kind"] == "TRANSCRIPT" or not row["title"].lower().endswith(".pdf"):
            raise RecoveredViewError("UNSUPPORTED_MATERIAL")
        status = row["processing_status"]
        if status != "READY" and not self._query(
            "SELECT 1 FROM intake_candidates c JOIN materials m ON m.id=c.material_id "
            "JOIN source_versions v ON v.id=c.source_version_id AND v.source_file_id=m.source_file_id "
            "WHERE m.material_id=? AND v.source_version=? AND ("
            "(m.processing_status='PARTIAL' AND c.state='PARTIAL') OR "
            "(m.processing_status='NEEDS_REVIEW' AND c.state='FAILED' "
            "AND c.reason_code IN ('NO_EXTRACTABLE_TEXT','NO_PAGE_INDEX'))) LIMIT 1", (material, version),
        ):
            raise RecoveredViewError("SOURCE_STALE")
        with self._verified_blob(row["blob_sha256"], fmt.MAX_BLOB) as reader:
            with _owned_io("VIEW_UNAVAILABLE"):
                size = reader.seek(0, os.SEEK_END)
                reader.seek(max(0, size - 2048))
                if not reader.read().rstrip(b"\0 \r\n\t\f").endswith(b"%%EOF"):
                    raise RecoveredViewError("INVALID_RECORD")
                reader.seek(0)
                if reader.read(5) != b"%PDF-":
                    raise RecoveredViewError("INVALID_RECORD")
                reader.seek(0)
            yield RecoveredPDF(reader, status)

    def transcript(self, material: str, version: int) -> str:
        """Read stored transcript text verbatim, including its original timestamps."""
        row = self._source(material, version)
        if row["kind"] != "TRANSCRIPT":
            raise RecoveredViewError("UNSUPPORTED_MATERIAL")
        if row["processing_status"] != "READY":
            raise RecoveredViewError("SOURCE_STALE")
        with self._verified_blob(row["blob_sha256"], _TEXT_LIMIT) as reader:
            try:
                with _owned_io("VIEW_UNAVAILABLE"):
                    result = reader.read().decode("utf-8-sig")
            except UnicodeDecodeError:
                raise RecoveredViewError("INVALID_RECORD") from None
            if "\x00" in result:
                raise RecoveredViewError("INVALID_RECORD")
            return result

    def notes(self, exam: str) -> list[dict[str, Any]]:
        """Keep authored text; do not label recovered citations as current or actionable."""
        if not _label(exam, 124) or not EXAM.fullmatch(exam):
            raise RecoveredViewError("UNKNOWN_RECORD")
        rows = self._query(
            "SELECT s.section,s.revision,s.title,s.body FROM consolidated_note_sections s "
            "JOIN exams e ON e.id=s.exam_row_id JOIN exam_scope_confirmations p "
            "ON p.exam_row_id=e.id AND p.draft_id=s.draft_id AND p.gate_id=s.gate_id "
            "WHERE e.exam_id=? AND s.revision=(SELECT MAX(n.revision) FROM consolidated_note_sections n "
            "WHERE n.exam_row_id=e.id AND n.section=s.section) ORDER BY s.section LIMIT 24", (exam,),
        )
        return [{**dict(row), "evidence_status": "HISTORICAL", "citation": None} for row in rows]

    def wrong_answers(self, exam: str) -> list[dict[str, Any]]:
        """Read completed recorded mistakes only, without login digests or answer keys."""
        if not _label(exam, 124) or not EXAM.fullmatch(exam):
            raise RecoveredViewError("UNKNOWN_RECORD")
        rows = self._query(
            "SELECT a.attempt_id,a.outcome,a.selected_choice,d.revision,x.results_json,"
            "substr(p.question_json,1,1)='[' AS is_mock FROM practice_attempts a "
            "JOIN practice_sets p ON p.id=a.set_id JOIN exam_scope_drafts d ON d.id=p.draft_id "
            "JOIN exams e ON e.id=d.exam_row_id JOIN exam_scope_confirmations c "
            "ON c.draft_id=d.id AND c.exam_row_id=e.id AND c.gate_id=p.gate_id "
            "LEFT JOIN practice_question_results x ON x.attempt_id=a.attempt_id "
            "WHERE e.exam_id=? AND a.submitted_at IS NOT NULL AND a.outcome='WRONG' "
            "ORDER BY a.submitted_at DESC,a.attempt_id DESC LIMIT 50", (exam,),
        )
        try:
            return [{"attempt_id": row["attempt_id"], "revision": row["revision"], "question_id": result.question_id,
                     "selected_choice": result.selected_choice, "outcome": "WRONG", "evidence_status": "HISTORICAL"}
                    for row in rows for result in PracticeStore._stored_results(row) if result.outcome is Outcome.WRONG]
        except (PracticeRefused, ValueError, TypeError):
            raise RecoveredViewError("INVALID_RECORD") from None

    def _close(self) -> None:
        self._closed = True
        if self._stream is not None:
            self._stream.close()


def _prepare_view(resources: ExitStack, selected: Path, selected_identity: tuple[int, int],
                  scratch_parent: Path, cancelled: Callable[[], bool]) -> RecoveredView:
    root = v1._resolve(selected, "INVALID_LIBRARY")
    with _owned_io("VIEW_UNAVAILABLE"):
        if not scratch_parent.is_absolute():
            raise RecoveredViewError("VIEW_UNAVAILABLE")
        system_tmp = v1._resolve(scratch_parent, "VIEW_UNAVAILABLE")
        scratch_info = scratch_parent.lstat()
        if (system_tmp != scratch_parent or not stat.S_ISDIR(scratch_info.st_mode)
                or scratch_info.st_uid != os.geteuid() or stat.S_IMODE(scratch_info.st_mode) & 0o077
                or any(system_tmp.iterdir())):
            raise RecoveredViewError("VIEW_UNAVAILABLE")
    v1._outside(system_tmp, root)
    v1._check(cancelled)
    original_fd = resources.enter_context(v1._directory(root))
    info = os.fstat(original_fd)
    if (info.st_dev, info.st_ino) != selected_identity:
        raise RecoveredViewError("SELECTION_CHANGED")
    _identity(selected, original_fd)
    _inactive(original_fd)
    with _owned_io("VIEW_UNAVAILABLE"):
        folder = resources.enter_context(tempfile.TemporaryDirectory(prefix="syllva-offline-view-", dir=system_tmp))
        scratch = Path(folder)
        # Lock only the copy we open with SQLite; never the selected or normal library.
        resources.enter_context(DatabaseLock(scratch / "db.lock"))
    copied = scratch / "state.sqlite3"
    with _file(original_fd, "state.sqlite3") as (src, original):
        if not 0 < original.st_size <= fmt.MAX_DB:
            raise RecoveredViewError("BACKUP_LIMIT")
        with _owned_io("VIEW_UNAVAILABLE"), copied.open("xb") as snapshot:
            _copy_to_scratch(src, snapshot, original.st_size, cancelled, source_error="INVALID_LIBRARY")
    _inactive(original_fd)
    _identity(selected, original_fd)
    try:
        database = resources.enter_context(closing(sqlite3.connect(copied.as_uri() + "?mode=ro&immutable=1", uri=True)))
    except sqlite3.Error as exc:
        code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xff
        if code in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL}:
            raise RecoveredViewError("VIEW_UNAVAILABLE") from None
        raise
    inventory = v1._portable_inventory(database, original.st_size, cancelled)
    database.row_factory = sqlite3.Row
    tree = resources.enter_context(v1._directory("blobs", original_fd))
    for key, size in inventory.items():
        v1._check(cancelled)
        with v1._blob(tree, key, size):
            pass  # presence and per-asset size before claiming an available view
    view = RecoveredView(selected, original_fd, tree, database, original, inventory, scratch, cancelled)
    resources.callback(view._close)
    view._check()
    return view


@contextmanager
def open_recovered_view(selected: Path, *, selected_identity: tuple[int, int], scratch_parent: Path,
                        cancelled: Callable[[], bool] = lambda: False) -> Iterator[RecoveredView]:
    """Read an inactive recovery after the ordinary Core stops.

    scratch_parent is an owned local temp root created by the Core coordinator,
    never part of a user selection, environment override, URL or renderer request.
    """
    if sys.platform not in ("darwin", "linux"):
        raise RecoveredViewError("UNSUPPORTED_FILESYSTEM")
    if not selected.is_absolute() or ".." in selected.parts:
        raise RecoveredViewError("INVALID_LIBRARY")
    if not _VIEW_SLOT.acquire(blocking=False):
        raise RecoveredViewError("VIEW_BUSY")
    resources = ExitStack()
    returned = False
    try:
        try:
            view = _prepare_view(resources, selected, selected_identity, scratch_parent, cancelled)
        except v1.BackupError as exc:
            raise RecoveredViewError(exc.code) from None
        except DatabaseLocked:
            raise RecoveredViewError("VIEW_LOCKED") from None
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError):
            if cancelled():
                raise RecoveredViewError("CANCELLED") from None
            raise RecoveredViewError("INVALID_LIBRARY") from None
        yield view
        returned = True
    finally:
        try:
            _cleanup(resources, report=returned)
        finally:
            _VIEW_SLOT.release()
