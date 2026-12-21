"""A single native library export. No renderer, HTTP route, agent or public CLI."""
from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from syllva.state.v2.database import Database
from syllva.state.v2.portable_backup import BackupError, export_backup

_ID = re.compile(r"[0-9a-f]{32}")
_FAILURES = frozenset({
    "NO_SPACE", "INCOMPLETE_LIBRARY", "NONPORTABLE_METADATA", "TARGET_EXISTS", "TARGET_CHANGED",
    "INVALID_TARGET", "BACKUP_FAILED", "UNSUPPORTED_LIBRARY", "LIBRARY_BUSY", "LIBRARY_NOT_OPEN",
    "UNSUPPORTED_FILESYSTEM", "INVALID_OUTPUT", "BACKUP_LIMIT",
})
_PUBLISHED = frozenset({"PUBLISHED_TARGET_CHANGED", "PUBLISHED_SYNC_UNCONFIRMED", "PUBLISHED_CLEANUP_INCOMPLETE"})


class NativeBackup:
    """All retained state is bounded, in memory, and free of paths or personal content."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._stop = False
        self._id = ""
        self._state = "IDLE"
        self._code = ""
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

    def _reply(self) -> dict[str, Any]:
        return {"t": "backup.state", "job": self._id, "state": self._state, "code": self._code}

    def handle(self, item: dict[str, Any]) -> dict[str, Any]:
        raw_key = item.get("job")
        key = raw_key if isinstance(raw_key, str) and _ID.fullmatch(raw_key) is not None else ""

        def refused(code: str) -> dict[str, str]:
            return {"t": "backup.refused", "code": code, "job": key}

        kind = item.get("t")
        if type(item.get("v")) is not int or item["v"] != 1 or not key:
            return refused("BAD_REQUEST")
        with self._lock:
            if self._stop:
                return refused("STOPPING")
            if kind in ("backup.status", "backup.cancel"):
                if set(item) != {"v", "t", "job"}:
                    return refused("BAD_REQUEST")
                if self._id != key:
                    return refused("UNKNOWN_JOB")
                if kind == "backup.cancel" and self._state == "RUNNING":
                    self._cancel.set()  # A request, not a terminal result; publication might already have won.
                return self._reply()
            if kind != "backup.start" or set(item) != {"v", "t", "job", "destination", "parent_dev", "parent_ino"}:
                return refused("BAD_REQUEST")
            raw = item["destination"]
            identity = (item["parent_dev"], item["parent_ino"])
            if (not isinstance(raw, str) or not 0 < len(raw) <= 4096 or "\x00" in raw or
                    not all(type(n) is int and 0 <= n < 2**64 for n in identity)):
                return refused("BAD_REQUEST")
            path = Path(raw)
            if not path.is_absolute() or ".." in path.parts or path.suffix.lower() != ".syllvabackup":
                return refused("INVALID_TARGET")
            if self._state == "RUNNING":
                return refused("BUSY")
            if self._id == key:
                return refused("DUPLICATE_JOB")
            self._id = key
            self._state, self._code = "RUNNING", ""
            self._cancel = threading.Event()
            thread = threading.Thread(target=self._run, args=(path, identity, self._cancel), name="library-backup", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                self._state, self._code = "FAILED", "BACKUP_FAILED"
            else:
                self._thread = thread
            return self._reply()

    def _run(self, path: Path, identity: tuple[int, int], cancel: threading.Event) -> None:
        try:
            export_backup(self._db, path, cancelled=cancel.is_set, expected_parent=identity)
            state, code = "SAVED", ""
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

    def close(self) -> None:
        with self._lock:
            self._stop = True
            self._cancel.set()
            thread = self._thread
        if thread is not None:
            thread.join()  # do not release the live writer/DB underneath an export
