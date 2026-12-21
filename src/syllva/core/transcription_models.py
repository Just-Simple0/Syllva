"""Local model selection; only the native desktop can change the preference."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import threading
from contextlib import AbstractContextManager
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from pathlib import Path, PureWindowsPath

from syllva.buzz_manifest import mac_model_root, model_directory, validate_model
from syllva.core.speech_model_provisioning import SpeechModelProvisioner
from syllva.core.speech_model_setup import FixedModelSetup
from syllva.stt_local import Engine, LocalWhisper, TranscriptionRefused, check_model_files
from syllva.stt_mlx import BuzzWhisper, fixed_bundle, gpu_self_check, runtime_supported

MAX_PATH_CHARS = 4096
_WINDOWS_EXTENDED_PREFIX = chr(92) * 2 + "?" + chr(92)
_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", re.IGNORECASE)
# Escaped JSON may be longer than the native string (including Windows separators).
MAX_PREFERENCE_BYTES = 32 * 1024


def _available() -> bool:
    try:
        # PyInstaller can copy dist-info for an excluded module when tracing a
        # metadata lookup. Confirm the importable runtime, not metadata alone.
        return version("faster-whisper") == "1.2.1" and all(
            find_spec(name) is not None
            for name in ("faster_whisper", "av", "ctranslate2", "numpy", "onnxruntime", "tokenizers")
        )
    except (OSError, ImportError, ValueError, PackageNotFoundError):
        return False


def _windows_folder(raw: str) -> bool:
    ordinary = raw[4:] if raw.startswith(_WINDOWS_EXTENDED_PREFIX) else raw
    # No UNC shares, DOS devices, ADS or drive-relative paths. Preserve the
    # extended-length prefix when opening the validated path on Windows.
    return (
        re.match(r"^[a-zA-Z]:[\\/]", ordinary) is not None
        and ":" not in ordinary[2:]
        and all(not part.endswith((".", " ")) and not _WINDOWS_DEVICE.fullmatch(part.split(".")[0].rstrip())
                for part in PureWindowsPath(ordinary).parts[1:])
    )


def _local_path(raw: str) -> Path:
    # Do not convert to a URL, expand shell syntax, or accept a Windows
    # network/device namespace. The native picker supplies the actual spelling.
    if not 0 < len(raw) <= MAX_PATH_CHARS or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise TranscriptionRefused("MODEL_PATH_UNSUPPORTED")
    try:
        raw.encode("utf-8")  # refuse ill-formed Unicode, never lossy-replace it
    except UnicodeError:
        raise TranscriptionRefused("MODEL_PATH_UNSUPPORTED") from None
    if os.name == "nt" and not _windows_folder(raw):
        raise TranscriptionRefused("MODEL_PATH_UNSUPPORTED")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or (os.name != "nt" and raw.startswith("//")):
        raise TranscriptionRefused("MODEL_PATH_UNSUPPORTED")
    return path


class TranscriptionModels:
    def __init__(self, root: Path, *, env_model: str | None) -> None:
        self._path = root / "transcription-model.json"
        self._lock = threading.Lock()
        self._attempt = 0
        self._env = bool(env_model)
        self._fixed = fixed_bundle()
        self._runtime = runtime_supported() if self._fixed else _available()
        self._engine: Engine | None = None
        self._state = "RUNTIME_UNAVAILABLE"
        self._fixed_check_running = False
        self.setup = FixedModelSetup(
            SpeechModelProvisioner(mac_model_root(Path.home()), runtime_available=gpu_self_check),
            lambda: self.snapshot()[1], self.refresh_fixed, self._refuse_fixed_use,
        ) if self._fixed else None
        if not self._runtime:
            return
        if self._fixed:
            self.refresh_fixed()
            return
        if env_model:
            # Keep the developer override and its existing admission semantics.
            self._state = "ENV_MODEL_INVALID"
            path = Path(env_model)
            try:
                if path.is_absolute() and path.is_dir():
                    self._engine, self._state = LocalWhisper(path), "ENV_MODEL"
            except (OSError, ValueError):
                pass
            return
        self._state = "MODEL_NOT_SET"
        try:
            saved = self._load()
            if saved is not None:
                path = _local_path(saved)
                check_model_files(path)
                self._engine, self._state = LocalWhisper(path), "SAVED_MODEL"
        except (OSError, ValueError, TypeError, RecursionError, TranscriptionRefused):
            self._state = "SAVED_MODEL_INVALID"

    def _refuse_fixed_use(self, missing: bool) -> None:
        """A cached READY verdict is not an admission lease after an external change."""
        with self._lock:
            if self._state == "FIXED_MODEL_READY":
                self._attempt += 1
                self._engine = None
                self._state = "FIXED_MODEL_MISSING" if missing else "FIXED_MODEL_INVALID"

    def refresh_fixed(self) -> None:
        """Called after atomic installation/removal, not on a renderer poll."""
        if not (self._fixed and self._runtime):
            return
        with self._lock:
            self._attempt += 1
            self._state, self._engine = "FIXED_MODEL_CHECKING", None
            if self._fixed_check_running:
                return
            self._fixed_check_running = True
        # Never block app startup or other library functions on the file hash.
        path = model_directory(mac_model_root(Path.home()))
        threading.Thread(target=self._start_fixed_check, args=(path,), name="syllva-model-check", daemon=True).start()

    def _start_fixed_check(self, path: Path) -> None:
        if self.setup is not None:
            self.setup.read_hint_once()
        self._check_fixed(path)

    def _check_fixed(self, path: Path) -> None:
        while True:
            with self._lock:
                attempt = self._attempt
            # A missing asset isn't an invitation to download 1.65 GB onto a
            # Mac that cannot use it. Check the real packaged GPU offline first.
            engine = None
            if not gpu_self_check():
                state = "RUNTIME_UNAVAILABLE"
            else:
                try:
                    validate_model(path)
                    state, engine = "FIXED_MODEL_READY", BuzzWhisper(path, on_assets_changed=self.refresh_fixed)
                except TranscriptionRefused as refusal:
                    state = "FIXED_MODEL_MISSING" if refusal.code == "MODEL_ASSET_MISSING" else "FIXED_MODEL_INVALID"
            with self._lock:
                if attempt != self._attempt:
                    continue  # An install/delete happened mid-check; do not publish a stale result.
                self._state, self._engine = state, engine
                self._fixed_check_running = False
                return

    def blocks_handoff(self) -> bool:
        # Setup starts a fixed-check before retiring; don't invert its lock order.
        if self.setup is not None and self.setup.running:
            return True
        with self._lock:
            return self._fixed_check_running

    def snapshot(self) -> tuple[Engine | None, str]:
        with self._lock:
            return self._engine, self._state

    def _load(self) -> str | None:
        try:
            before = self._path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("invalid model preference")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with open(self._path, "rb", opener=lambda name, _: os.open(name, flags)) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, info) or not 0 < info.st_size <= MAX_PREFERENCE_BYTES:
                raise ValueError("invalid model preference")
            data = source.read(MAX_PREFERENCE_BYTES + 1)
        if len(data) > MAX_PREFERENCE_BYTES:
            raise ValueError("invalid model preference")
        value = json.loads(data)
        if not isinstance(value, str):
            raise TypeError("invalid model preference")
        return value

    def _save(self, selected: Path | None) -> None:
        if selected is None:
            self._path.unlink(missing_ok=True)
            return
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=self._path.parent / "tmp", prefix=".stt-model-", delete=False) as stream:
                staging = stream.name
                stream.write(json.dumps(str(selected), ensure_ascii=False).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, self._path)
            staging = None
        finally:
            if staging is not None:
                Path(staging).unlink(missing_ok=True)

    def change(self, raw: str | None, lease: AbstractContextManager[bool]) -> None:
        if self._fixed:
            raise TranscriptionRefused("FIXED_MODEL_MANAGED")
        if self._env:
            raise TranscriptionRefused("ENV_MODEL_OVERRIDE")
        if raw is not None and not self._runtime:
            raise TranscriptionRefused("RUNTIME_UNAVAILABLE")

        with self._lock:
            self._attempt += 1
            attempt = self._attempt
        # Preflight disk I/O before taking the short session lease. A revoked
        # window must not save its selection when the picker or check finishes.
        selected = None
        replacement: Engine | None = None
        if raw is not None:
            selected = _local_path(raw)
            try:
                check_model_files(selected)
            except (OSError, ValueError):
                raise TranscriptionRefused("MODEL_ASSET_INVALID") from None
            replacement = LocalWhisper(selected)
        with self._lock, lease as live:
            if not live:
                raise TranscriptionRefused("NO_SESSION")
            # A slow preflight can outlive the native request timeout. Only the
            # newest model-setting attempt may publish, even in that case.
            if attempt != self._attempt:
                raise TranscriptionRefused("MODEL_SELECTION_SUPERSEDED")
            try:
                self._save(selected)
            except OSError:
                raise TranscriptionRefused("MODEL_SETTINGS_UNWRITABLE") from None
            self._engine = replacement
            self._state = ("SAVED_MODEL" if replacement is not None else
                           "MODEL_NOT_SET" if self._runtime else "RUNTIME_UNAVAILABLE")
