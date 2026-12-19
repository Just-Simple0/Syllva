"""Opt-in Apple Silicon backend for one fixed, verified offline BuzzASR snapshot."""

from __future__ import annotations

import json
import math
import platform
import re
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping
from importlib.metadata import PackageNotFoundError, distribution
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from syllva.buzz_manifest import verified_assets
from syllva.stt_local import (
    RATE,
    WINDOW_SECONDS,
    Recording,
    Segment,
    TranscriptionRefused,
    _check_times,
)

PINS = {"mlx": "0.33.0", "mlx-metal": "0.33.0", "mlx-audio": "0.6.12",
        "transformers": "5.27.1", "tokenizers": "0.23.3", "numpy": "2.5.5"}
BUNDLE_MARKER = "syllva-buzz-mlx-v1"


def fixed_bundle() -> bool:
    base = getattr(sys, "_MEIPASS", None)
    return bool(base and (Path(base) / BUNDLE_MARKER).is_file())


def runtime_supported() -> bool:
    """Do not load native modules while checking ordinary app capabilities."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        return False
    try:
        os_version = tuple(int(v) for v in platform.mac_ver()[0].split(".")[:2])
        for name, pin in PINS.items():
            dist = distribution(name)
            if dist.version != pin:
                return False
            if name in ("mlx", "mlx-metal"):
                tags = re.findall(r"^Tag: \S+-macosx_(\d+)_(\d+)_arm64$", dist.read_text("WHEEL") or "", re.MULTILINE)
                if not tags or os_version < min((int(a), int(b)) for a, b in tags):
                    return False
        return True
    except (PackageNotFoundError, OSError, ValueError):
        return False


def gpu_self_check() -> bool:
    if not fixed_bundle() or not runtime_supported():
        return False
    try:
        import mlx.core as mx
        from mlx_audio.stt.models.whisper.whisper import Model
        from transformers.models.whisper.tokenization_whisper import WhisperTokenizer

        return bool(callable(Model) and callable(WhisperTokenizer) and mx.metal.is_available()
                    and mx.add(mx.array([1]), mx.array([2]), stream=mx.gpu).item() == 3)
    except Exception:  # noqa: BLE001 - no diagnostic path or user data
        return False


def _load(directory: Path):
    # Deliberately do not call a model registry, Hub.from_pretrained(repo), or run
    # a model-provided module. Instantiate the pinned Whisper class directly.
    import mlx.core as mx
    from mlx import nn
    from mlx_audio.stt.models.whisper.whisper import Model, ModelConfig
    from tqdm import tqdm
    from transformers.models.whisper.tokenization_whisper import WhisperTokenizer

    # The Core uses one local STT worker. The upstream disabled progress bar
    # otherwise creates a multiprocessing resource tracker in a frozen app.
    tqdm.set_lock(threading.RLock())
    with verified_assets(directory) as assets:
        config = json.loads(assets.metadata["config.json"])
        model = Model(ModelConfig.from_dict(config))
        weights = model.sanitize(mx.load(assets.weights, format="safetensors"))
        quantized = {key.removesuffix(".scales") for key in weights if key.endswith(".scales")}
        nn.quantize(model, group_size=64, bits=8, mode="affine",
                    class_predicate=lambda path, layer: hasattr(layer, "to_quantized") and path in quantized)
        model.load_weights(list(weights.items()), strict=True)
        del weights
        mx.eval(model.parameters())
        model.eval()
        # Same Whisper tokenizer as the reference processor; only the verified
        # small local metadata is visible to it, not an untrusted model directory.
        with tempfile.TemporaryDirectory(prefix="syllva-buzz-tokenizer-") as staging:
            local = Path(staging)
            for name, data in assets.metadata.items():
                (local / name).write_bytes(data)
            tokenizer = WhisperTokenizer.from_pretrained(staging, local_files_only=True, clean_up_tokenization_spaces=False)
        model._processor = SimpleNamespace(tokenizer=tokenizer)
    return model


# The pinned MLX Whisper decoder pads its final partial Mel context to 30 s.
# A returned segment carries the Mel seek (160 PCM samples per frame) and its
# original timestamp tokens (two Mel frames per tick). Those are a separate
# clock from the real samples; unlike faster-whisper's VAD path there is no
# removed-time map. Re-evaluate this contract before changing either pin.
_MLX_HOP = 160
_MLX_TICK = 2 * _MLX_HOP
_MLX_DECODER_TICKS = 1500
_MLX_MAX_TEXT_TOKENS = 448


def _is_padded_terminal_end(model: Any, item: Mapping[str, Any], frames: int) -> bool:
    start, end = item["start"], item["end"]
    seek, tokens, text = item.get("seek"), item.get("tokens"), item.get("text")
    if (type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start < frames / RATE < end or (type(end) is float and not math.isfinite(end))
            or type(seek) is not int or not 0 <= seek < frames // _MLX_HOP
            or type(text) is not str or not text.strip()
            or type(tokens) is not list or not 0 < len(tokens) <= _MLX_MAX_TEXT_TOKENS):
        return False

    # Only the packaged, manifest-verified tokenizer can identify the endpoint
    # tokens; a raw out-of-range time, even if on a 20 ms grid, isn't proof.
    tokenizer = getattr(getattr(model, "_processor", None), "tokenizer", None)
    token_id = getattr(tokenizer, "convert_tokens_to_ids", None)
    if not callable(token_id):
        return False
    origin = token_id("<|0.00|>")
    limit = token_id("<|30.00|>")
    if (type(origin) is not int or origin <= 0 or type(limit) is not int or limit - origin != _MLX_DECODER_TICKS
            or any(type(token) is not int or not 0 <= token <= limit for token in tokens)):
        return False
    positions = [token - origin for token in tokens if token >= origin]
    if (not positions or len(positions) == len(tokens)
            or any(b < a for a, b in pairwise(positions))):
        return False

    # mlx-audio 0.6.12 assigns seek before padding. For explicitly sliced
    # segments, start is the first timestamp; for its single-window fallback,
    # start is the seek position itself. End comes from the final timestamp.
    seek_samples = seek * _MLX_HOP
    offset = seek_samples / RATE
    step = _MLX_TICK / RATE
    end_sample = seek_samples + positions[-1] * _MLX_TICK
    return (start in (offset, offset + positions[0] * step)
            and end == offset + positions[-1] * step
            and frames <= end_sample <= seek_samples + _MLX_DECODER_TICKS * _MLX_TICK)


def _mlx_window_end(model: Any, item: Mapping[str, Any], frames: int, *, terminal: bool) -> float:
    """Convert a proven terminal padding tick to the exact real PCM endpoint."""
    start, end = item["start"], item["end"]
    seconds = frames / RATE
    if type(end) in (int, float) and end > seconds:
        # Equal sample counts also cover an exact endpoint represented one float
        # step above seconds. Neither case extends the captured audio.
        if not terminal or not _is_padded_terminal_end(model, item, frames):
            raise TranscriptionRefused("STT_TIMESTAMPS_INVALID")
        end = seconds
    _check_times(start, end, seconds)
    return float(end)


class BuzzWhisper:
    def __init__(self, directory: Path, *, on_assets_changed: Callable[[], None] | None = None) -> None:
        self._directory = directory
        self._on_assets_changed = on_assets_changed

    def segments(
        self, recording: Recording, *, language: str, active: Callable[[], bool] | None = None,
    ) -> Iterable[Segment]:
        if not runtime_supported():
            raise TranscriptionRefused("STT_DEPENDENCY_UNAVAILABLE")
        if active is not None and not active():
            raise TranscriptionRefused("STT_SESSION_ENDED")
        try:
            import mlx.core as mx
            if not mx.metal.is_available():
                raise TranscriptionRefused("STT_DEPENDENCY_UNAVAILABLE")
            with mx.stream(mx.gpu):
                # No CPU fallback: execute and synchronize a genuine GPU operation.
                probe = mx.add(mx.array([1]), mx.array([2]), stream=mx.gpu)
                if probe.item() != 3:
                    raise TranscriptionRefused("STT_DEPENDENCY_UNAVAILABLE")
                yield from self._windows(_load(self._directory), recording, language, active)
        except TranscriptionRefused as exc:
            if self._on_assets_changed and exc.code in {"MODEL_ASSET_INVALID", "MODEL_ASSET_MISSING"}:
                self._on_assets_changed()
            raise
        except (ImportError, OSError):
            raise TranscriptionRefused("STT_DEPENDENCY_UNAVAILABLE") from None
        except Exception:  # noqa: BLE001 - no local paths, transcript or provider messages
            raise TranscriptionRefused("STT_ENGINE_FAILED") from None

    @staticmethod
    def _windows(model, recording, language, active):
        import numpy as np

        width = WINDOW_SECONDS * RATE
        pcm = memoryview(recording.pcm)
        for start in range(0, recording.frames, width):
            if active is not None and not active():
                raise TranscriptionRefused("STT_SESSION_ENDED")
            stop = min(start + width, recording.frames)
            waveform = np.frombuffer(pcm[2 * start:2 * stop], dtype="<i2").astype(np.float32)
            waveform /= 32768
            result = model.generate(waveform, language=None if language == "auto" else language, task="transcribe",
                                    temperature=0.0, condition_on_previous_text=False, return_timestamps=True,
                                    word_timestamps=False, verbose=None)
            frames = stop - start
            offset, window_end, seconds = start / RATE, stop / RATE, frames / RATE
            for index, item in enumerate(result.segments, start=1):
                if active is not None and not active():
                    raise TranscriptionRefused("STT_SESSION_ENDED")
                end = _mlx_window_end(model, item, frames, terminal=index == len(result.segments))
                begin = item["start"]
                yield Segment(window_end if begin == seconds else offset + begin,
                              window_end if end == seconds else offset + end, item["text"])
