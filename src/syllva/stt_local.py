"""Opt-in offline speech-to-text for a user-selected PCM WAV, not a recorder."""

from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import unicodedata
import wave
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from syllva.normalization.transcript import literalize_timestamp_brackets

RATE = 16_000
MAX_SECONDS = 90 * 60
MAX_AUDIO_BYTES = MAX_SECONDS * RATE * 2 + 65_536
MAX_MODEL_BYTES = 512 * 1024 * 1024
MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_SEGMENTS = 20_000
MAX_RESULT_CHARS = 2_000_000
LANGUAGES = ("ko", "en", "auto")


class TranscriptionRefused(Exception):
    """Fixed diagnostic; never contain an input path, audio or provider message."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Recording:
    pcm: bytes
    frames: int

    @property
    def seconds(self) -> float:
        return self.frames / RATE


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    text: str


class Engine(Protocol):
    def segments(self, recording: Recording, *, language: str) -> Iterable[Segment]: ...


@contextmanager
def _open_local(path: Path, invalid: str) -> Iterator[BinaryIO]:
    if not stat.S_ISREG(path.stat().st_mode):
        raise TranscriptionRefused(invalid)
    # Non-blocking admission prevents a replaced FIFO from hanging before fstat.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with open(path, "rb", opener=lambda name, _: os.open(name, flags)) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise TranscriptionRefused(invalid)
        yield source


def read_wav(path: Path) -> Recording:
    if path.suffix.lower() != ".wav":
        raise TranscriptionRefused("WAV_REQUIRED")
    try:
        # Check the selected path first; then validate the opened file and never pass
        # a filename or URI to a media library. Symlinks to regular input files work.
        with _open_local(path, "AUDIO_NOT_REGULAR") as source:
            meta = os.fstat(source.fileno())
            if meta.st_size > MAX_AUDIO_BYTES:
                raise TranscriptionRefused("AUDIO_TOO_LARGE")
            return read_wav_stream(source)
    except OSError:
        raise TranscriptionRefused("AUDIO_UNREADABLE") from None


def read_wav_stream(source: BinaryIO) -> Recording:
    """Decode only the allowed PCM shape from an already bounded local stream."""
    try:
        with wave.open(source, "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, RATE, "NONE"):
                raise TranscriptionRefused("WAV_FORMAT_UNSUPPORTED")
            count = wav.getnframes()
            if not 0 < count <= MAX_SECONDS * RATE:
                raise TranscriptionRefused("AUDIO_DURATION_UNSUPPORTED")
            raw = wav.readframes(count)
            if len(raw) != count * 2:
                raise TranscriptionRefused("WAV_TRUNCATED")
    except (OSError, EOFError, wave.Error):
        raise TranscriptionRefused("AUDIO_UNREADABLE") from None
    return Recording(raw, count)


def _asset(path: Path, cap: int, *, required: bool = True) -> bytes | None:
    try:
        with _open_local(path, "MODEL_ASSET_INVALID") as source:
            meta = os.fstat(source.fileno())
            if not 0 < meta.st_size <= cap:
                raise TranscriptionRefused("MODEL_ASSET_INVALID")
            # Passing the captured bytes (including the tokenizer) avoids the
            # pinned provider's tokenizer download fallback and path TOCTOU.
            data = source.read(meta.st_size + 1)
            if len(data) != meta.st_size:
                raise TranscriptionRefused("MODEL_ASSET_INVALID")
            return data
    except FileNotFoundError:
        if required:
            raise TranscriptionRefused("MODEL_ASSET_MISSING") from None
        return None
    except OSError:
        raise TranscriptionRefused("MODEL_ASSET_INVALID") from None


def _preprocessor(raw: bytes | None) -> bytes:
    """Don't let a missing optional file trigger v1.2.1's working-directory fallback."""
    try:
        configured = json.loads(raw) if raw is not None else {}
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TranscriptionRefused("MODEL_PREPROCESSOR_INVALID") from None
    if not isinstance(configured, dict):
        raise TranscriptionRefused("MODEL_PREPROCESSOR_INVALID")
    fixed = {"sampling_rate": RATE, "hop_length": 160, "n_fft": 400, "chunk_length": 30}
    for name, expected in fixed.items():
        actual = configured.get(name, expected)
        if type(actual) is not int or actual != expected:
            raise TranscriptionRefused("MODEL_PREPROCESSOR_INVALID")
    features = configured.get("feature_size", 80)
    if type(features) is not int or features not in (80, 128):
        raise TranscriptionRefused("MODEL_PREPROCESSOR_INVALID")
    return json.dumps({**fixed, "feature_size": features}).encode("utf-8")


def _assets(directory: Path) -> dict[str, bytes]:
    if not directory.is_dir():
        raise TranscriptionRefused("LOCAL_MODEL_DIRECTORY_REQUIRED")
    assets: dict[str, bytes] = {}
    for key in ("tokenizer.json", "config.json"):
        data = _asset(directory / key, MAX_METADATA_BYTES)
        assert data is not None
        assets[key] = data
    assets["preprocessor_config.json"] = _preprocessor(
        _asset(directory / "preprocessor_config.json", MAX_METADATA_BYTES, required=False)
    )
    for key in ("vocabulary.json", "vocabulary.txt"):
        data = _asset(directory / key, MAX_METADATA_BYTES, required=False)
        if data is not None:
            assets[key] = data
    if not any(k in assets for k in ("vocabulary.json", "vocabulary.txt")):
        raise TranscriptionRefused("MODEL_ASSET_MISSING")
    data = _asset(directory / "model.bin", MAX_MODEL_BYTES)
    assert data is not None
    assets["model.bin"] = data
    return assets


class LocalWhisper:
    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def segments(self, recording: Recording, *, language: str) -> Iterable[Segment]:
        # Preflight local assets before importing or invoking the optional provider.
        assets = _assets(self._directory)
        try:
            from importlib.metadata import version

            if version("faster-whisper") != "1.2.1":
                raise TranscriptionRefused("STT_VERSION_UNSUPPORTED")
            import numpy as np
            from faster_whisper import WhisperModel
        except (ImportError, OSError):
            raise TranscriptionRefused("STT_DEPENDENCY_UNAVAILABLE") from None
        try:
            model = WhisperModel("syllva-local-snapshot", device="cpu", compute_type="int8",
                                 cpu_threads=2, num_workers=1, local_files_only=True, files=assets)
            if language != "en" and not model.model.is_multilingual:
                raise TranscriptionRefused("MODEL_MULTILINGUAL_REQUIRED")
            waveform = np.frombuffer(recording.pcm, dtype="<i2").astype(np.float32)
            waveform /= 32768
            output, _ = model.transcribe(waveform, language=language if language != "auto" else None,
                                         beam_size=3, vad_filter=True, condition_on_previous_text=False)
            for segment in output:
                yield Segment(segment.start, segment.end, segment.text)
        except TranscriptionRefused:
            raise
        except Exception:  # noqa: BLE001 - backend diagnostics can contain text or local paths
            raise TranscriptionRefused("STT_ENGINE_FAILED") from None


def render(recording: Recording, engine: Engine, *, language: str = "ko") -> str:
    if language not in LANGUAGES:
        raise TranscriptionRefused("STT_LANGUAGE_UNSUPPORTED")
    lines: dict[int, list[str]] = {}
    last_start = 0.0
    chars = 0
    for index, segment in enumerate(engine.segments(recording, language=language), start=1):
        if index > MAX_SEGMENTS:
            raise TranscriptionRefused("TRANSCRIPT_TOO_LARGE")
        start, end = segment.start, segment.end
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not 0 <= last_start <= start <= end <= recording.seconds + .05
                or not math.isfinite(start) or not math.isfinite(end)
                or start > recording.seconds or not isinstance(segment.text, str)):
            raise TranscriptionRefused("STT_TIMESTAMPS_INVALID")
        last_start = start
        if len(segment.text) > MAX_RESULT_CHARS:
            raise TranscriptionRefused("TRANSCRIPT_TOO_LARGE")
        # Do not allow transcript text to construct additional timestamp lines.
        clean = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in segment.text)
        clean = literalize_timestamp_brackets(" ".join(unicodedata.normalize("NFC", clean).split()))
        if not clean:
            continue
        chars += len(clean) + 14
        if chars > MAX_RESULT_CHARS:
            raise TranscriptionRefused("TRANSCRIPT_TOO_LARGE")
        lines.setdefault(int(start), []).append(clean)
    if not lines:
        raise TranscriptionRefused("NO_SPEECH")
    return "".join(f"[{second // 3600:02d}:{second // 60 % 60:02d}:{second % 60:02d}] {' '.join(parts)}\n"
                   for second, parts in lines.items())


def transcribe_file(input_path: Path, output: Path, engine: Engine, *, language: str = "ko") -> None:
    if output.suffix.lower() != ".md":
        raise TranscriptionRefused("MARKDOWN_OUTPUT_REQUIRED")
    if os.path.lexists(output):
        raise TranscriptionRefused("OUTPUT_EXISTS")
    draft = render(read_wav(input_path), engine, language=language)
    temp: str | None = None
    try:
        # No overwrite even if another process created the target after preflight.
        # Place a complete, fsynced file beside it and publish via a no-clobber link.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=output.parent, prefix=".syllva-stt-", delete=False) as handle:
            temp = handle.name
            handle.write(draft)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp, output)
    except FileExistsError:
        raise TranscriptionRefused("OUTPUT_EXISTS") from None
    except OSError:
        raise TranscriptionRefused("OUTPUT_WRITE_FAILED") from None
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass
