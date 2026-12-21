"""Process-owned, consent-only setup of the desktop's fixed speech model."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import ExitStack
from typing import TypedDict, TypeVar

from syllva.buzz_manifest import FILES
from syllva.core.speech_model_provisioning import ProvisionError, SpeechModelProvisioner

T = TypeVar("T")


class SetupView(TypedDict):
    state: str
    version: int
    received_bytes: int
    total_bytes: int
    error: str | None


_KNOWN_ERRORS = frozenset({
    "BUSY", "CACHE_UNAVAILABLE", "CLEANUP_CHANGED", "CLEANUP_PENDING", "DOWNLOAD_FAILED", "INSUFFICIENT_SPACE",
    "INTEGRITY_FAILED", "RUNTIME_UNAVAILABLE", "TRANSPORT_BUSY", "UNSAFE_CACHE", "UNSUPPORTED",
})


class FixedModelSetup:
    """Only action('install'/'retry') may start a download. Polls read RAM only."""

    def __init__(self, service: SpeechModelProvisioner, model_state: Callable[[], str],
                 refresh: Callable[[], None], refuse_use: Callable[[bool], None]) -> None:
        self._service = service
        self._model_state = model_state
        self._refresh = refresh
        self._refuse_use = refuse_use
        self._lock = threading.Lock()
        self._total = sum(size for _, size, _ in FILES)
        self._received = 0
        self._version = 0
        self._phase = "IDLE"
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._closed = False
        self._deferred = False
        self._cleanup_pending = False
        self._hint_loaded = False

    def read_hint_once(self) -> None:
        """Called by the off-thread startup check, never by a status poll."""
        with self._lock:
            if self._hint_loaded:
                return
        deferred = self._service.is_deferred()
        cleanup = self._service.has_cleanup()
        with self._lock:
            if not self._hint_loaded:
                self._hint_loaded, self._deferred, self._cleanup_pending = True, deferred, cleanup

    def _state(self, model: str) -> str:
        if self._phase == "REMOVE_FAILED" and model == "FIXED_MODEL_READY":
            return "REMOVE_FAILED"
        if self._phase in ("DOWNLOADING", "CANCELLING", "DEFERRING", "REMOVING"):
            if self._phase == "DOWNLOADING" and self._received == self._total:
                return "VERIFYING"
            return self._phase
        if self._cleanup_pending:
            return "CLEANUP_REQUIRED"
        if model == "FIXED_MODEL_CHECKING":
            return "CHECKING"
        if model == "FIXED_MODEL_READY":
            return "READY"
        if model not in ("FIXED_MODEL_MISSING", "FIXED_MODEL_INVALID"):
            return "UNAVAILABLE"
        if self._phase in ("FAILED", "CANCELLED"):
            return self._phase
        if self._deferred:
            return "DEFERRED"
        return "INVALID" if model == "FIXED_MODEL_INVALID" else "MISSING"

    def view(self, model_snapshot: Callable[[], tuple[T, str]]) -> tuple[T, str, SetupView]:
        # Use the same setup->model lock order as action(). In particular,
        # never combine a pre-publish MISSING snapshot with a completed worker's
        # new IDLE/version: the UI would wrongly stop polling instead of converging.
        with self._lock:
            engine, model = model_snapshot()
            state = self._state(model)
            return engine, model, {"state": state, "version": self._version, "received_bytes": self._received,
                                   "total_bytes": self._total, "error": self._error if state in {"FAILED", "REMOVE_FAILED", "CLEANUP_REQUIRED"} else None}

    def acquire_use(self) -> ExitStack:
        """Admission and removal use the same lock order; no gap before upload."""
        with self._lock:
            if self._closed or self._phase == "REMOVING":
                raise ProvisionError("BUSY")
            if self._model_state() != "FIXED_MODEL_READY":
                raise ProvisionError("CACHE_UNAVAILABLE")
            stack = ExitStack()
            try:
                stack.enter_context(self._service.use_model())
            except ProvisionError as exc:
                if exc.code != "BUSY":
                    # A byte-valid model can still have an unsafe containing directory.
                    # Do not re-advertise that old engine after a failed admission.
                    self._refuse_use(exc.code == "CACHE_MISSING")
                    self._version += 1
                raise
            return stack

    def action(self, action: str, version: int) -> None:
        """Admit a short mutation; its worker lives across window/session replacement."""
        with self._lock:
            if self._closed or version != self._version:
                raise ProvisionError("SETUP_CHANGED")
            model = self._model_state()
            state = self._state(model)
            if action == "cancel" and state in {"DOWNLOADING", "VERIFYING"}:
                self._phase = "CANCELLING"
                self._version += 1
                self._stop.set()
                return
            allowed = (action == "skip" and state in {"MISSING", "INVALID", "FAILED", "CANCELLED"}
                       or action == "install" and state in {"MISSING", "INVALID", "DEFERRED"}
                       or action == "retry" and state in {"FAILED", "CANCELLED"}
                       or action == "cleanup" and state == "CLEANUP_REQUIRED"
                       or action == "remove" and model == "FIXED_MODEL_READY" and state in {"READY", "REMOVE_FAILED"})
            if self._thread is not None or not allowed:
                raise ProvisionError("SETUP_CHANGED")
            self._phase = {"skip": "DEFERRING", "remove": "REMOVING", "cleanup": "REMOVING"}.get(action, "DOWNLOADING")
            self._received, self._error = 0, None
            self._version += 1
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._work, args=(action, self._stop),
                                            name="syllva-model-setup", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                self._thread = None
                self._phase, self._error = "FAILED", "CACHE_UNAVAILABLE"
                raise ProvisionError("CACHE_UNAVAILABLE") from None

    def _progress(self, received: int, total: int) -> None:
        with self._lock:
            if total == self._total and self._received <= received <= total:
                self._received = received

    def _work(self, action: str, stop: threading.Event) -> None:
        error = None
        try:
            if action == "skip":
                self._service.defer()
            elif action in {"remove", "cleanup"}:
                try:
                    if action == "remove":
                        self._service.remove()
                    else:
                        self._service.retry_cleanup()
                finally:
                    # Never leave an old READY snapshot after another Core
                    # removed or someone changed the cache.
                    self._refresh()
            else:
                self._service.install(cancelled=stop.is_set, progress=self._progress)
                # Even when cancel arrived just after publish, the true verified result wins.
                # Rechecks the packaged manifest and GPU before advertising a future engine.
                self._refresh()
        except ProvisionError as exc:
            error = exc.code if exc.code in _KNOWN_ERRORS or exc.code == "CANCELLED" else "DOWNLOAD_FAILED"
        except Exception:  # noqa: BLE001 - native/OS messages may expose paths / endpoints
            error = "CACHE_UNAVAILABLE"
        finally:
            # A storage failure can interrupt a rollback too. Inspect only the
            # known retired slot off-thread, never report completion if it remains.
            retained = action in {"remove", "cleanup"} and error is not None and self._service.has_cleanup()
            with self._lock:
                self._thread = None
                self._version += 1
                self._phase = "CANCELLED" if error == "CANCELLED" else "FAILED" if error else "IDLE"
                self._error = error
                if retained or error in {"CLEANUP_CHANGED", "CLEANUP_PENDING"} or (action == "cleanup" and error):
                    self._cleanup_pending = True
                elif action in {"remove", "cleanup"} and not error:
                    self._cleanup_pending = False
                if action == "remove" and error and not self._cleanup_pending:
                    self._phase = "REMOVE_FAILED"
                if action in {"skip", "remove", "cleanup"} and not error:
                    self._hint_loaded = self._deferred = True

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None

    def close(self) -> None:
        """Don't admit work at shutdown; an interrupted staging tree is never a model."""
        with self._lock:
            self._closed = True
            self._stop.set()
            worker = self._thread
        if worker is not None:
            worker.join(timeout=2)
