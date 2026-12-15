"""Check frozen local transcription dependencies without loading speech weights."""

from __future__ import annotations

import io


def _check() -> None:
    import av
    import ctranslate2
    import numpy as np
    from faster_whisper import WhisperModel
    from faster_whisper.vad import get_vad_model
    from tokenizers import Tokenizer

    from syllva.stt_local import RATE, read_audio_stream

    if not callable(WhisperModel) or not callable(Tokenizer):
        raise TypeError("incomplete speech runtime")
    if "int8" not in ctranslate2.get_supported_compute_types("cpu"):
        raise RuntimeError("missing CPU int8 support")

    # Load and execute the bundled VAD graph, not a downloaded speech model.
    scores = get_vad_model()(np.zeros(512, dtype=np.float32))
    if scores.size != 1 or not np.isfinite(scores).all():
        raise RuntimeError("unexpected VAD output")

    target = io.BytesIO()
    with av.open(target, mode="w", format="ipod") as container:
        stream = container.add_stream("aac", rate=48000)
        stream.codec_context.layout = "mono"
        for offset in range(0, 48000, 960):
            frame = av.AudioFrame(format="s16", layout="mono", samples=960)
            frame.sample_rate, frame.pts = 48000, offset
            frame.planes[0].update(b"\x10\x00" * frame.samples)
            container.mux(stream.encode(frame))
        container.mux(stream.encode(None))
    decoded = read_audio_stream(io.BytesIO(target.getvalue()), ".m4a")
    if not RATE <= decoded.frames < RATE + 500 or not any(decoded.pcm):
        raise RuntimeError("unexpected decoded AAC")

    # MPEG-2 Layer III, 64 kbps, 16 kHz mono, 576 silent samples per frame.
    # A synthetic stream avoids requiring an encoder in the end-user bundle.
    silent_mp3 = (b"\xff\xf3\x88\xc0" + bytes(284)) * 25
    decoded = read_audio_stream(io.BytesIO(silent_mp3), ".mp3")
    if decoded.frames != 25 * 576 or decoded.pcm != bytes(25 * 576 * 2):
        raise RuntimeError("unexpected decoded MP3")


def self_check() -> dict[str, bool | str]:
    try:
        _check()
    except Exception as exc:  # noqa: BLE001 - report no user data or local paths
        return {"ok": False, "detail": type(exc).__name__}
    return {"ok": True, "detail": "CPU int8, tokenizer, local VAD, AAC and MP3 decode"}
