"""Opt-in offline speech-to-text for an existing PCM WAV, AAC M4A or MP3."""

from __future__ import annotations

import io
import json
import math
import os
import stat
import sys
import tempfile
import unicodedata
import wave
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from syllva.normalization.transcript import literalize_timestamp_brackets

RATE = 16_000
MAX_SECONDS = 120 * 60
# Separate compressed-input and decoded-time ceilings. Keep below the native relay cap.
MAX_AUDIO_BYTES = 200 * 1024 * 1024
WINDOW_SECONDS = 5 * 60
_WHISPER_TICK_FRAMES = RATE // 50
_WHISPER_TAIL_FRAMES = 3 * _WHISPER_TICK_FRAMES
MAX_MODEL_BYTES = 512 * 1024 * 1024
MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_SEGMENTS = 20_000
MAX_RESULT_CHARS = 2_000_000
LANGUAGES = ("ko", "en", "auto")
AUDIO_SUFFIXES = frozenset({".wav", ".m4a", ".mp3"})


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
    def segments(
        self, recording: Recording, *, language: str, active: Callable[[], bool] | None = None,
    ) -> Iterable[Segment]: ...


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


def _reject_additional_media(_url: str, _flags: int, _options: dict[str, str]) -> BinaryIO:
    raise OSError("external input is not allowed")


def _check_mp3(source: BinaryIO) -> None:
    """Require consecutive complete MPEG Layer III frames, not FFmpeg's best-effort resync."""
    size = source.seek(0, os.SEEK_END)
    source.seek(0)
    tag = source.read(10)
    pos = 0
    if tag.startswith(b"ID3"):
        if len(tag) != 10 or tag[3] not in (2, 3, 4) or any(b >= 128 for b in tag[6:10]):
            raise TranscriptionRefused("MP3_FORMAT_UNSUPPORTED")
        # ID3v2 synchsafe size excludes the header and optional v2.4 footer.
        pos = 10 + sum(b << shift for b, shift in zip(tag[6:10], (21, 14, 7, 0), strict=True))
        if tag[3] == 4 and tag[5] & 0x10:
            pos += 10
        if pos > MAX_METADATA_BYTES:
            raise TranscriptionRefused("MP3_FORMAT_UNSUPPORTED")

    frames = 0
    declared: int | None = None
    while pos < size:
        source.seek(pos)
        header = source.read(4)
        if size - pos == 128 and header.startswith(b"TAG"):  # trailing ID3v1
            break
        if len(header) != 4 or header[0] != 255 or header[1] & 0xE6 != 0xE2:
            raise TranscriptionRefused("MP3_FORMAT_UNSUPPORTED")
        version, bitrate, freq = (header[1] >> 3) & 3, header[2] >> 4, (header[2] >> 2) & 3
        if version == 1 or bitrate in (0, 15) or freq == 3:
            raise TranscriptionRefused("MP3_FORMAT_UNSUPPORTED")
        mpeg1 = version == 3
        kbps = ((0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320) if mpeg1
                else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))[bitrate]
        rate = (44100, 48000, 32000)[freq] // {3: 1, 2: 2, 0: 4}[version]
        length = (144000 if mpeg1 else 72000) * kbps // rate + ((header[2] >> 1) & 1)
        if pos + length > size:
            raise TranscriptionRefused("MP3_FORMAT_UNSUPPORTED")
        if frames == 0:
            # A Xing/Info frame count excludes the metadata frame itself. Check it
            # when present so truncation at a complete frame is not silent.
            mono = header[3] >> 6 == 3
            side = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
            info = source.read(length - 4)[side:side + 12]
            if len(info) == 12 and info[:4] in (b"Xing", b"Info") and info[7] & 1:
                declared = int.from_bytes(info[8:], "big")
        frames += 1
        pos += length
        # Even 48 kHz MPEG-1 / 24 kHz MPEG-2 has at most 41.67 frames/s.
        # Allow encoder delay and metadata here. Actual decoded samples decide below.
        if frames > (MAX_SECONDS + 1) * 48000 / 1152:
            raise TranscriptionRefused("AUDIO_DURATION_UNSUPPORTED")
    if frames < 2 or (declared is not None and declared != frames - 1):
        raise TranscriptionRefused("MP3_FORMAT_UNSUPPORTED")


def _read_compressed(source: BinaryIO, *, mp3: bool) -> Recording:
    kind = "MP3" if mp3 else "M4A"
    try:
        import av
    except (ImportError, OSError):
        raise TranscriptionRefused(f"{kind}_DECODER_UNAVAILABLE") from None
    if sys.byteorder != "little":  # the speech engine consumes little-endian s16
        raise TranscriptionRefused(f"{kind}_DECODER_UNAVAILABLE")
    try:
        options = {"probesize": "1048576", "analyzeduration": "1000000"}
        codecs: tuple[str, ...]
        if mp3:
            _check_mp3(source)
            codecs = ("mp3", "mp3float")
        else:
            header = source.read(12)
            if len(header) != 12 or header[4:8] != b"ftyp":
                raise TranscriptionRefused(f"{kind}_FORMAT_UNSUPPORTED")
            codecs = ("aac",)
            options.update({"enable_drefs": "0", "use_absolute_path": "0"})
        options["codec_whitelist"] = ",".join(codecs)
        source.seek(0)
        pcm = io.BytesIO()
        first_pts = None
        converter = av.AudioResampler(format="s16", layout="mono", rate=RATE)

        def add(frame: av.AudioFrame) -> None:
            nonlocal first_pts
            if frame.pts is None or frame.time_base is None or frame.time_base <= 0:
                raise TranscriptionRefused(f"{kind}_TIMELINE_UNSUPPORTED")
            timestamp = round(frame.pts * frame.time_base * RATE)
            if first_pts is None:
                first_pts = timestamp
            count = frame.samples
            gap = timestamp - first_pts - pcm.tell() // 2
            if gap < -1:
                raise TranscriptionRefused(f"{kind}_TIMELINE_UNSUPPORTED")
            # Codec/resampler PTS rounding can differ by one sample. Preserve real
            # presentation gaps so later transcript timestamps do not move earlier.
            silence = gap if gap > 1 else 0
            if pcm.tell() // 2 + silence + count > MAX_SECONDS * RATE:
                raise TranscriptionRefused("AUDIO_DURATION_UNSUPPORTED")
            raw = memoryview(frame.planes[0])[:count * 2]
            if len(raw) != count * 2:
                raise TranscriptionRefused("AUDIO_UNREADABLE")
            while silence:
                chunk = min(silence, 32_768)
                pcm.write(b"\0" * (chunk * 2))
                silence -= chunk
            pcm.write(raw)

        # Always pass the existing bounded file object, never its pathname or any URL.
        with av.open(source, mode="r", format="mp3" if mp3 else "mov", io_open=_reject_additional_media,
                     options=options, timeout=(10.0, 10.0)) as container:
            streams = container.streams
            if len(streams) != 1 or not streams.audio or streams.audio[0].codec_context.name not in codecs:
                raise TranscriptionRefused(f"{kind}_FORMAT_UNSUPPORTED")
            stream = streams.audio[0]
            # MP3 duration can be a bitrate estimate or include encoder padding.
            if (not mp3 and stream.duration is not None and stream.time_base is not None
                    and stream.duration * stream.time_base > MAX_SECONDS):
                raise TranscriptionRefused("AUDIO_DURATION_UNSUPPORTED")
            channels, rate = stream.codec_context.channels, stream.codec_context.sample_rate
            if channels not in (1, 2) or not 8_000 <= rate <= 96_000:
                raise TranscriptionRefused(f"{kind}_FORMAT_UNSUPPORTED")
            decoded = 0
            for frame in container.decode(stream):
                if frame.is_corrupt or frame.sample_rate != rate or len(frame.layout.channels) != channels:
                    raise TranscriptionRefused(f"{kind}_FORMAT_UNSUPPORTED")
                decoded += frame.samples
                # Honor the real decoded limit even when metadata is missing or inaccurate.
                if decoded > rate * MAX_SECONDS:
                    raise TranscriptionRefused("AUDIO_DURATION_UNSUPPORTED")
                for result in converter.resample(frame):
                    add(result)
            for result in converter.resample(None):
                add(result)
        if not pcm.tell():
            raise TranscriptionRefused("AUDIO_DURATION_UNSUPPORTED")
        return Recording(pcm.getvalue(), pcm.tell() // 2)
    except TranscriptionRefused:
        raise
    except Exception:  # noqa: BLE001 - decoder diagnostics may include local paths or media metadata
        raise TranscriptionRefused("AUDIO_UNREADABLE") from None


def read_audio_stream(source: BinaryIO, suffix: str) -> Recording:
    """Decode one bounded, seekable local recording from an admitted stream."""
    if suffix == ".wav":
        return read_wav_stream(source)
    if suffix in (".m4a", ".mp3"):
        return _read_compressed(source, mp3=suffix == ".mp3")
    raise TranscriptionRefused("AUDIO_FORMAT_UNSUPPORTED")


def read_audio(path: Path) -> Recording:
    suffix = path.suffix.lower()
    if suffix == ".wav":
        return read_wav(path)
    if suffix not in AUDIO_SUFFIXES:
        raise TranscriptionRefused("AUDIO_FORMAT_UNSUPPORTED")
    try:
        with _open_local(path, "AUDIO_NOT_REGULAR") as source:
            before = os.fstat(source.fileno())
            if before.st_size > MAX_AUDIO_BYTES:
                raise TranscriptionRefused("AUDIO_TOO_LARGE")
            # Snapshot before decoding so a concurrently extended file cannot escape admission.
            with tempfile.TemporaryFile(mode="w+b") as captured:
                copied = 0
                while chunk := source.read(64 * 1024):
                    copied += len(chunk)
                    if copied > before.st_size:
                        raise TranscriptionRefused("AUDIO_UNREADABLE")
                    captured.write(chunk)
                after = os.fstat(source.fileno())
                if copied != before.st_size or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
                    raise TranscriptionRefused("AUDIO_UNREADABLE")
                captured.seek(0)
                return read_audio_stream(captured, suffix)
    except OSError:
        raise TranscriptionRefused("AUDIO_UNREADABLE") from None


@contextmanager
def _model_asset(path: Path, cap: int, *, required: bool) -> Iterator[tuple[BinaryIO, int] | None]:
    with ExitStack() as stack:
        try:
            source = stack.enter_context(_open_local(path, "MODEL_ASSET_INVALID"))
        except FileNotFoundError:
            if required:
                raise TranscriptionRefused("MODEL_ASSET_MISSING") from None
            yield None
            return
        except OSError:
            raise TranscriptionRefused("MODEL_ASSET_INVALID") from None
        try:
            size = os.fstat(source.fileno()).st_size
            if not 0 < size <= cap:
                raise TranscriptionRefused("MODEL_ASSET_INVALID")
            yield source, size
        except OSError:
            raise TranscriptionRefused("MODEL_ASSET_INVALID") from None


def _asset(path: Path, cap: int, *, required: bool = True) -> bytes | None:
    with _model_asset(path, cap, required=required) as opened:
        if opened is None:
            return None
        source, size = opened
        # Passing captured bytes avoids the pinned provider's tokenizer
        # download fallback and does not give it any asset path.
        data = source.read(size + 1)
        if len(data) != size:
            raise TranscriptionRefused("MODEL_ASSET_INVALID")
        return data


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


_MODEL_FILES = (
    ("tokenizer.json", MAX_METADATA_BYTES, True), ("config.json", MAX_METADATA_BYTES, True),
    ("vocabulary.json", MAX_METADATA_BYTES, False), ("vocabulary.txt", MAX_METADATA_BYTES, False),
    ("model.bin", MAX_MODEL_BYTES, True),
)


def check_model_files(directory: Path) -> None:
    """Desktop picker preflight: narrow file shape, not model loading or inference."""
    if not directory.is_dir():
        raise TranscriptionRefused("LOCAL_MODEL_DIRECTORY_REQUIRED")
    vocabulary = False
    for key, cap, required in _MODEL_FILES:
        with _model_asset(directory / key, cap, required=required) as opened:
            vocabulary |= key.startswith("vocabulary.") and opened is not None
    if not vocabulary:
        raise TranscriptionRefused("MODEL_ASSET_MISSING")
    _preprocessor(_asset(directory / "preprocessor_config.json", MAX_METADATA_BYTES, required=False))


def _assets(directory: Path) -> dict[str, bytes]:
    if not directory.is_dir():
        raise TranscriptionRefused("LOCAL_MODEL_DIRECTORY_REQUIRED")
    assets: dict[str, bytes] = {"preprocessor_config.json": _preprocessor(
        _asset(directory / "preprocessor_config.json", MAX_METADATA_BYTES, required=False)
    )}
    for key, cap, required in _MODEL_FILES:
        data = _asset(directory / key, cap, required=required)
        if data is not None:
            assets[key] = data
    if not any(k in assets for k in ("vocabulary.json", "vocabulary.txt")):
        raise TranscriptionRefused("MODEL_ASSET_MISSING")
    return assets


class LocalWhisper:
    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def segments(
        self, recording: Recording, *, language: str, active: Callable[[], bool] | None = None,
    ) -> Iterable[Segment]:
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
            # Keep one model per job, but never allocate a lecture-sized float
            # waveform, VAD batch or spectrogram. Windows partition sample indices;
            # even a silent window advances the original clock by its full length.
            width = WINDOW_SECONDS * RATE
            pcm = memoryview(recording.pcm)
            for start in range(0, recording.frames, width):
                if active is not None and not active():
                    raise TranscriptionRefused("STT_SESSION_ENDED")
                stop = min(start + width, recording.frames)
                waveform = np.frombuffer(pcm[start * 2:stop * 2], dtype="<i2").astype(np.float32)
                waveform /= 32768
                output, info = model.transcribe(waveform, language=language if language != "auto" else None,
                                                beam_size=3, vad_filter=True, condition_on_previous_text=False)
                offset = start / RATE
                remaining = iter(output)
                for segment in remaining:
                    if active is not None and not active():
                        raise TranscriptionRefused("STT_SESSION_ENDED")
                    end = _whisper_window_end(segment.start, segment.end, stop - start, remaining, info)
                    yield Segment(offset + segment.start, offset + end, segment.text)
        except TranscriptionRefused:
            raise
        except Exception:  # noqa: BLE001 - backend diagnostics can contain text or local paths
            raise TranscriptionRefused("STT_ENGINE_FAILED") from None


def _whisper_tail_limit(frames: int, info: object) -> float:
    """Upper bound for a terminal timestamp from faster-whisper 1.2.1."""
    exact = (frames + _WHISPER_TAIL_FRAMES) / RATE
    duration = getattr(info, "duration_after_vad", None)
    if type(duration) is not float or not 0 < duration < frames / RATE:
        return exact
    speech = round(duration * RATE)
    if duration != speech / RATE:
        return exact

    # Timestamp tokens are 20 ms apart on the compressed speech clock.
    # SpeechTimestampsMap adds preceding silence, then rounds to 2 decimals.
    # Total removed samples bound that silence from above (some may trail).
    # Round only the last feasible token, never extend the raw 60 ms limit.
    ticks = (speech + _WHISPER_TAIL_FRAMES) // _WHISPER_TICK_FRAMES
    restored = ticks * _WHISPER_TICK_FRAMES + (frames - speech)
    # At half a centisecond the provider's float addition can tip either
    # way. Use the higher display value as the bound, in integer samples.
    per_centisecond = RATE // 100
    upper = (restored + per_centisecond // 2) // per_centisecond
    return max(exact, upper / 100)


def _whisper_window_end(
    start: float, end: float, frames: int, remaining: Iterator[object], info: object,
) -> float:
    """Validate one pinned-provider interval before moving it to the recording clock."""
    seconds = frames / RATE
    if type(end) in (int, float) and seconds + .05 < end <= _whisper_tail_limit(frames, info):
        exhausted = object()
        if (type(start) not in (int, float) or not 0 <= start < seconds
                or start != round(start, 2) or end != round(end, 2)
                or next(remaining, exhausted) is not exhausted):
            raise TranscriptionRefused("STT_TIMESTAMPS_INVALID")
        end = seconds
    _check_times(start, end, seconds)
    return end


def _check_times(start: float, end: float, seconds: float) -> None:
    if (type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start <= end <= seconds + .05 or start > seconds
            or not math.isfinite(start) or not math.isfinite(end)):
        raise TranscriptionRefused("STT_TIMESTAMPS_INVALID")


def render(
    recording: Recording, engine: Engine, *, language: str = "ko", active: Callable[[], bool] | None = None,
) -> str:
    if language not in LANGUAGES:
        raise TranscriptionRefused("STT_LANGUAGE_UNSUPPORTED")
    lines: dict[int, list[str]] = {}
    last_start = 0.0
    chars = 0
    segments = (engine.segments(recording, language=language) if active is None
                else engine.segments(recording, language=language, active=active))
    for index, segment in enumerate(segments, start=1):
        if index > MAX_SEGMENTS:
            raise TranscriptionRefused("TRANSCRIPT_TOO_LARGE")
        start, end = segment.start, segment.end
        _check_times(start, end, recording.seconds)
        if start < last_start or not isinstance(segment.text, str):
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
    draft = render(read_audio(input_path), engine, language=language)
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
