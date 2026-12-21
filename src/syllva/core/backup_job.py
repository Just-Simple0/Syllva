"""One native library backup or restore worker. No renderer, HTTP, agent or public CLI."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from syllva.state.v2.database import Database
from syllva.state.v2.portable_backup import BackupError, export_backup
from syllva.state.v2.portable_restore import SourceIdentity, restore_backup

_ID = re.compile(r"[0-9a-f]{32}")
_FIELDS = {"v", "t", "job", "destination", "parent_dev", "parent_ino"}
_FAILURES = frozenset({
    "NO_SPACE", "INCOMPLETE_LIBRARY", "NONPORTABLE_METADATA", "TARGET_EXISTS", "TARGET_CHANGED",
    "INVALID_TARGET", "BACKUP_FAILED", "UNSUPPORTED_LIBRARY", "LIBRARY_BUSY", "LIBRARY_NOT_OPEN",
    "UNSUPPORTED_FILESYSTEM", "INVALID_OUTPUT", "BACKUP_LIMIT", "INVALID_BACKUP", "UNSUPPORTED_BACKUP",
    "BACKUP_CHANGED", "RESTORE_VERIFICATION_FAILED", "RESTORE_FAILED", "STAGING_CLEANUP_INCOMPLETE",
})
_PUBLISHED = frozenset({"PUBLISHED_TARGET_CHANGED", "PUBLISHED_SYNC_UNCONFIRMED", "PUBLISHED_CLEANUP_INCOMPLETE"})
REQUESTS = frozenset(f"{operation}.{verb}" for operation in ("backup", "restore") for verb in ("start", "status", "cancel"))


def _uint(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**64


def _path(raw: object) -> Path | None:
    if not isinstance(raw, str) or not 0 < len(raw) <= 4096 or "\x00" in raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() and ".." not in path.parts and path.name else None


@dataclass(frozen=True)
class Selection:
    destination: Path
    parent_identity: tuple[int, int]
    source: Path | None = None
    source_identity: SourceIdentity | None = None


def _selection(item: dict[str, Any], operation: str) -> Selection:
    fields = _FIELDS if operation == "backup" else _FIELDS | {"source", "source_identity"}
    if set(item) != fields or not _uint(item["parent_dev"]) or not _uint(item["parent_ino"]):
        raise BackupError("BAD_REQUEST")
    destination = _path(item["destination"])
    parent = (item["parent_dev"], item["parent_ino"])
    if destination is None or (operation == "backup" and destination.suffix.lower() != ".syllvabackup"):
        raise BackupError("INVALID_TARGET")
    if operation == "backup":
        return Selection(destination, parent)
    source, stamp = _path(item["source"]), item["source_identity"]
    if source is None or source.suffix.lower() != ".syllvabackup":
        raise BackupError("INVALID_BACKUP")
    if (not isinstance(stamp, list) or len(stamp) != 5 or not all(_uint(n) for n in stamp[:3])
            or not all(type(n) is int and -(2**63) <= n < 2**63 for n in stamp[3:])):
        raise BackupError("BAD_REQUEST")
    return Selection(destination, parent, source, (stamp[0], stamp[1], stamp[2], stamp[3], stamp[4]))


class NativeBackup:
    """Only the running worker sees paths; one in-memory job/result for both operations."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._stop = False
        self._operation = ""
        self._id = ""
        self._state = "IDLE"
        self._code = ""
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

    def _reply(self) -> dict[str, Any]:
        return {"t": f"{self._operation}.state", "job": self._id, "state": self._state, "code": self._code}

    def handle(self, item: dict[str, Any]) -> dict[str, Any]:
        raw_key = item.get("job")
        key = raw_key if isinstance(raw_key, str) and _ID.fullmatch(raw_key) is not None else ""
        kind = item.get("t")
        operation, _, verb = kind.partition(".") if isinstance(kind, str) and kind in REQUESTS else ("backup", "", "")

        def refused(code: str) -> dict[str, str]:
            return {"t": f"{operation}.refused", "code": code, "job": key}

        if type(item.get("v")) is not int or item["v"] != 1 or not key or not verb:
            return refused("BAD_REQUEST")
        with self._lock:
            if self._stop:
                return refused("STOPPING")
            if verb != "start":
                if set(item) != {"v", "t", "job"}:
                    return refused("BAD_REQUEST")
                if (self._operation, self._id) != (operation, key):
                    return refused("UNKNOWN_JOB")
                if verb == "cancel" and self._state == "RUNNING":
                    self._cancel.set()  # Only the completion reply determines whether publication won.
                return self._reply()
            try:
                selection = _selection(item, operation)
            except BackupError as exc:
                return refused(exc.code)
            if self._state == "RUNNING":
                return refused("BUSY")
            if self._id == key:
                return refused("DUPLICATE_JOB")
            self._operation, self._id = operation, key
            self._state, self._code = "RUNNING", ""
            self._cancel = threading.Event()
            thread = threading.Thread(target=self._run, args=(operation, selection, self._cancel),
                                      name="portable-library", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                self._state, self._code = "FAILED", "BACKUP_FAILED" if operation == "backup" else "RESTORE_FAILED"
            else:
                self._thread = thread
            return self._reply()

    def _run(self, operation: str, selected: Selection, cancel: threading.Event) -> None:
        try:
            if operation == "backup":
                export_backup(self._db, selected.destination, cancelled=cancel.is_set, expected_parent=selected.parent_identity)
                state, code = "SAVED", ""
            else:
                restore_backup(self._db.layout, selected.source, selected.destination, cancelled=cancel.is_set,
                               expected_source=selected.source_identity, expected_parent=selected.parent_identity)
                state, code = "RESTORED", ""
        except BackupError as exc:
            if exc.code == "CANCELLED":
                state, code = "CANCELLED", ""
            elif exc.code in _PUBLISHED:
                state, code = "UNCERTAIN", exc.code
            elif exc.code in _FAILURES:
                state, code = "FAILED", exc.code
            else:
                state, code = "UNCERTAIN", "OUTCOME_UNKNOWN"
        except BaseException:  # noqa: BLE001 - no path/traceback; publication may already have happened
            state, code = "UNCERTAIN", "OUTCOME_UNKNOWN"
        with self._lock:
            self._state, self._code = state, code

    @property
    def running(self) -> bool:
        with self._lock:
            return self._state == "RUNNING"

    def close(self) -> None:
        with self._lock:
            self._stop = True
            self._cancel.set()
            thread = self._thread
        if thread is not None:
            thread.join()  # do not release the live writer/DB underneath an export
