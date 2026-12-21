"""Admission/drain contract on the ordinary Core; no UI routes are added."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

from syllva.core.recovered_view import RecoveredStamp, RecoveredViewError, preflight_recovered_view

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

REQUESTS = frozenset({"view.check", "view.end"})
_TICKET = re.compile(r"[0-9a-f]{32}")
_LIFETIME_S = 180


def _ticket(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _TICKET.fullmatch(value) is not None


def _u64(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**64


def selected_path(value: object) -> Path | None:
    if not isinstance(value, str) or not 0 < len(value) <= 4096 or "\x00" in value:
        return None
    path = Path(value)
    return path if path.is_absolute() and path.name and ".." not in path.parts else None


class Admission:
    """Count complete ordinary UI requests, including streaming and threadpool work.

    Freezing and request entry share the same lock. A declined handoff restores
    admission immediately; an accepted one never starts another request.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._frozen = False

    def freeze_if_idle(self) -> bool:
        with self._lock:
            if self._frozen or self._active:
                return False
            self._frozen = True
            return True

    def resume(self) -> None:
        with self._lock:
            self._frozen = False

    def wrap(self, app: ASGIApp) -> ASGIApp:
        async def admission(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            with self._lock:
                allowed = not self._frozen
                if allowed:
                    self._active += 1
            if not allowed:
                from starlette.responses import JSONResponse

                response = JSONResponse({"error": "VIEW_TRANSITION"}, status_code=503,
                                        headers={"Cache-Control": "no-store"})
                await response(scope, receive, send)
                return
            try:
                await app(scope, receive, send)
            finally:
                with self._lock:
                    self._active -= 1

        return admission


@dataclass(frozen=True)
class _Checked:
    ticket: str
    identity: tuple[int, int]
    stamp: RecoveredStamp
    until: float


class ViewerHandoff:
    """Owned by the normal stdio loop: one expiring, single-use preflight."""

    def __init__(self, active_root: Path, admission: Admission, *, busy: Callable[[], bool],
                 park_worker: Callable[[], bool], normal_lock: Callable[[], tuple[int, int]],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._root, self._admission = active_root, admission
        self._busy, self._park_worker, self._clock, self._normal_lock = busy, park_worker, clock, normal_lock
        self._checked: _Checked | None = None
        self.releasing: str | None = None

    def handle(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """None means the normal Core must close; it has not yet sent a release reply."""
        if self._checked is not None and self._clock() >= self._checked.until:
            self._checked = None
        raw_ticket = item.get("ticket")
        ticket = raw_ticket if _ticket(raw_ticket) else ""

        def refuse(code: str) -> dict[str, str]:
            return {"t": "view.refused", "ticket": ticket, "code": code}

        if type(item.get("v")) is not int or item["v"] != 1 or not ticket:
            return refuse("BAD_REQUEST")
        if item.get("t") == "view.check":
            self._checked = None
            if set(item) != {"v", "t", "ticket", "folder", "dev", "ino"}:
                return refuse("BAD_REQUEST")
            root = selected_path(item["folder"])
            if root is None or not _u64(item["dev"]) or not _u64(item["ino"]):
                return refuse("INVALID_LIBRARY")
            if self._busy():
                return refuse("VIEW_BUSY")
            identity = item["dev"], item["ino"]
            try:
                stamp = preflight_recovered_view(root, selected_identity=identity, active_root=self._root)
                normal_lock = self._normal_lock()
            except RecoveredViewError as exc:
                return refuse(exc.code)
            except OSError:
                return refuse("VIEW_UNAVAILABLE")
            self._checked = _Checked(ticket, identity, stamp, self._clock() + _LIFETIME_S)
            return {"t": "view.checked", "ticket": ticket, "lock": stamp.lock, "db": stamp.database,
                    "blobs": stamp.blobs, "normal_lock": normal_lock}
        if item.get("t") != "view.end" or set(item) != {"v", "t", "ticket", "folder"}:
            return refuse("BAD_REQUEST")
        root = selected_path(item["folder"])
        if root is None:
            return refuse("INVALID_LIBRARY")
        checked, self._checked = self._checked, None
        if checked is None or ticket != checked.ticket:
            return refuse("CHECK_EXPIRED")
        if not self._admission.freeze_if_idle():
            return refuse("VIEW_BUSY")
        try:
            if self._busy():
                return refuse("VIEW_BUSY")
            try:
                stamp = preflight_recovered_view(root, selected_identity=checked.identity, active_root=self._root)
            except RecoveredViewError as exc:
                return refuse(exc.code)
            if stamp != checked.stamp:
                return refuse("SELECTION_CHANGED")
            # Last step: periodic intake can race even with HTTP stopped.
            # Only park it if no work or queued wake is already in progress.
            if not self._park_worker():
                return refuse("VIEW_BUSY")
            self.releasing = ticket
            return None
        finally:
            if self.releasing is None:
                self._admission.resume()
