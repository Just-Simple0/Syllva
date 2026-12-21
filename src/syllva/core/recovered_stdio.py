"""Private macOS reader on inherited pipes only. No UI server or normal startup."""

from __future__ import annotations

import base64
import io
import json
import queue
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from syllva.core.recovered_handoff import _ticket, _u64, selected_path
from syllva.core.recovered_view import (
    RecoveredStamp,
    RecoveredView,
    RecoveredViewError,
    open_recovered_view,
)
from syllva.core.secret import Secret

if TYPE_CHECKING:
    from syllva.core.stdio import Channel

# Never send an unbounded response or a partial verified document as success.
_PDF_BYTES = 64 << 20
_TEXT_BYTES = 8 << 20
_CHUNK = 24 << 10
_FIELDS = {"v", "t", "platform", "ticket", "auth", "folder", "dev", "ino", "lock", "db", "blobs", "scratch"}
_BASE = {"v", "t", "auth", "seq", "op"}


def _secret(raw: object) -> bytes | None:
    if not isinstance(raw, str) or len(raw) != 43 or not raw.isascii():
        return None
    try:
        decoded = base64.b64decode(raw + "=", altchars=b"-_", validate=True)
    except ValueError:
        return None
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode().rstrip("=") != raw:
        return None
    return decoded


def _stamp(raw: object) -> tuple[int, int, int, int, int] | None:
    if (not isinstance(raw, list) or len(raw) != 5 or not all(_u64(i) for i in raw[:3])
            or not all(type(i) is int and -(2**63) <= i < 2**63 for i in raw[3:])):
        return None
    return raw[0], raw[1], raw[2], raw[3], raw[4]


@dataclass(frozen=True)
class _Hello:
    auth: Secret
    ticket: str
    folder: Path
    identity: tuple[int, int]
    stamp: RecoveredStamp
    scratch: Path


def _hello(item: dict[str, Any]) -> _Hello | None:
    if (sys.platform != "darwin" or set(item) != _FIELDS or item["platform"] != "darwin"
            or item["t"] != "view.hello" or type(item["v"]) is not int or item["v"] != 1):
        return None
    secret = _secret(item["auth"])
    folder, scratch = selected_path(item["folder"]), selected_path(item["scratch"])
    lock, db, blobs = _stamp(item["lock"]), _stamp(item["db"]), item["blobs"]
    if (secret is None or folder is None or scratch is None or lock is None or db is None
            or not _ticket(item["ticket"]) or not _u64(item["dev"]) or not _u64(item["ino"])
            or not isinstance(blobs, list) or len(blobs) != 2 or not all(_u64(i) for i in blobs)):
        return None
    return _Hello(Secret(secret), item["ticket"], folder, (item["dev"], item["ino"]),
                  RecoveredStamp(lock, db, (blobs[0], blobs[1])), scratch)


class _Inbox:
    """EOF and authenticated heartbeat handled even while snapshot/asset I/O runs."""

    def __init__(self, channel: Channel, auth: Secret, *, timeout: float) -> None:
        self._channel, self._auth, self._timeout = channel, auth, timeout
        self._in: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self._lock = threading.Lock()
        self._last = time.monotonic()
        self._closed = threading.Event()
        self.exit = 5

    def cancelled(self) -> bool:
        if self._closed.is_set():
            return True
        with self._lock:
            return time.monotonic() - self._last >= self._timeout

    def take(self) -> dict[str, Any] | None:
        while not self.cancelled():
            try:
                item = self._in.get(timeout=.05)
            except queue.Empty:
                continue
            return None if self.cancelled() else item
        return None

    def read(self) -> None:
        from syllva.core.stdio import ProtocolViolation

        control = {"v", "t", "auth"}
        seq = 0
        try:
            while not self.cancelled():
                item = self._channel.read()
                if item is None:
                    return
                auth = _secret(item.get("auth"))
                if (type(item.get("v")) is not int or item["v"] != 1 or auth is None or not self._auth.matches(auth)):
                    break
                kind = item["t"]
                if kind == "view.ping" and set(item) == control:
                    with self._lock:
                        current = time.monotonic()
                        if current - self._last < self._timeout:
                            self._last = current
                    continue
                if kind == "view.close" and set(item) == control:
                    self.exit = 0  # published only after context cleanup
                    return
                if kind != "view.read" or not _u64(item.get("seq")) or item["seq"] != seq + 1:
                    break
                seq += 1
                self._in.put_nowait(item)
            if not self.cancelled():
                self.exit = 2
        except (OSError, ProtocolViolation, queue.Full):
            self.exit = 2
        finally:
            self._closed.set()


def _send_data(channel: Channel, inbox: _Inbox, seq: int, source: BinaryIO, kind: str, size: int,
               *, status: str = "") -> None:
    if not 0 <= size <= (_PDF_BYTES if kind == "pdf" else _TEXT_BYTES):
        raise RecoveredViewError("BACKUP_LIMIT")
    channel.send({"t": "view.body", "seq": seq, "format": kind, "size": size, "status": status})
    offset = 0
    while offset < size and not inbox.cancelled():
        chunk = source.read(min(size - offset, _CHUNK))
        if not chunk:
            raise RecoveredViewError("VIEW_UNAVAILABLE")
        channel.send({"t": "view.chunk", "seq": seq, "offset": offset, "data": base64.b64encode(chunk).decode()})
        offset += len(chunk)


def _operation(channel: Channel, inbox: _Inbox, view: RecoveredView, item: dict[str, Any]) -> None:
    seq, op = item["seq"], item.get("op")
    if op in ("catalog", "exams") and set(item) == _BASE | {"after"} and isinstance(item["after"], str):
        body: Any = view.catalog(item["after"]) if op == "catalog" else view.exams(item["after"])
    elif op == "history" and set(item) == _BASE | {"exam"} and isinstance(item["exam"], str):
        body = {"notes": view.notes(item["exam"]), "mistakes": view.wrong_answers(item["exam"])}
    elif op in ("pdf", "transcript") and set(item) == _BASE | {"record", "revision"} and isinstance(item["record"], str):
        if op == "pdf":
            with view.pdf(item["record"], item["revision"], max_bytes=_PDF_BYTES) as pdf:
                size = pdf.stream.seek(0, io.SEEK_END)
                pdf.stream.seek(0)
                _send_data(channel, inbox, seq, pdf.stream, op, size, status=pdf.source_status)
            return
        data = view.transcript(item["record"], item["revision"]).encode()
        _send_data(channel, inbox, seq, io.BytesIO(data), op, len(data))
        return
    else:
        raise RecoveredViewError("BAD_REQUEST")
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    _send_data(channel, inbox, seq, io.BytesIO(data), "json", len(data))


def run_recovered_stdio(channel: Channel, item: dict[str, Any], *, timeout: float) -> int:
    """This child gets only private viewer inputs, before layout/logs/Keychain setup."""
    from syllva.core.stdio import ShellGone

    hello = _hello(item)
    if hello is None:
        return 2
    inbox = _Inbox(channel, hello.auth, timeout=timeout)
    threading.Thread(target=inbox.read, name="view-inherited-pipe", daemon=True).start()
    started = False
    try:
        with open_recovered_view(hello.folder, selected_identity=hello.identity, expected=hello.stamp,
                                 scratch_parent=hello.scratch, cancelled=inbox.cancelled) as view:
            if inbox.cancelled():
                return inbox.exit
            channel.send({"t": "view.ready", "ticket": hello.ticket})
            started = True
            while (request := inbox.take()) is not None:
                try:
                    _operation(channel, inbox, view, request)
                    if not inbox.cancelled():
                        channel.send({"t": "view.done", "seq": request["seq"]})
                except RecoveredViewError as exc:
                    if not inbox.cancelled():
                        channel.send({"t": "view.error", "seq": request["seq"], "code": exc.code})
        return inbox.exit
    except RecoveredViewError as exc:
        if inbox.cancelled():
            return inbox.exit
        if not started:
            channel.send({"t": "view.refused", "ticket": hello.ticket, "code": exc.code})
        return 2
    except ShellGone:
        return 5
