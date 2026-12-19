"""Library and intake routes of the v2 UI (implementation spec §10.3, §11; errata E28).

All routes need a UI session; changes also need the CSRF header (and, from the
boundary, the app Origin). Uploads are the raw request body with the file name
in ``X-Syllva-Filename`` (percent-encoded UTF-8) — the Shell relay buffers
bodies anyway (plan condition B), so multipart adds nothing (E28). Evidence is
read through ONE ``RetrievalService`` whose capabilities are bound to the UI
session id (``caller_scope``), so one session cannot read another's context.
No route here writes a human-only column (C-04): only the gate does.
"""

from __future__ import annotations

import re
import tempfile
import threading
import unicodedata
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from syllva.core.logging import log_event
from syllva.domain.errors import SyllvaError
from syllva.ephemeral.memory import MemoryEphemeralStore
from syllva.ingestion.local import IngestError
from syllva.intake.v2 import Candidate, IntakeError, LocalIntake
from syllva.library.blobs import BlobError, BlobStore
from syllva.retrieval.service import EntityUnknown, LocatorNotAuthorized, RetrievalService
from syllva.state.v2.database import Database
from syllva.state.v2.ownership import Actor, Owner
from syllva.study.consolidated_notes import ConsolidatedNotes
from syllva.study.coverage import SessionCoverage
from syllva.study.exam_drafts import ExamDrafts
from syllva.study.practice_store import PracticeStore, parse_practice_json
from syllva.ui.archive_export import ArchiveExport, chunks

CLASSIFY_KEYS = {"course_key", "kind", "role", "session_id", "new_session_held_on"}
ROLES = {"PRIMARY", "SUPPORTING", "REFERENCE"}
MAX_FILENAME = 200


def clean_filename(raw: str | None) -> str | None:
    """The display name of an upload: basename only, NFC, no control characters, bounded (review of PR #51)."""

    if not raw:
        return None
    name = unicodedata.normalize("NFC", unquote(raw)).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in (".", "..") or len(name) > MAX_FILENAME:
        return None
    if any(unicodedata.category(ch).startswith("C") for ch in name):
        return None
    return name
Current = Callable[[Request], Any]
PracticeLease = Callable[[str], AbstractContextManager[bool]]


def _error(status: int, code: str) -> Response:
    return JSONResponse({"error": code}, status_code=status)


def _candidate(c: Candidate) -> dict[str, Any]:
    suggestion = c.suggestion or {}
    return {
        "candidate_id": c.candidate_id, "state": c.state, "name": c.display_name, "reason": c.reason_code,
        "material_id": c.material_id, "duplicate_of": c.duplicate_of,
        "blockers": suggestion.get("blockers"), "suggested_kind": suggestion.get("suggested_kind"),
        "suggested_course_key": suggestion.get("suggested_course_key"),
        "replaces_material_id": ((suggestion.get("canvas_replacement") or {}).get("material_id")
                                 if c.state == "NEEDS_REVIEW" else None),
    }


class LibraryApi:
    def __init__(self, db: Database, blobs: BlobStore, intake: LocalIntake, *, kick: Callable[[], Any], upload_limit: int) -> None:
        self.db = db
        self.blobs = blobs
        self.intake = intake
        self.kick = kick
        self.upload_limit = upload_limit
        self.coverage = SessionCoverage(db.writer())
        self.exam_drafts = ExamDrafts(db.writer(), blobs)
        self.practice_store = PracticeStore(db.writer(), self.exam_drafts)
        self.notes = ConsolidatedNotes(db.writer(), self.exam_drafts)
        self.archive_export = ArchiveExport(db.reader(), blobs)
        self._service = RetrievalService(db.reader(), blobs, MemoryEphemeralStore())
        self._service_lock = threading.Lock()

    def routes(self, current: Current, mutation_ok: Callable[[Request, Any], bool],
               *, session_alive: Callable[[str], bool], session_lease: PracticeLease) -> list[Route]:
        def guarded(handler: Callable[..., Any], *, mutate: bool) -> Callable[[Request], Any]:
            async def endpoint(request: Request) -> Response:
                session = current(request)
                if session is None:
                    return _error(401, "NO_SESSION")
                if mutate and not mutation_ok(request, session):
                    return _error(403, "CSRF")
                try:
                    result: Response = await handler(request, session)
                    return result
                except IntakeError as exc:
                    return JSONResponse({"error": exc.code, "message": str(exc)[:200]}, status_code=409)
                except EntityUnknown:
                    return _error(404, "NOT_FOUND")
                except LocatorNotAuthorized:
                    return _error(403, "LOCATOR_NOT_AUTHORIZED")
                except (IngestError, BlobError) as exc:
                    log_event("UI_STORE_ERROR", error=type(exc).__name__)
                    return _error(409, "STORE_REFUSED")
                except SyllvaError as exc:
                    log_event("UI_ERROR", error=exc.code)
                    return _error(409, exc.code)

            return endpoint

        return [
            Route("/api/library/{key}/archived-pdf", guarded(self.archived_pdf_info, mutate=False), methods=["GET"]),
            Route("/api/library/{key}/archived-pdf", guarded(self.archived_pdf_select, mutate=True), methods=["POST"]),
            Route("/api/desktop/archived-pdf", guarded(self.archived_pdf_native, mutate=False), methods=["GET"]),
            Route("/api/library/items", guarded(self.items, mutate=False), methods=["GET"]),
            Route("/api/study/notes-index", guarded(self.note_index, mutate=False), methods=["GET"]),
            Route("/api/study/notes/{key}", guarded(self.note_snapshot, mutate=False), methods=["GET"]),
            Route("/api/study/notes/{key}/{action}", guarded(
                lambda request, session: self.note_edit(request, session, session_alive, session_lease),
                mutate=True), methods=["POST"]),
            Route("/api/study/practice/{key}", guarded(self.practice_summary, mutate=False), methods=["GET"]),
            Route("/api/study/practice/{key}/draft-context", guarded(
                lambda request, session: self.practice_draft_context(request, session, session_lease), mutate=True), methods=["POST"]),
            Route("/api/study/practice/{key}/author", guarded(
                lambda request, session: self.practice_author(request, session, session_alive, session_lease), mutate=True), methods=["POST"]),
            Route("/api/study/practice/{key}/start", guarded(
                lambda request, session: self.practice_start(request, session, session_alive, session_lease), mutate=True), methods=["POST"]),
            Route("/api/study/practice/{key}/attempts/{attempt}", guarded(self.practice_result, mutate=False), methods=["GET"]),
            Route("/api/study/practice/{key}/attempts/{attempt}/submit", guarded(
                lambda request, session: self.practice_submit(request, session, session_alive, session_lease), mutate=True), methods=["POST"]),
            Route("/api/study/exams", guarded(self.exams, mutate=False), methods=["GET"]),
            Route("/api/study/exams", guarded(self.propose_exam, mutate=True), methods=["POST"]),
            Route("/api/study/exams/materials", guarded(self.exam_materials, mutate=False), methods=["GET"]),
            Route("/api/study/sessions", guarded(self.study_sessions, mutate=False), methods=["GET"]),
            Route("/api/study/sessions/{key}/coverage", guarded(self.study_coverage, mutate=False), methods=["GET"]),
            Route("/api/study/sessions/{key}/coverage", guarded(self.add_coverage, mutate=True), methods=["POST"]),
            Route("/api/study/sessions/{key}/coverage/{link_id:int}", guarded(self.revoke_coverage, mutate=True), methods=["DELETE"]),
            Route("/api/study/sessions/{key}/evidence-preview", guarded(self.study_preview, mutate=True), methods=["POST"]),
            Route("/api/study/sessions/{key}/context", guarded(self.study_context, mutate=False), methods=["GET"]),
            Route("/api/intake/candidates", guarded(self.candidates, mutate=False), methods=["GET"]),
            Route("/api/library/upload", guarded(self.upload, mutate=True), methods=["POST"]),
            Route("/api/library/{key}/classify", guarded(self.classify, mutate=True), methods=["POST"]),
            Route("/api/library/{key}/dismiss", guarded(self.dismiss, mutate=True), methods=["POST"]),
            Route("/api/library/{key}/replace", guarded(self.replace, mutate=True), methods=["POST"]),
            Route("/api/library/{key}/canvas-replacement", guarded(self.canvas_replacement, mutate=True), methods=["POST"]),
            Route("/api/library/{key}", guarded(self.delete, mutate=True), methods=["DELETE"]),
            Route("/api/library/{key}/context", guarded(self.context, mutate=False), methods=["GET"]),
            Route("/api/activities/{key}/context", guarded(self.activity_context, mutate=False), methods=["GET"]),
            Route("/api/library/{key}/chunk", guarded(self.chunk, mutate=False), methods=["GET"]),
        ]

    # -- reads -----------------------------------------------------------------------------

    @staticmethod
    def _desktop_main(request: Request) -> bool:
        # Only the verified stdio relay sets this scope value.
        label = request.scope.get("state", {}).get("syllva_window")
        return isinstance(label, str) and label == "main"

    async def archived_pdf_info(self, request: Request, session: Any) -> Response:
        if not self._desktop_main(request):
            return _error(404, "ARCHIVE_UNAVAILABLE")
        original = await run_in_threadpool(self.archive_export.available, request.path_params["key"])
        return JSONResponse({"archive": original.public() if original else None})

    async def archived_pdf_select(self, request: Request, session: Any) -> Response:
        if not self._desktop_main(request):
            return _error(404, "ARCHIVE_UNAVAILABLE")
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        if not isinstance(body, dict) or set(body) != {"version"} or type(body["version"]) is not int:
            return _error(400, "BAD_REQUEST")
        selected = await run_in_threadpool(
            self.archive_export.select, session.session_id, request.path_params["key"], body["version"],
        )
        return JSONResponse({"ok": True}) if selected else _error(409, "ARCHIVE_UNAVAILABLE")

    async def archived_pdf_native(self, request: Request, session: Any) -> Response:
        # The ordinary WebView relay strips this header; only the native menu
        # sends it on its fixed, authenticated loopback request.
        if (request.method != "GET" or not self._desktop_main(request)
                or request.headers.getlist("x-syllva-native-archive") != ["1"]):
            return _error(404, "ARCHIVE_UNAVAILABLE")
        tickets = request.query_params.getlist("ticket")
        if len(tickets) > 1 or (tickets and not tickets[0]):
            return _error(400, "BAD_REQUEST")
        selected = await run_in_threadpool(
            self.archive_export.current, session.session_id, tickets[0] if tickets else None,
        )
        if selected is None:
            return _error(409, "ARCHIVE_UNAVAILABLE")
        if not tickets:
            return JSONResponse(selected.original.native(selected.ticket))
        handle = await run_in_threadpool(self.archive_export.open, selected.original)
        if handle is None:
            return _error(409, "ARCHIVE_UNAVAILABLE")
        return StreamingResponse(chunks(handle, selected.original.size), media_type="application/pdf",
                                 background=BackgroundTask(handle.close))

    async def items(self, request: Request, session: Any) -> Response:
        return JSONResponse(await run_in_threadpool(self._catalog))

    def _catalog(self) -> dict[str, Any]:
        # One local snapshot. A course can exist with no materials, or only deleted originals.
        with self.db.reader() as reader:
            rows = reader.fetch_all(
                "WITH visible AS (SELECT m.course_id, m.material_id, f.display_name, m.kind, m.processing_status, "
                "COALESCE(u.verified, 0) AS verified, s.session_id FROM materials m "
                "JOIN source_files f ON f.id = m.source_file_id LEFT JOIN sessions s ON s.id = m.session_id "
                "LEFT JOIN material_usage u ON u.material_id = m.id WHERE f.deleted_at IS NULL) "
                "SELECT c.course_key, c.name AS course_name, v.* FROM courses c "
                "LEFT JOIN visible v ON v.course_id = c.id ORDER BY v.material_id, c.course_key"
            )
        courses = {r["course_key"]: r["course_name"] for r in rows}
        return {
            "courses": [{"course_key": key, "name": courses[key]} for key in sorted(courses)],
            "items": [
                {"material_id": r["material_id"], "title": r["display_name"], "course_key": r["course_key"],
                 "course_name": r["course_name"], "kind": r["kind"], "processing_status": r["processing_status"],
                 "verified": bool(r["verified"]), "session_id": r["session_id"]}
                for r in rows if r["material_id"] is not None
            ],
        }

    async def candidates(self, request: Request, session: Any) -> Response:
        return JSONResponse({"candidates": await run_in_threadpool(self._candidates)})

    def _candidates(self) -> list[dict[str, Any]]:
        rows = self.db.reader().fetch_all(
            "SELECT c.candidate_id FROM intake_candidates c LEFT JOIN source_versions v ON v.id = c.source_version_id "
            "LEFT JOIN source_files f ON f.id = v.source_file_id WHERE c.state IN ('RECEIVED','CLASSIFYING','NEEDS_REVIEW',"
            "'DUPLICATE','UNSUPPORTED','FAILED','PARTIAL') AND f.deleted_at IS NULL ORDER BY c.id"
        )
        return [_candidate(self.intake.get(str(r["candidate_id"]))) for r in rows]

    async def context(self, request: Request, session: Any) -> Response:
        query = request.query_params.get("query") or None

        def build() -> Any:
            with self._service_lock:
                return self._service.get_material_context(request.path_params["key"], caller_scope=session.session_id, query=query)

        package = await run_in_threadpool(build)
        return JSONResponse({
            "material_id": request.path_params["key"], "context_id": package.context_id, "warnings": list(package.warnings),
            "evidence": [{"locator": str(i.locator), "part": i.part, "parts": i.parts, "text": i.content} for i in package.sources],
        })

    @staticmethod
    def _note_cursor(raw: str, minimum: int) -> int | None:
        if re.fullmatch(r"[0-9]{1,19}", raw):
            value = int(raw)
            if minimum <= value <= 2**63 - 1:
                return value
        return None

    async def note_index(self, request: Request, session: Any) -> Response:
        raw = request.query_params.get("before")
        before = self._note_cursor(raw, 1) if raw is not None else None
        if raw is not None and before is None:
            return _error(400, "BAD_REQUEST")
        return JSONResponse(await run_in_threadpool(self.notes.index, before))

    async def note_snapshot(self, request: Request, session: Any) -> Response:
        offset = self._note_cursor(request.query_params.get("offset", "0"), 0)
        if offset is None:
            return _error(400, "BAD_REQUEST")
        return JSONResponse(await run_in_threadpool(self.notes.snapshot, request.path_params["key"], offset))

    async def note_edit(self, request: Request, session: Any, alive: Callable[[str], bool],
                        lease: PracticeLease) -> Response:
        action = request.path_params["action"]
        if action not in {"preview", "save"}:
            return _error(404, "NOT_FOUND")
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        response = await run_in_threadpool(self.notes.edit, request.path_params["key"], body,
                                           save=action == "save", session=session.session_id, alive=alive, lease=lease)
        return JSONResponse(response, status_code=201 if action == "save" else 200)

    async def practice_summary(self, request: Request, session: Any) -> Response:
        return JSONResponse(await run_in_threadpool(
            self.practice_store.summary, request.path_params["key"], session.session_id, session.window_label,
        ))

    async def practice_draft_context(self, request: Request, session: Any, lease: PracticeLease) -> Response:
        try:
            body = parse_practice_json(await request.body())
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        return JSONResponse(await run_in_threadpool(
            self.practice_store.drafting_context, request.path_params["key"], body,
            session=session.session_id, session_lease=lease,
        ))

    async def practice_author(self, request: Request, session: Any,
                             session_alive: Callable[[str], bool], session_lease: PracticeLease) -> Response:
        try:
            body = parse_practice_json(await request.body())
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        await run_in_threadpool(self.practice_store.author, request.path_params["key"], body,
                                session=session.session_id, session_alive=session_alive, session_lease=session_lease)
        return JSONResponse({"ok": True}, status_code=201)

    async def practice_start(self, request: Request, session: Any,
                             session_alive: Callable[[str], bool], session_lease: PracticeLease) -> Response:
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        return JSONResponse(await run_in_threadpool(
            self.practice_store.start, request.path_params["key"], session.session_id, session.window_label, body,
            session_alive=session_alive, session_lease=session_lease,
        ), status_code=201)

    async def practice_result(self, request: Request, session: Any) -> Response:
        return JSONResponse(await run_in_threadpool(
            self.practice_store.result, request.path_params["key"], request.path_params["attempt"], session.window_label,
        ))

    async def practice_submit(self, request: Request, session: Any,
                             session_alive: Callable[[str], bool], session_lease: PracticeLease) -> Response:
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        return JSONResponse(await run_in_threadpool(
            self.practice_store.submit, request.path_params["key"], request.path_params["attempt"],
            session.session_id, session.window_label, body,
            session_alive=session_alive, session_lease=session_lease,
        ))

    async def exams(self, request: Request, session: Any) -> Response:
        rows, courses = await run_in_threadpool(lambda: (self.exam_drafts.list(), self.exam_drafts.courses()))
        return JSONResponse({"exams": rows[:50], "courses": courses[:250], "truncated": len(rows) > 50 or len(courses) > 250})

    async def exam_materials(self, request: Request, session: Any) -> Response:
        rows = await run_in_threadpool(self.exam_drafts.materials, request.query_params.get("course", ""))
        return JSONResponse({"materials": rows[:250], "truncated": len(rows) > 250})

    async def propose_exam(self, request: Request, session: Any) -> Response:
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _error(400, "BAD_REQUEST")
        exam, revision = await run_in_threadpool(self.exam_drafts.save, body)
        return JSONResponse({"exam_id": exam, "revision": revision, "state": "PROVISIONAL"}, status_code=201)

    async def study_sessions(self, request: Request, session: Any) -> Response:
        sessions = await run_in_threadpool(self.coverage.sessions)
        return JSONResponse({"sessions": sessions[:250], "truncated": len(sessions) > 250})

    async def study_coverage(self, request: Request, session: Any) -> Response:
        key = request.path_params["key"]

        def read() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            return self.coverage.materials(key), self.coverage.ranges(key)

        materials, ranges = await run_in_threadpool(read)
        return JSONResponse({"materials": materials[:250], "ranges": ranges[:250],
                             "truncated": max(len(materials), len(ranges)) > 250})

    async def add_coverage(self, request: Request, session: Any) -> Response:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _error(400, "BAD_REQUEST")
        keys = {"material_id", "source_version", "unit", "start", "end"}
        if not isinstance(body, dict) or set(body) != keys or not isinstance(body["material_id"], str):
            return _error(400, "BAD_REQUEST")
        link_id = await run_in_threadpool(
            self.coverage.record, request.path_params["key"], body["material_id"], body["source_version"],
            body["unit"], body["start"], body["end"],
        )
        return JSONResponse({"id": link_id}, status_code=201)

    async def revoke_coverage(self, request: Request, session: Any) -> Response:
        revoked = await run_in_threadpool(self.coverage.revoke, request.path_params["key"], request.path_params["link_id"])
        return JSONResponse({"ok": True}) if revoked else _error(404, "NOT_FOUND")

    async def study_context(self, request: Request, session: Any) -> Response:
        def build() -> Any:
            with self._service_lock:
                return self._service.get_study_context(request.path_params["key"], caller_scope=session.session_id)

        package = await run_in_threadpool(build)
        return JSONResponse({
            "session": dict(package.entity), "context_id": package.context_id, "warnings": list(package.warnings),
            "evidence": [{"locator": str(i.locator), "part": i.part, "parts": i.parts, "text": i.content} for i in package.sources],
        })

    async def study_preview(self, request: Request, session: Any) -> Response:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError, RecursionError):
            return _error(400, "BAD_REQUEST")
        if not isinstance(body, dict) or set(body) != {"context_id", "selections"}:
            return _error(400, "BAD_REQUEST")
        context_id, selections = body["context_id"], body["selections"]
        if (not isinstance(context_id, str) or not 1 <= len(context_id) <= 96
                or not isinstance(selections, list) or not 1 <= len(selections) <= 12):
            return _error(400, "BAD_REQUEST")
        pairs: list[tuple[str, int]] = []
        for item in selections:
            if (not isinstance(item, dict) or set(item) != {"locator", "part"}
                    or not isinstance(item["locator"], str) or not 1 <= len(item["locator"]) <= 180
                    or type(item["part"]) is not int or item["part"] < 1):
                return _error(400, "BAD_REQUEST")
            pairs.append((item["locator"], item["part"]))
        if len(set(pairs)) != len(pairs):
            return _error(400, "BAD_REQUEST")

        def build() -> Any:
            with self._service_lock:
                return self._service.selected_study_evidence(
                    request.path_params["key"], context_id, tuple(pairs), caller_scope=session.session_id,
                )

        items = await run_in_threadpool(build)
        return JSONResponse({
            "evidence": [{"locator": str(i.locator), "part": i.part, "parts": i.parts,
                          "source_version": i.fingerprint.source_version, "text": i.content} for i in items],
        })

    async def activity_context(self, request: Request, session: Any) -> Response:
        def build() -> Any:
            with self._service_lock:
                return self._service.get_activity_context(request.path_params["key"], caller_scope=session.session_id,
                                                          query=request.query_params.get("query") or None)

        package = await run_in_threadpool(build)
        return JSONResponse({
            "activity": dict(package.entity), "context_id": package.context_id, "warnings": list(package.warnings),
            "evidence": [{"locator": str(i.locator), "part": i.part, "parts": i.parts, "text": i.content} for i in package.sources],
        })

    async def chunk(self, request: Request, session: Any) -> Response:
        params = request.query_params
        try:
            part = int(params.get("part", "1"))
        except ValueError:
            return _error(400, "BAD_REQUEST")
        context_id, locator = params.get("context_id", ""), params.get("locator", "")

        def read() -> Any:
            with self._service_lock:
                return self._service.get_source_chunk(context_id, locator, caller_scope=session.session_id, part=part)

        item = await run_in_threadpool(read)
        return JSONResponse({"locator": str(item.locator), "part": item.part, "parts": item.parts, "text": item.content})

    # -- changes ---------------------------------------------------------------------------

    async def _spool(self, request: Request) -> tuple[Any, str] | Response:
        name = clean_filename(request.headers.get("x-syllva-filename"))
        if name is None:
            return _error(400, "BAD_FILENAME")
        # spills into the library's own tmp/ (§11.1), never the OS temp directory
        self.blobs.tmp_dir.mkdir(parents=True, exist_ok=True)
        spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, dir=str(self.blobs.tmp_dir))  # noqa: SIM115 - closed by the worker
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > self.upload_limit:
                spool.close()
                return _error(413, "BODY_TOO_LARGE")
            spool.write(chunk)
        spool.seek(0)
        return spool, name

    async def upload(self, request: Request, session: Any) -> Response:
        spooled = await self._spool(request)
        if isinstance(spooled, Response):
            return spooled
        spool, name = spooled
        course = request.query_params.get("course") or None

        def work() -> Candidate:
            with spool:
                candidate = self.intake.receive(spool, display_name=name, course_hint=course)
            if candidate.state == "RECEIVED":
                candidate = self.intake.classify(candidate.candidate_id)
            if candidate.state == "AUTO_CONFIRMED":
                self.kick()
                candidate = self.intake.get(candidate.candidate_id)
            return candidate

        return JSONResponse(_candidate(await run_in_threadpool(work)))

    async def classify(self, request: Request, session: Any) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "BAD_REQUEST")
        if (not isinstance(body, dict) or not {"course_key", "kind"} <= set(body) or not set(body) <= CLASSIFY_KEYS
                or not all(isinstance(v, str) for v in body.values()) or body.get("role", "PRIMARY") not in ROLES):
            return _error(400, "BAD_REQUEST")
        key = request.path_params["key"]

        def work() -> Candidate:
            self.intake.confirm(
                key, course_key=body["course_key"], kind=body["kind"], role=body.get("role", "PRIMARY"),
                session_id=body.get("session_id"), new_session_held_on=body.get("new_session_held_on"),
            )
            self.kick()
            return self.intake.get(key)

        return JSONResponse(_candidate(await run_in_threadpool(work)))

    async def dismiss(self, request: Request, session: Any) -> Response:
        key = request.path_params["key"]
        return JSONResponse(_candidate(await run_in_threadpool(lambda: self.intake.dismiss(key))))

    async def canvas_replacement(self, request: Request, session: Any) -> Response:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _error(400, "BAD_REQUEST")
        if not isinstance(body, dict) or set(body) != {"material_id"} or not isinstance(body["material_id"], str):
            return _error(400, "BAD_REQUEST")

        def work() -> Candidate:
            updated = self.intake.confirm_canvas_replacement(request.path_params["key"], body["material_id"])
            self.kick()
            return updated

        return JSONResponse(_candidate(await run_in_threadpool(work)))

    async def replace(self, request: Request, session: Any) -> Response:
        spooled = await self._spool(request)
        if isinstance(spooled, Response):
            return spooled
        spool, name = spooled
        key = request.path_params["key"]

        def work() -> Candidate:
            with spool:
                candidate = self.intake.replace(key, spool, display_name=name)
            self.kick()
            return self.intake.get(candidate.candidate_id)

        return JSONResponse(_candidate(await run_in_threadpool(work)))

    async def delete(self, request: Request, session: Any) -> Response:
        key = request.path_params["key"]

        def work() -> bool:
            writer = self.db.writer()
            with writer.transaction():
                row = writer.query_one(
                    "SELECT f.id FROM materials m JOIN source_files f ON f.id = m.source_file_id "
                    "WHERE m.material_id = ? AND f.deleted_at IS NULL", (key,))
                if row is None:
                    return False
                # logical delete (§13.2): the source file is hidden; blobs are collected later
                writer.update(Owner.SOURCE, Actor.INGESTER, "source_files", {"id": int(row["id"])},
                              {"deleted_at": datetime.now(UTC).isoformat(timespec="seconds")})
            return True

        if not await run_in_threadpool(work):
            return _error(404, "NOT_FOUND")
        log_event("UI_MATERIAL_DELETED", material=key)
        return JSONResponse({"ok": True})


__all__ = ["LibraryApi"]
