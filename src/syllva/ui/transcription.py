"""Session-bound local audio drafts; only an explicit import reaches intake."""

from __future__ import annotations

import io
import json
import secrets
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from syllva.core.speech_model_provisioning import ProvisionError
from syllva.core.transcription_models import MAX_PREFERENCE_BYTES, TranscriptionModels
from syllva.stt_local import (
    AUDIO_SUFFIXES,
    LANGUAGES,
    MAX_AUDIO_BYTES,
    MAX_SECONDS,
    Engine,
    TranscriptionRefused,
    read_audio_stream,
    render,
)
from syllva.ui.library import LibraryApi, _candidate, _error, clean_filename
from syllva.ui.sessions import Session

AUDIO_PATH = "/api/transcription"
MODEL_SETUP_PATH = "/api/speech-model/setup"
MAX_SETUP_BODY = 128
NATIVE_MODEL_PATH = "/api/desktop/transcription-model"
NATIVE_MODEL_HEADER = "x-syllva-native-transcription-model"
PREVIEW_CHARS = 12_000
DRAFT_TTL = 30 * 60


@dataclass
class _Job:
    job_id: str
    owner: str
    name: str
    language: str
    state: str = "UPLOADING"
    draft: str = ""
    error: str | None = None
    expires: float = 0.0
    asset_use: ExitStack | None = None

    def release_assets(self) -> None:
        if self.asset_use is not None:
            self.asset_use.close()
            self.asset_use = None


class TranscriptionApi:
    def __init__(
        self, library: LibraryApi, alive: Callable[[str], bool], engine: Engine | None,
        *, models: TranscriptionModels | None = None,
    ):
        self._library = library
        self._alive = alive
        self._engine = engine
        self._models = models
        self._lock = threading.Lock()
        self._job: _Job | None = None

    def blocks_handoff(self) -> bool:
        with self._lock:
            self._prune()
            # A pending draft or its intake import is user work even when STT is idle.
            return self._job is not None and self._job.state in {"UPLOADING", "RUNNING", "READY", "IMPORTING"}

    def _prune(self) -> None:
        job = self._job
        if job and job.state in ("READY", "FAILED") and (not self._alive(job.owner) or time.monotonic() >= job.expires):
            self._job = None

    def _owned(self, owner: str, job_id: str) -> _Job | None:
        self._prune()
        job = self._job
        return job if job and job.owner == owner and job.job_id == job_id and self._alive(owner) else None

    def _work(self, job: _Job, spool: BinaryIO, engine: Engine) -> None:
        draft, error = "", None
        try:
            with spool:
                recording = read_audio_stream(spool, Path(job.name).suffix.lower())
            if self._alive(job.owner):
                draft = render(recording, engine, language=job.language, active=lambda: self._alive(job.owner))
        except TranscriptionRefused as exc:
            error = exc.code
        except Exception:  # noqa: BLE001 - provider diagnostics may contain transcript or paths
            error = "STT_ENGINE_FAILED"
        finally:
            with self._lock:
                job.release_assets()
                if not self._alive(job.owner):
                    self._job = None
                else:
                    job.draft, job.error = draft, error or (None if draft else "STT_ENGINE_FAILED")
                    job.state = "READY" if draft else "FAILED"
                    job.expires = time.monotonic() + DRAFT_TTL

    async def available(self, request: Request, session: Session) -> Response:
        with self._lock:
            self._prune()
            job = self._job
            setup = self._models.setup if self._models is not None else None
            # No path, URLs, engine internals or secret are exposed to web content.
            if (setup is not None and session.window_label == "main"
                    and request.scope.get("state", {}).get("syllva_window") == "main"):
                engine, state, view = setup.view(self._model)
                extra = {"model_setup": view}
            else:
                engine, state = self._model()
                extra = {}
            return JSONResponse({**extra, "enabled": engine is not None, "max_bytes": MAX_AUDIO_BYTES,
                                 "max_seconds": MAX_SECONDS, "model_state": state,
                                 "job_id": job.job_id if job and job.owner == session.session_id else None})

    def _model(self) -> tuple[Engine | None, str]:
        if self._models is not None:
            return self._models.snapshot()
        return self._engine, "READY" if self._engine is not None else "RUNTIME_UNAVAILABLE"

    async def start(self, request: Request, session: Session) -> Response:
        name = clean_filename(request.headers.get("x-syllva-filename"))
        if name is None or Path(name).suffix.lower() not in AUDIO_SUFFIXES:
            return _error(400, "AUDIO_FORMAT_UNSUPPORTED")
        language = request.query_params.get("language", "ko")
        if language not in LANGUAGES:
            return _error(400, "STT_LANGUAGE_UNSUPPORTED")
        if request.headers.get("content-type") != "application/octet-stream":
            return _error(415, "AUDIO_FORMAT_UNSUPPORTED")
        with self._lock:
            self._prune()
            engine, _ = self._model()
            # The captured engine is carried through upload, decode and inference.
            # Settings changes never mutate it or a pending draft.
            if self._job is not None:
                return _error(409, "STT_BUSY")
            if engine is None:
                return _error(503, "STT_UNAVAILABLE")
            if not self._alive(session.session_id):
                return _error(401, "NO_SESSION")
            job = _Job(secrets.token_urlsafe(18), session.session_id, name, language)
            if self._models is not None and self._models.setup is not None:
                try:
                    job.asset_use = self._models.setup.acquire_use()
                except ProvisionError as exc:
                    return _error(409, "STT_BUSY") if exc.code == "BUSY" else _error(503, "STT_UNAVAILABLE")
            self._job = job
        spool: BinaryIO | None = None
        handed_off = False
        try:
            # One private temporary file, no persistent audio blob or local path in the UI.
            self._library.blobs.tmp_dir.mkdir(parents=True, exist_ok=True)
            spool = tempfile.TemporaryFile(mode="w+b", dir=self._library.blobs.tmp_dir)  # noqa: SIM115 - worker owns it after handoff
            # The HTTP boundary caps the stream. The relay regenerates Content-Length,
            # so compare against the original selection before starting any decoder.
            expected = request.query_params.get("bytes")
            received = 0
            async for chunk in request.stream():
                received += await run_in_threadpool(spool.write, chunk)
            if not received or (expected is not None and expected != str(received)):
                return _error(400, "AUDIO_TRANSFER_INCOMPLETE")
            await run_in_threadpool(spool.seek, 0)
            with self._lock:
                if not self._alive(job.owner):
                    return _error(401, "NO_SESSION")
                job.state = "RUNNING"
                threading.Thread(target=self._work, args=(job, spool, engine), name="syllva-stt", daemon=True).start()
                handed_off = True
            return JSONResponse({"job_id": job.job_id}, status_code=202)
        except (OSError, RuntimeError):
            return _error(503, "STT_TEMP_UNAVAILABLE")
        finally:
            if not handed_off:
                if spool is not None:
                    spool.close()
                with self._lock:
                    job.release_assets()
                    self._job = None

    async def status(self, request: Request, session: Session) -> Response:
        with self._lock:
            job = self._owned(session.session_id, request.path_params["job_id"])
            if job is None:
                return _error(404, "NOT_FOUND")
            return JSONResponse({"state": job.state, "error": job.error,
                                 "preview": job.draft[:PREVIEW_CHARS], "truncated": len(job.draft) > PREVIEW_CHARS})

    async def discard(self, request: Request, session: Session) -> Response:
        with self._lock:
            job = self._owned(session.session_id, request.path_params["job_id"])
            if job is None:
                return _error(404, "NOT_FOUND")
            if job.state not in ("READY", "FAILED"):
                return _error(409, "STT_BUSY")
            self._job = None
            return JSONResponse({"ok": True})

    async def import_draft(self, request: Request, session: Session) -> Response:
        with self._lock:
            job = self._owned(session.session_id, request.path_params["job_id"])
            if job is None:
                return _error(404, "NOT_FOUND")
            if job.state != "READY":
                return _error(409, "STT_NOT_READY")
            job.state = "IMPORTING"

        def work() -> Response:
            if not self._alive(job.owner):
                return _error(401, "NO_SESSION")
            # An audio-derived transcript must NOT auto-confirm a course/session; the existing
            # intake review picks course and date, with no verified-evidence upgrade.
            name = Path(job.name).stem[:178] + " (로컬 전사).md"
            candidate = self._library.intake.receive(
                io.BytesIO(job.draft.encode("utf-8")), display_name=name,
                mime_type="text/markdown", review_reason="LOCAL_TRANSCRIPT_REVIEW",
            )
            if candidate.state == "RECEIVED":
                candidate = self._library.intake.classify(candidate.candidate_id)
            return JSONResponse(_candidate(candidate))

        try:
            return await run_in_threadpool(work)
        except Exception:  # noqa: BLE001 - the error could expose source content
            # A receipt may already exist; don't replay a possibly committed import.
            return _error(409, "STT_IMPORT_CHECK_LIBRARY")
        finally:
            with self._lock:
                self._job = None

    def routes(
        self, current: Callable[[Request], Session | None],
        mutation_ok: Callable[[Request, Session], bool],
        *, native_lease: Callable[[str], AbstractContextManager[bool]] | None = None,
    ) -> list[Route]:
        def guarded(handler: Callable[[Request, Session], Awaitable[Response]], mutate: bool
                    ) -> Callable[[Request], Awaitable[Response]]:
            async def endpoint(request: Request) -> Response:
                session = current(request)
                if session is None:
                    return _error(401, "NO_SESSION")
                if mutate and not mutation_ok(request, session):
                    return _error(403, "CSRF")
                return await handler(request, session)
            return endpoint

        job = AUDIO_PATH + "/{job_id}"
        routes = [
            Route(AUDIO_PATH, guarded(self.available, False), methods=["GET"]),
            Route(AUDIO_PATH, guarded(self.start, True), methods=["POST"]),
            Route(job, guarded(self.status, False), methods=["GET"]),
            Route(job, guarded(self.discard, True), methods=["DELETE"]),
            Route(job + "/import", guarded(self.import_draft, True), methods=["POST"]),
        ]

        models = self._models
        if native_lease is None or models is None:
            return routes

        setup = models.setup
        if setup is not None:
            async def setup_action(request: Request, session: Session) -> Response:
                if session.window_label != "main":
                    return _error(403, "MAIN_WINDOW_REQUIRED")
                if request.url.query or request.headers.get("content-type") != "application/json":
                    return _error(400, "BAD_REQUEST")
                raw = await request.body()
                try:
                    data = json.loads(raw)
                    remove = isinstance(data, dict) and data.get("action") in ("remove", "cleanup")
                    keys = {"action", "version", "confirmed"} if remove else {"action", "version"}
                    if (len(raw) > MAX_SETUP_BODY or not isinstance(data, dict) or set(data) != keys
                            or (remove and data.get("confirmed") is not True)
                            or not isinstance(data["action"], str) or data["action"] not in {"install", "retry", "skip", "cancel", "remove", "cleanup"}
                            or type(data["version"]) is not int or not 0 <= data["version"] <= 2**53 - 1):
                        return _error(400, "BAD_REQUEST")
                except (ValueError, RecursionError):
                    return _error(400, "BAD_REQUEST")
                # A revoked window cannot admit a new installer. Already accepted work
                # belongs to this Core, not a particular frontend request/response.
                with self._lock, native_lease(session.session_id) as live:
                    if not live:
                        return _error(401, "NO_SESSION")
                    if remove and self._job is not None and self._job.state in {"UPLOADING", "RUNNING"}:
                        return _error(409, "BUSY")
                    try:
                        setup.action(data["action"], data["version"])
                    except ProvisionError as exc:
                        return _error(409, exc.code)
                return JSONResponse({"ok": True}, status_code=202)

            routes.append(Route(MODEL_SETUP_PATH, guarded(setup_action, True), methods=["POST"]))

        async def choose_model(request: Request) -> Response:
            if request.headers.getlist(NATIVE_MODEL_HEADER) != ["1"] or "origin" in request.headers:
                return _error(403, "NATIVE_REQUIRED")
            session = current(request)
            if session is None or session.window_label != "main":
                return _error(401, "NO_SESSION")
            raw = await request.body()
            if len(raw) > MAX_PREFERENCE_BYTES:
                return _error(413, "BODY_TOO_LARGE")
            try:
                body = json.loads(raw)
                if not isinstance(body, dict) or set(body) != {"path"}:
                    return _error(400, "BAD_REQUEST")
                selected = body["path"]
                if selected is not None and not isinstance(selected, str):
                    return _error(400, "BAD_REQUEST")
            except (ValueError, RecursionError):
                return _error(400, "BAD_REQUEST")

            def work() -> Response:
                if not self._alive(session.session_id):
                    return _error(401, "NO_SESSION")
                try:
                    models.change(selected, native_lease(session.session_id))
                except TranscriptionRefused as exc:
                    status = 401 if exc.code == "NO_SESSION" else 409
                    return _error(status, exc.code)
                return JSONResponse({"ok": True})

            return await run_in_threadpool(work)

        routes.append(Route(NATIVE_MODEL_PATH, choose_model, methods=["POST"]))
        return routes
