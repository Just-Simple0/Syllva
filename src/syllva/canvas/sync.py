"""The Canvas sync: collect each linked course and record it fail-closed (R3 plan §6.2, §6.3).

Order per run: commit RUNNING barriers for all linked courses → read the token (keychain) → the principal check (``users/self`` must still be
the connected user) → collect → **only if the
collection is COMPLETE**, one transaction writes ``canvas_items`` and the Canvas activities
and finishes the row. INCOMPLETE/FAILED finish the row and write nothing else. A row still
``RUNNING`` at start-up is ``FAILED(INTERRUPTED)``.

The sync writes as ``CANVAS_COLLECTOR`` (ownership.ACTOR_TABLES/ACTOR_COLUMNS): Canvas-origin
activities' ``title/due_at/canvas_updated_at/updated_at`` only — never ``submission_status``,
never a delete. Canvas UTC timestamps for due dates are stored in local time.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import UTC, datetime, tzinfo
from typing import Any, Protocol

from syllva.canvas import http
from syllva.canvas.archive import CanvasArchive
from syllva.canvas.attachments import references
from syllva.canvas.calendar import project
from syllva.canvas.collect import KINDS, Fetch, Incomplete, collect_course
from syllva.canvas.credential import CanvasToken, CredentialError
from syllva.canvas.http import CanvasCheckError, CanvasResponse
from syllva.canvas.inbox import read_inbox
from syllva.canvas.inbox_state import InboxState
from syllva.core.logging import log_event
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter

MAX_BRIEFING_ITEMS = 30
_BRIEFING_FIELDS = ("title", "module_name", "week", "item_type", "canvas_updated_at", "attachment_json", "linked_assignment_id")
MAX_ACTIVITY_SEQUENCE = 99
_CODE = re.compile(r"[A-Z][A-Z0-9]*")
_SAME_COURSE_BINDING = (
    "a.canvas_course_id = k.canvas_course_id AND a.link_generation = k.generation "
    "AND a.profile_generation = p.generation"
)
_COMPLETE_BINDING = (
    "EXISTS (SELECT 1 FROM canvas_collections a WHERE " + _SAME_COURSE_BINDING + " AND a.status = 'COMPLETE')"
)

COLLECTOR = Actor.CANVAS_COLLECTOR


class Credentials(Protocol):
    def token(self) -> CanvasToken: ...


OpenFetch = Callable[[str, str], AbstractContextManager[Fetch]]
Verify = Callable[[str, str], Mapping[str, str]]


@contextmanager
def live_fetch(origin: str, token: str) -> Iterator[Fetch]:
    """One pinned connection per course (bounded by ``http.OBSERVATION_MAX_REQUESTS``)."""

    with http.open_canvas_connection(origin) as connection:
        yield lambda url, deadline: connection.observe(url, token, deadline=deadline)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _log_inbox_failure(code: str) -> None:
    # File diagnostics are best-effort, not part of the optional Inbox state.
    with suppress(OSError):
        log_event(code)


class CanvasSync:
    def __init__(self, writer: StateWriter, credentials: Credentials, *, verify: Verify,
                 open_fetch: OpenFetch = live_fetch, now: Callable[[], str] = _now, tz: tzinfo | None = None,
                 monotonic: Callable[[], float] = time.monotonic, archive: CanvasArchive | None = None,
                 open_inbox: OpenFetch | None = None) -> None:
        self._writer = writer
        self._credentials = credentials
        self._verify = verify
        self._open_fetch = open_fetch
        self._now = now
        self._tz = tz
        self._monotonic = monotonic
        self._archive = archive
        self._open_inbox = open_inbox
        self._inbox = InboxState(writer)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    # -- life cycle ----------------------------------------------------------------------------

    def recover(self) -> int:
        """Start-up: a run still RUNNING was interrupted (the Core stopped mid-collection)."""

        count = 0
        with self._writer.transaction():
            for row in self._writer.query("SELECT id FROM canvas_collections WHERE status = 'RUNNING'"):
                self._finish(int(row["id"]), "FAILED", "INTERRUPTED")
                count += 1
        inbox_count = self._inbox.recover() if self._open_inbox is not None else 0
        if count or inbox_count:
            log_event("CANVAS_SYNC_INTERRUPTED", runs=count, inbox=inbox_count)
        return count

    def start(self, *, automatic: bool = False, expected_generation: str | None = None,
              inbox_only: bool = False, retry_attempt_ids: tuple[int, ...] | None = None,
              retry_inbox: bool = False) -> bool:
        """Run in the background; False when a run is already going."""

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = threading.Thread(
                target=self._background, args=(automatic, expected_generation, inbox_only, retry_attempt_ids, retry_inbox), name="canvas-sync", daemon=True,
            )
            self._thread.start()
            return True

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def due_for_auto(self) -> bool:
        """Opening the app catches up established course baselines or account Inbox."""

        if self._open_inbox is not None:
            return self._writer.query_one("SELECT 1 FROM canvas_profile WHERE id = 1 AND token_state = 'SET'") is not None
        return bool(self._writer.query(
            "SELECT 1 FROM canvas_courses k JOIN canvas_profile p "
            "ON p.id = 1 AND p.token_state = 'SET' WHERE " + _COMPLETE_BINDING + " LIMIT 1"))

    def _background(self, automatic: bool, expected_generation: str | None, inbox_only: bool,
                    retry_attempt_ids: tuple[int, ...] | None, retry_inbox: bool) -> None:
        try:
            self.run(automatic=automatic, expected_generation=expected_generation, inbox_only=inbox_only,
                     retry_attempt_ids=retry_attempt_ids, retry_inbox=retry_inbox)
        except Exception as exc:  # noqa: BLE001 - a fixed code; the run's rows already say what happened
            log_event("CANVAS_SYNC_CRASHED", error=type(exc).__name__)

    def _connection_generation(self) -> str | None:
        current = self._writer.query_one("SELECT generation FROM canvas_profile WHERE id = 1 AND token_state = 'SET'")
        return str(current["generation"]) if current is not None else None

    def status(self) -> dict[str, Any]:
        generation = self._connection_generation()
        running = self.running
        courses = []
        for row in self._writer.query(
                "SELECT k.canvas_course_id, k.name, c.course_key, "
                "a.id AS attempt_id, a.status, a.reason, a.started_at, a.finished_at, a.items, "
                "b.briefing_json, b.archive_expected, (b.id IS NOT NULL) AS auto_eligible, "
                # The mirror survives a relink. Count only when this binding's latest
                # attempt committed it; a retained older briefing is not current proof.
                # Expose confirmed entries only; absence is not an all-clear.
                "CASE WHEN a.id = b.id THEN (SELECT nullif(count(*), 0) FROM canvas_items i "
                "WHERE i.canvas_profile_id = p.profile_id AND i.canvas_course_id = k.canvas_course_id "
                "AND i.kind = 'MODULE_ITEM' AND i.active = 1 AND i.item_type = 'ExternalTool') "
                "END AS external_tool_count, "
                "d.id AS archive_change_id, d.finished_at AS archive_change_checked, "
                "(SELECT count(*) FROM canvas_files WHERE collection_id = b.id) AS archive_checked, "
                "(SELECT count(*) FROM canvas_files WHERE collection_id = b.id AND status IN ('STORED','UNCHANGED')) AS archive_saved, "
                "(SELECT count(*) FROM canvas_files WHERE collection_id = b.id AND status = 'SKIPPED') AS archive_skipped, "
                "(SELECT count(*) FROM canvas_files WHERE collection_id = b.id AND status = 'FAILED') AS archive_failed, "
                "(SELECT briefing_json FROM canvas_collections "
                "WHERE canvas_course_id = k.canvas_course_id AND link_generation = k.generation "
                "AND profile_generation = p.generation AND status = 'COMPLETE' AND id < b.id "
                "AND json_extract(b.briefing_json, '$.count') = 0 AND json_extract(briefing_json, '$.count') > 0 "
                "ORDER BY id DESC LIMIT 1) AS previous_changes_json FROM canvas_courses k "
                "JOIN courses c ON c.id = k.course_id "
                "JOIN canvas_profile p ON p.id = 1 AND p.token_state = 'SET' "
                "LEFT JOIN canvas_collections a ON a.id = (SELECT max(id) FROM canvas_collections "
                "WHERE canvas_course_id = k.canvas_course_id AND link_generation = k.generation "
                "AND profile_generation = p.generation) "
                "LEFT JOIN canvas_collections b ON b.id = (SELECT max(id) FROM canvas_collections "
                "WHERE canvas_course_id = k.canvas_course_id AND link_generation = k.generation "
                "AND profile_generation = p.generation AND status = 'COMPLETE') "
                "LEFT JOIN canvas_collections d ON d.id = (SELECT max(h.id) FROM canvas_collections h "
                "WHERE h.canvas_course_id = k.canvas_course_id AND h.link_generation = k.generation "
                "AND h.profile_generation = p.generation AND h.status = 'COMPLETE' AND EXISTS "
                "(SELECT 1 FROM canvas_files f WHERE f.collection_id = h.id AND f.change_kind IS NOT NULL)) "
                "ORDER BY k.canvas_course_id"):
            keys = ("attempt_id", "status", "reason", "started_at", "finished_at", "items")
            archive = None if row["archive_expected"] is None else {
                "total": row["archive_expected"], "checked": row["archive_checked"], "saved": row["archive_saved"],
                "skipped": row["archive_skipped"], "failed": row["archive_failed"],
            }
            archive_changes = None
            if row["archive_change_id"] is not None:
                changes = self._writer.query(
                    "SELECT display_name AS title, change_kind AS change FROM canvas_files "
                    "WHERE collection_id=? AND change_kind IS NOT NULL ORDER BY id", (row["archive_change_id"],),
                )
                archive_changes = {"checked_at": row["archive_change_checked"],
                                   "previous": row["archive_change_id"] != row["attempt_id"],
                                   "changes": [dict(item) for item in changes]}
            courses.append({"canvas_course_id": row["canvas_course_id"], "name": row["name"], "archive": archive,
                            "external_tool_count": row["external_tool_count"], "archive_changes": archive_changes,
                            "course_key": row["course_key"], "auto_eligible": bool(row["auto_eligible"]),
                            "last": {k: row[k] for k in keys} if row["attempt_id"] is not None else None,
                            "briefing": json.loads(row["briefing_json"]) if row["briefing_json"] else None,
                            "previous_changes": json.loads(row["previous_changes_json"]) if row["previous_changes_json"] else None})
        result: dict[str, Any] = {"running": running, "error": self._last_error, "courses": courses}
        if self._open_inbox is not None:
            inbox = self._inbox.status()
            if inbox is not None:
                result["inbox"] = inbox
        # Do not attach a new generation to outcomes read from an older connection.
        if generation is not None and generation == self._connection_generation():
            result["connection_generation"] = generation
        return result

    # -- one run -------------------------------------------------------------------------------

    def run(self, *, automatic: bool = False, expected_generation: str | None = None,
            inbox_only: bool = False, retry_attempt_ids: tuple[int, ...] | None = None,
            retry_inbox: bool = False) -> list[dict[str, Any]]:
        # Automatic work must never establish the first baseline of the current binding.
        # Apply the filter in the same transaction as the committed RUNNING barriers, so
        # a new link made between admission and the worker cannot join a background run.
        # The barriers close selected calendars before token or provider I/O.
        with self._writer.transaction():
            if expected_generation is not None and expected_generation != self._connection_generation():
                return []  # a reconnect retry belongs to its original connection, not its successor
            links = [] if inbox_only else [dict(r) for r in self._writer.query(
                "SELECT k.canvas_course_id, k.course_id, c.course_key, c.code, "
                "k.generation AS link_generation, p.generation AS profile_generation, "
                "p.profile_id, p.user_id, p.origin, p.file_hosts, "
                "last.id AS last_attempt_id, last.status AS last_status FROM canvas_courses k "
                "JOIN courses c ON c.id = k.course_id "
                "JOIN canvas_profile p ON p.id = 1 AND p.token_state = 'SET' "
                "LEFT JOIN canvas_collections last ON last.id = "
                "(SELECT max(a.id) FROM canvas_collections a WHERE " + _SAME_COURSE_BINDING + ") "
                "WHERE (? = 0 OR " + _COMPLETE_BINDING + ") ORDER BY k.canvas_course_id", (int(automatic),))]
            if retry_attempt_ids is not None:
                # A retry is specific to failed attempts, not all current or newly eligible links.
                attempts = set(retry_attempt_ids)
                links = [link for link in links if link["last_attempt_id"] in attempts
                         and link["last_status"] in ("FAILED", "INCOMPLETE")]
            scoped = inbox_only or retry_attempt_ids is not None
            include_inbox = self._open_inbox is not None and (not scoped or inbox_only or retry_inbox)
            barriers = [self._barrier(link) for link in links]
            profile = links[0] if links else None
            if profile is None and include_inbox:
                connected = self._writer.query_one(
                    "SELECT generation AS profile_generation, profile_id, user_id, origin "
                    "FROM canvas_profile WHERE id = 1 AND token_state = 'SET'")
                if connected is not None:
                    profile = dict(connected)
        self._last_error = None
        if profile is None:
            return []
        # Optional Inbox storage must not be part of the committed course
        # barriers or decide whether linked courses can be collected.
        inbox_started = include_inbox and self._start_inbox(profile, only_if_incomplete=scoped)
        if not links and not inbox_started:
            return []
        try:
            return self._collect(links, barriers, profile, inbox_started=inbox_started)
        finally:
            if inbox_started:
                # No-op after successful completion or credential replacement.
                # Covers early exits and course write failures alike.
                self._close_pending_inbox(profile)

    def _collect(self, links: list[dict[str, Any]], barriers: list[int],
                 profile: Mapping[str, Any], *, inbox_started: bool) -> list[dict[str, Any]]:
        try:
            token = self._credentials.token()
        except CredentialError as exc:
            self._last_error = exc.code
            return [self._finish_alone(row_id, "FAILED", exc.code, str(link["canvas_course_id"]))
                    for link, row_id in zip(links, barriers, strict=True)]
        # The lookup could race with credential replacement; never send a token
        # obtained from a newer connection to the captured connection's origin.
        origin = str(profile["origin"])
        principal: str | None
        if not self._same_profile(profile):
            principal = "CONNECTION_CHANGED"
        else:
            principal = self._principal(origin, token, str(profile["user_id"]))
        results = []
        for link, row_id in zip(links, barriers, strict=True):
            if principal is not None or not self._same_binding(link):
                results.append(self._finish_alone(row_id, "FAILED", principal or "CONNECTION_CHANGED",
                                                  str(link["canvas_course_id"])))
                continue
            results.append(self._course(link, row_id, origin, token))
        if inbox_started and principal is None:
            self._check_inbox(profile, origin, token)
        log_event("CANVAS_SYNC_DONE", courses=len(results),
                  complete=sum(1 for r in results if r["status"] == "COMPLETE"))
        return results

    def _start_inbox(self, profile: Mapping[str, Any], *, only_if_incomplete: bool = False) -> bool:
        if self._open_inbox is None:
            return False
        try:
            return (self._inbox.starting(profile, only_if_incomplete=True) if only_if_incomplete
                    else self._inbox.starting(profile))
        except Exception:  # noqa: BLE001 -- optional storage must not stop course collection
            _log_inbox_failure("CANVAS_INBOX_START_FAILED")
            return False

    def _close_pending_inbox(self, profile: Mapping[str, Any]) -> None:
        try:
            self._inbox.incomplete(profile)
        except Exception:  # noqa: BLE001 -- never mask course results or the original failure
            _log_inbox_failure("CANVAS_INBOX_CLOSE_FAILED")

    def _check_inbox(self, profile: Mapping[str, Any], origin: str, token: CanvasToken) -> None:
        if self._open_inbox is None or not self._same_profile(profile):
            return
        try:
            with self._open_inbox(origin, token.reveal_token()) as fetch:
                def guarded_fetch(url: str, deadline: float) -> CanvasResponse:
                    if not self._same_profile(profile):
                        raise Incomplete("CONNECTION_CHANGED")
                    return fetch(url, deadline)

                snapshot = read_inbox(guarded_fetch, origin=origin, monotonic=self._monotonic)
            self._inbox.complete(profile, snapshot, self._now())
        except Exception:  # noqa: BLE001 -- the run's cleanup marks the scan incomplete
            _log_inbox_failure("CANVAS_INBOX_SCAN_FAILED")

    def _principal(self, origin: str, token: CanvasToken, user_id: str) -> str | None:
        """None when ``users/self`` is still the connected user, else a FAILED reason."""

        try:
            user = self._verify(origin, token.reveal_token())
        except CanvasCheckError as exc:
            return exc.code
        except Exception:  # noqa: BLE001
            return "COLLECT_FAILED"
        if str(user.get("user_id")) != user_id:
            return "PRINCIPAL_CHANGED"
        return None

    def _same_profile(self, snapshot: Mapping[str, Any]) -> bool:
        return self._writer.query_one(
            "SELECT 1 FROM canvas_profile WHERE id = 1 AND token_state = 'SET' "
            "AND profile_id = ? AND generation = ? AND origin = ? AND user_id = ?",
            (snapshot["profile_id"], snapshot["profile_generation"], snapshot["origin"], snapshot["user_id"]),
        ) is not None

    def _same_binding(self, link: Mapping[str, Any]) -> bool:
        return self._same_profile(link) and self._writer.query_one(
            "SELECT 1 FROM canvas_courses WHERE canvas_course_id = ? AND course_id = ? AND generation = ?",
            (link["canvas_course_id"], link["course_id"], link["link_generation"]),
        ) is not None

    def _barrier(self, link: Mapping[str, Any]) -> int:
        """Committed before anything can fail (R3-3 closes the recording calendar in the same transaction)."""

        with self._writer.transaction():
            return self._writer.insert(Owner.SYSTEM, COLLECTOR, "canvas_collections", {
                "canvas_course_id": link["canvas_course_id"], "started_at": self._now(), "status": "RUNNING",
                "profile_generation": link["profile_generation"], "link_generation": link["link_generation"]})

    def _course(self, link: Mapping[str, Any], row_id: int, origin: str, token: CanvasToken) -> dict[str, Any]:
        cid = str(link["canvas_course_id"])
        try:
            with self._open_fetch(origin, token.reveal_token()) as fetch:
                collected = collect_course(fetch, cid, origin=origin, monotonic=self._monotonic)
        except Incomplete as exc:
            return self._finish_alone(row_id, "INCOMPLETE", exc.reason, cid)
        except CanvasCheckError as exc:
            return self._finish_alone(row_id, "FAILED", exc.code, cid)
        except Exception as exc:  # noqa: BLE001 - fixed code; Canvas text never surfaces
            log_event("CANVAS_COLLECT_ERROR", error=type(exc).__name__)
            return self._finish_alone(row_id, "FAILED", "COLLECT_FAILED", cid)
        try:
            with self._writer.transaction():
                if not self._same_binding(link):
                    return self._finish_alone(row_id, "FAILED", "CONNECTION_CHANGED", cid)
                previous = self._writer.query_one(
                    "SELECT finished_at FROM canvas_collections WHERE canvas_course_id = ? "
                    "AND profile_generation = ? AND link_generation = ? AND status = 'COMPLETE' "
                    "ORDER BY id DESC LIMIT 1",
                    (cid, link["profile_generation"], link["link_generation"]))
                since = previous["finished_at"] if previous is not None else None
                note, changes, total = self._apply(link, collected, compare=since is not None)
                count = sum(len(rows) for rows in collected.values())
                calendar_ready = project(self._writer, row_id, collected.get("MODULE_ITEM", []))
                through = self._now()
                self._finish(row_id, "COMPLETE", note, items=count, finished_at=through,
                             archive_expected=len(references(collected)) if self._archive is not None else None,
                             calendar_ready=calendar_ready,
                             briefing_json=json.dumps({"since": since, "through": through,
                                                        "count": total, "changes": changes},
                                                       ensure_ascii=False, separators=(",", ":")))
        except Exception as exc:  # noqa: BLE001 - the transaction rolled back: nothing of the run was written
            log_event("CANVAS_APPLY_ERROR", error=type(exc).__name__)
            return self._finish_alone(row_id, "FAILED", "APPLY_FAILED", cid)
        if self._archive is not None:
            try:
                self._archive.archive(link, row_id, collected, token.reveal_token(),
                                      current=lambda: self._same_binding(link), now=self._now)
            except Exception as exc:  # noqa: BLE001 - metadata and its briefing have already committed
                log_event("CANVAS_ARCHIVE_ERROR", error=type(exc).__name__)
        return {"canvas_course_id": cid, "status": "COMPLETE", "reason": note}

    def _finish(self, row_id: int, status: str, reason: str | None, *, items: int | None = None,
                finished_at: str | None = None, briefing_json: str | None = None,
                archive_expected: int | None = None, calendar_ready: bool = False) -> None:
        self._writer.update(Owner.SYSTEM, COLLECTOR, "canvas_collections", {"id": row_id},
                            {"status": status, "reason": reason, "finished_at": finished_at or self._now(),
                             "items": items, "briefing_json": briefing_json, "archive_expected": archive_expected,
                             "calendar_ready": int(calendar_ready)})

    def _finish_alone(self, row_id: int, status: str, reason: str, cid: str = "") -> dict[str, Any]:
        with self._writer.transaction():
            self._finish(row_id, status, reason)
        log_event("CANVAS_COLLECTION_" + status, reason=reason)
        return {"canvas_course_id": cid, "status": status, "reason": reason}

    # -- writing a COMPLETE collection ---------------------------------------------------------

    def _local(self, stamp: str | None) -> str | None:
        if stamp is None:
            return None
        value = datetime.fromisoformat(stamp)
        if value.tzinfo is None:
            return value.isoformat(timespec="seconds")
        return value.astimezone(self._tz).isoformat(timespec="seconds")

    def _apply(self, link: Mapping[str, Any], collected: Mapping[str, list[dict[str, Any]]], *,
               compare: bool) -> tuple[str | None, list[dict[str, Any]], int]:
        cid, now = str(link["canvas_course_id"]), self._now()
        profile_id = str(link["profile_id"])
        changes: list[dict[str, Any]] = []
        total = 0

        def record(kind: str, mode: str, row: Mapping[str, Any], old: Mapping[str, Any] | None) -> None:
            nonlocal total
            if not compare:
                return
            total += 1
            if len(changes) < MAX_BRIEFING_ITEMS:
                changes.append({"kind": kind, "change": mode, "title": row["title"],
                                "item_type": row["item_type"], "due_at": row["due_at"],
                                "previous_due_at": old["due_at"] if old is not None else None})

        for kind in KINDS:
            existing = {r["resource_id"]: dict(r) for r in self._writer.query(
                "SELECT * FROM canvas_items WHERE canvas_profile_id = ? AND canvas_course_id = ? AND kind = ?",
                (profile_id, cid, kind))}
            seen = set()
            for row in collected.get(kind, []):
                seen.add(row["resource_id"])
                values = {"title": row["title"], "module_name": row["module_name"], "week": row["week"],
                          "item_type": row["item_type"], "due_at": self._local(row["due_at"]),
                          "linked_assignment_id": row.get("linked_assignment_id"),
                          "canvas_updated_at": row["canvas_updated_at"],
                          "attachment_json": json.dumps(row["attachments"], ensure_ascii=False, separators=(",", ":")),
                          "active": 1, "last_seen_at": now}
                old = existing.get(row["resource_id"])
                if old is None:
                    record(kind, "NEW", values, None)
                elif not old["active"]:
                    record(kind, "RETURNED", values, old)
                elif not self._same_due(old["due_at"], values["due_at"]):
                    record(kind, "DUE_CHANGED", values, old)
                elif any(old[key] != values[key] for key in _BRIEFING_FIELDS):
                    record(kind, "UPDATED", values, old)
                if old is None:
                    self._writer.insert(Owner.SOURCE, COLLECTOR, "canvas_items", {
                        "canvas_profile_id": profile_id, "canvas_course_id": cid, "kind": kind, "resource_id": row["resource_id"],
                        "first_seen_at": now, **values})
                else:
                    self._writer.update(Owner.SOURCE, COLLECTOR, "canvas_items", {"id": old["id"]}, values)
            for resource_id, old in existing.items():
                if resource_id not in seen and old["active"]:
                    record(kind, "NO_LONGER_LISTED", old, old)
                    self._writer.update(Owner.SOURCE, COLLECTOR, "canvas_items", {"id": old["id"]},
                                        {"active": 0, "last_seen_at": now})
        note = self._activities(link, collected.get("ASSIGNMENT", []), now)
        return note, changes, total

    @staticmethod
    def _same_due(left: str | None, right: str | None) -> bool:
        if left is None or right is None:
            return left == right
        return datetime.fromisoformat(left) == datetime.fromisoformat(right)

    def _activities(self, link: Mapping[str, Any], assignments: list[dict[str, Any]], now: str) -> str | None:
        note: str | None = None
        code = str(link["code"] or link["course_key"])
        profile_id, cid, course_id = str(link["profile_id"]), str(link["canvas_course_id"]), int(link["course_id"])
        for row in assignments:
            values = {"title": row["title"], "due_at": self._local(row["due_at"]),
                      "canvas_updated_at": row["canvas_updated_at"]}
            current = self._writer.query_one(
                "SELECT activity_id, title, due_at, canvas_updated_at FROM activities "
                "WHERE canvas_profile_id = ? AND canvas_course_id = ? AND course_id = ? AND canvas_assignment_id = ?",
                (profile_id, cid, course_id, row["resource_id"]))
            if current is not None:
                if any(current[k] != v for k, v in values.items()):
                    self._writer.update(Owner.CATALOG, COLLECTOR, "activities", {"activity_id": current["activity_id"]},
                                        {**values, "updated_at": now})
                continue
            if not _CODE.fullmatch(code):
                note = "COURSE_CODE_INVALID"
                continue
            activity_id = self._next_activity_id(f"{code}-A")
            if activity_id is None:
                note = "ID_SPACE_EXHAUSTED"  # the assignment stays in canvas_items only
                continue
            self._writer.insert(Owner.CATALOG, COLLECTOR, "activities", {
                "activity_id": activity_id, "course_id": course_id, "origin": "CANVAS",
                "canvas_profile_id": profile_id, "canvas_course_id": cid, "canvas_assignment_id": row["resource_id"], "created_at": now, "updated_at": now, **values})
        return note

    def _next_activity_id(self, prefix: str) -> str | None:
        # IDs are globally unique even when two local courses reuse a display code.
        used = [int(str(r["activity_id"])[-2:]) for r in self._writer.query(
            "SELECT activity_id FROM activities WHERE activity_id GLOB ?", (prefix + "[0-9][0-9]",))]
        number = max(used, default=0) + 1
        return f"{prefix}{number:02d}" if number <= MAX_ACTIVITY_SEQUENCE else None


__all__ = ["CanvasSync", "live_fetch"]
