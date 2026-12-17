"""Issue 67: offline file-in CLI, provider boundary, and timestamped text import."""

from __future__ import annotations

import io
import json
import math
import sys
import wave
from types import SimpleNamespace

import pytest

from syllva import stt_local
from syllva.cli.main import main
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.stt_local import (
    RATE,
    LocalWhisper,
    Recording,
    Segment,
    TranscriptionRefused,
    read_wav,
    render,
    transcribe_file,
)


class Engine:
    def __init__(self, *_):
        pass

    def segments(self, recording, *, language):
        assert recording.frames == 3 * RATE and language == "ko"
        yield Segment(0.0, .2, "첫 말")
        yield Segment(0.9, 1.0, "같은 초\n계속")
        yield Segment(2.4, 2.8, "TCP")


def wav_file(path, *, rate=RATE, channels=1):
    with wave.open(str(path), "wb") as f:
        f.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        f.writeframes(b"\x00\x01" * (3 * rate * channels))
    return path


def test_user_cli_preserves_original_and_writes_existing_intake_markdown(tmp_path, monkeypatch, capsys, v2_db):
    import syllva.stt_local as stt
    source = wav_file(tmp_path / "fixture.wav")
    before = source.read_bytes()
    chosen = tmp_path / "2026.09.08_NET_2주차.md"
    monkeypatch.setattr(stt, "LocalWhisper", Engine)
    args = ["transcribe", str(source), "--model-dir", str(tmp_path), "--output", str(chosen)]
    assert main(args) == 0
    assert capsys.readouterr().out.strip() == '{"status": "written"}'
    assert source.read_bytes() == before
    assert chosen.read_text(encoding="utf-8") == "[00:00:00] 첫 말 같은 초 계속\n[00:00:02] TCP\n"
    assert main(args) == 2
    assert "OUTPUT_EXISTS" in capsys.readouterr().err

    v2_db.connection.execute("INSERT INTO courses(id,course_key,name,code,semester,created_at) "
                             "VALUES (1,'NET','Network','NET','2026-2','synthetic')")
    intake = LocalIntake(v2_db.writer(), BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir))
    candidate = intake.receive(io.BytesIO(chosen.read_bytes()), display_name=chosen.name, mime_type="text/markdown")
    result = intake.classify(candidate.candidate_id)
    assert result.state == "NEEDS_REVIEW" and result.suggestion["suggested_kind"] == "TRANSCRIPT"
    assert "CALENDAR_UNMATCHED" in result.suggestion["blockers"]


@pytest.mark.parametrize(("file", "kwargs", "reason"), [
    ("stereo.wav", {"channels": 2}, "WAV_FORMAT_UNSUPPORTED"),
    ("rate.wav", {"rate": 44_100}, "WAV_FORMAT_UNSUPPORTED"),
    ("other.mp3", {}, "WAV_REQUIRED"),
])
def test_unsupported_input_is_refused_before_engine(tmp_path, file, kwargs, reason):
    source = wav_file(tmp_path / file, **kwargs)
    with pytest.raises(TranscriptionRefused, match=reason):
        read_wav(source)


def test_truncated_recording_creates_no_output(tmp_path):
    source = wav_file(tmp_path / "fixture.wav")
    source.write_bytes(source.read_bytes()[:-10])
    output = tmp_path / "out.md"
    with pytest.raises(TranscriptionRefused, match="WAV_TRUNCATED"):
        transcribe_file(source, output, Engine())
    assert not output.exists()


@pytest.mark.parametrize("bad", [
    [Segment(0, 1, "x"), Segment(0.5, 0.2, "y")],
    [Segment(1, 1, "x"), Segment(.5, .7, "y")],
    [Segment(float("nan"), 1, "x")],
    [Segment(0, 4, "too far")],
])
def test_invalid_engine_time_never_becomes_transcript(bad):
    class Broken:
        def segments(self, recording, *, language):
            return bad
    with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
        render(Recording(b"", 3 * RATE), Broken())


def test_silent_engine_does_not_emit_an_empty_transcript(tmp_path):
    class Silent:
        def segments(self, recording, *, language):
            return iter(())
    output = tmp_path / "out.md"
    with pytest.raises(TranscriptionRefused, match="NO_SPEECH"):
        transcribe_file(wav_file(tmp_path / "fixture.wav"), output, Silent())
    assert not output.exists()


def test_missing_tokenizer_never_imports_or_falls_back_to_model_hub(tmp_path, monkeypatch):
    import builtins
    old_import = builtins.__import__

    def guard(name, *args, **kwargs):
        if name == "faster_whisper":
            pytest.fail("provider must not run if tokenizer isn't local")
        return old_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guard)
    with pytest.raises(TranscriptionRefused, match="MODEL_ASSET_MISSING"):
        list(LocalWhisper(tmp_path).segments(Recording(b"", 3 * RATE), language="ko"))


def _synthetic_provider(tmp_path, monkeypatch, *, info=None):
    import importlib.metadata

    for name in ["tokenizer.json", "config.json", "model.bin", "vocabulary.json"]:
        (tmp_path / name).write_bytes(f"fixture {name}".encode())
    monkeypatch.setattr(importlib.metadata, "version", lambda package: "1.2.1")
    array = SimpleNamespace()
    class FloatArray:
        def astype(self, kind):
            return self

        def __itruediv__(self, divisor):
            assert divisor == 32768
            return self

    windows, models = [], []

    def frombuffer(pcm, *, dtype):
        assert dtype == "<i2"
        windows.append((len(pcm) // 2, pcm[0]))
        return FloatArray()

    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace(float32=array, frombuffer=frombuffer))
    replies = []

    class Model:
        def __init__(self, model_name, **options):
            models.append(model_name)
            assert model_name == "syllva-local-snapshot"
            assert options["local_files_only"] is True
            assert sorted(options["files"]) == [
                "config.json", "model.bin", "preprocessor_config.json", "tokenizer.json", "vocabulary.json",
            ]
            config = json.loads(options["files"]["preprocessor_config.json"])
            assert config["sampling_rate"] == RATE and config["hop_length"] == 160
            assert options["files"]["tokenizer.json"] == b"fixture tokenizer.json"
            self.model = SimpleNamespace(is_multilingual=True)

        def transcribe(self, audio, **options):
            assert isinstance(audio, FloatArray) and options["language"] == "ko" and options["vad_filter"]
            return iter(replies.pop(0)), info

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model))
    return LocalWhisper(tmp_path), replies, windows, models


def test_pinned_provider_gets_local_bytes_not_paths_or_remote_ids(tmp_path, monkeypatch):
    assert 0 < stt_local.WINDOW_SECONDS <= 300
    engine, replies, windows, models = _synthetic_provider(tmp_path, monkeypatch)
    replies.append([Segment(0, 1, "Synthetic output")])
    assert render(Recording(bytes(2 * RATE), RATE), engine) == "[00:00:00] Synthetic output\n"

    monkeypatch.setattr(stt_local, "WINDOW_SECONDS", 1)
    raw = b"\x01\x00" * RATE + bytes(2 * RATE) + b"\x02\x00" * (RATE // 2)
    recording = Recording(raw, 2 * RATE + RATE // 2)
    replies.extend([[Segment(0, 1, "처음")], [], [Segment(.2, .5, "마지막")]])
    assert render(recording, engine) == "[00:00:00] 처음\n[00:00:02] 마지막\n"
    assert windows == [(RATE, 0), (RATE, 1), (RATE, 0), (RATE // 2, 2)] and len(models) == 2

    # Times valid on the full timeline but outside this particular window must fail.
    for bad in (Segment(-.1, .1, "negative"), Segment(.5, 1.1, "overrun")):
        replies.extend([[Segment(0, .5, "처음")], [bad]])
        with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
            render(recording, engine)

    # Revoked session in a silent window: no later inference, no partial draft.
    replies.extend([[Segment(0, .5, "처음")], []])
    with pytest.raises(TranscriptionRefused, match="STT_SESSION_ENDED"):
        render(recording, engine, active=lambda: bool(replies))


def test_pinned_window_tail_preserves_absolute_start_and_next_window(tmp_path, monkeypatch):
    engine, replies, _, _ = _synthetic_provider(tmp_path, monkeypatch)
    frames = 3301 * RATE
    recording = Recording(bytes(2 * frames), frames)
    tail = Segment(296.06, 300.06, "끝")
    # Ten silent windows, one full window and the next window's first second.
    windows = [[] for _ in range(10)] + [[tail], [Segment(0, .8, "다음")]]
    replies.extend(windows)
    assert list(engine.segments(recording, language="ko")) == [
        Segment(3296.06, 3300, "끝"), Segment(3300, 3300.8, "다음"),
    ]
    replies.extend(windows)
    assert render(recording, engine) == "[00:54:56] 끝\n[00:55:00] 다음\n"

    # The same value from an arbitrary engine is still invalid.
    with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
        render(Recording(b"", 300 * RATE), SimpleNamespace(segments=lambda *a, **kw: [tail]))


def test_pinned_tail_is_not_a_general_timestamp_tolerance(tmp_path, monkeypatch):
    engine, replies, _, _ = _synthetic_provider(tmp_path, monkeypatch)
    recording = Recording(bytes(2 * RATE), RATE)
    for bad in (
        [Segment(.5, math.nextafter(1.06, math.inf), "beyond")], [Segment(.5, 1.07, "beyond")],
        [Segment(1, 1.06, "empty")], [Segment(1.01, 1.06, "late")],
        [Segment(-.01, 1.06, "negative")], [Segment(.6, .5, "reversed")],
        [Segment(False, 1.06, "boolean")], [Segment(.5, float("inf"), "infinite")],
        [Segment(float("nan"), 1.06, "nan")], [Segment(.5, float("nan"), "nan")],
        [Segment(.5, 1.055, "not a restored timestamp")],
        [Segment(.5, 1.06, "not last"), Segment(.8, .9, "more")],
        [Segment(.6, .7, "earlier"), Segment(.5, 1.06, "out of order")],
    ):
        replies.append(bad)
        with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
            render(recording, engine)

    # No implicit clipping inside the existing 50 ms allowance.
    accepted = [Segment(.5, 1.05, "unchanged")]
    replies.append(accepted)
    assert list(engine.segments(recording, language="ko")) == accepted

    # Use the actual decoded sample count, not the next centisecond.
    replies.append([Segment(.5, 1.06, "one sample beyond")])
    with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
        render(Recording(recording.pcm[:-2], RATE - 1), engine)
    replies.append([Segment(.5, 1.06, "partial")])
    partial = Recording(recording.pcm + bytes(2), RATE + 1)
    assert list(engine.segments(partial, language="ko")) == [Segment(.5, partial.seconds, "partial")]


def test_pinned_vad_tail_must_fit_before_centisecond_rounding(tmp_path, monkeypatch):
    info = SimpleNamespace(duration_after_vad=1.0015)
    engine, replies, _, _ = _synthetic_provider(tmp_path, monkeypatch, info=info)
    # A VAD cut of 256 frames shifts the final 1.06 s token to 1.076 s:
    # 58.5 ms past the PCM, displayed as 1.08 s (62.5 ms past it).
    frames = 16_280
    recording = Recording(bytes(2 * frames), frames)
    first, tail = Segment(.02, .52, "하나"), Segment(.52, 1.08, "둘")
    replies.append([first, tail])
    assert list(engine.segments(recording, language="ko")) == [
        first, Segment(.52, recording.seconds, "둘"),
    ]
    replies.append([first, tail])
    assert render(recording, engine) == "[00:00:00] 하나 둘\n"

    for bad in (
        [Segment(.52, 1.09, "later")], [Segment(.52, 1.079, "off grid")],
        [Segment(.521, 1.08, "off grid")], [Segment(1.02, 1.08, "late")],
        [tail, Segment(.6, .7, "not last")], [Segment(.6, .7, "reversed"), tail],
    ):
        replies.append(bad)
        with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
            render(recording, engine)
    with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
        render(recording, SimpleNamespace(segments=lambda *a, **kw: [first, tail]))

    replies.append([first, tail])
    active = iter([True, True, False])
    with pytest.raises(TranscriptionRefused, match="STT_SESSION_ENDED"):
        render(recording, engine, active=lambda: next(active))

    # An absent or untrimmed VAD clock cannot justify a rounded extension.
    for value in (None, recording.seconds, True, math.nan, math.inf, 1.001501):
        info.duration_after_vad = value
        replies.append([tail])
        with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
            render(recording, engine)

    # Holding the VAD cut fixed, 1.076 s is exactly at the raw limit
    # for 16,256 frames. One sample less fails even though both round up.
    info.duration_after_vad = 1.0
    replies.append([tail])
    assert render(Recording(bytes(2 * 16_256), 16_256), engine) == "[00:00:00] 둘\n"
    info.duration_after_vad = (RATE - 1) / RATE
    replies.append([tail])
    with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
        render(Recording(bytes(2 * 16_255), 16_255), engine)


def test_pinned_vad_half_centisecond_display_bound(tmp_path, monkeypatch):
    info = SimpleNamespace(duration_after_vad=4160 / RATE)
    engine, replies, _, _ = _synthetic_provider(tmp_path, monkeypatch, info=info)
    # SpeechTimestampsMap rounds the sum, not the combined frame count:
    # .32 + .025 can display as .35 even though round(5520 / RATE, 2) is .34.
    assert round(16 * .02 + 400 / RATE, 2) == .35
    for cut in (399, 400, 401):
        frames = 4160 + cut
        recording = Recording(bytes(2 * frames), frames)
        replies.append([Segment(.1, .35, "끝")])
        if cut < 400:
            with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
                render(recording, engine)
        else:
            assert list(engine.segments(recording, language="ko")) == [
                Segment(.1, recording.seconds, "끝"),
            ]
        replies.append([Segment(.1, .36, "later")])
        with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
            render(recording, engine)


def test_upstream_vad_rounds_before_tail_validation(tmp_path, monkeypatch):
    pytest.importorskip("faster_whisper")
    from faster_whisper.transcribe import restore_speech_timestamps

    info = SimpleNamespace(duration_after_vad=1.0)
    engine, replies, _, _ = _synthetic_provider(tmp_path, monkeypatch, info=info)
    for cut, displayed in ((256, 1.08), (512, 1.09)):  # 1.076 rounds up; 1.092 rounds down.
        frames = RATE + cut
        recording = Recording(bytes(2 * frames), frames)
        raw = SimpleNamespace(start=.5, end=1.06, words=None, text="합성")
        restored, = restore_speech_timestamps([raw], [{"start": cut, "end": frames}], RATE)
        assert restored.end == displayed
        replies.append([restored])
        assert list(engine.segments(recording, language="ko")) == [
            Segment(restored.start, recording.seconds, "합성"),
        ]
        replies.append([Segment(restored.start, round(displayed + .01, 2), "later")])
        with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
            render(recording, engine)


def test_upstream_whisper_timestamp_token_in_padded_tail(tmp_path, monkeypatch):
    # Optional transcription extra, no model weights, audio or network required.
    fw = pytest.importorskip("faster_whisper")
    from faster_whisper.transcribe import restore_speech_timestamps

    # A 300 s input with 4 s removed by VAD: a 26 s tail is padded to 30 s
    # for decoding. The last timestamp token refers to 26.06 s of that tail.
    clock, tokenizer = SimpleNamespace(time_precision=.02, input_stride=2), SimpleNamespace(timestamp_begin=1000)
    raw, _, _ = fw.WhisperModel._split_segments_by_timestamps(
        clock, tokenizer, [1000, 7, 1100, 2103, 8, 2303], 270., 2600, 26., 27000,
    )
    chunks = [{"start": 0, "end": 100 * RATE}, {"start": 104 * RATE, "end": 300 * RATE}]
    segments = [SimpleNamespace(**part, words=None, text="합성") for part in raw]
    restored = list(restore_speech_timestamps(segments, chunks, RATE))
    assert (restored[-1].start, restored[-1].end) == (296.06, 300.06)
    engine, replies, _, _ = _synthetic_provider(tmp_path, monkeypatch)
    replies.append(restored)
    assert render(Recording(bytes(600 * RATE), 300 * RATE), engine) == "[00:04:34] 합성\n[00:04:56] 합성\n"


def test_late_destination_conflict_does_not_overwrite(tmp_path):
    class Conflicting:
        def segments(self, recording, *, language):
            output.write_text("previous content", encoding="utf-8")
            yield Segment(0, 1, "Synthetic output")

    output = tmp_path / "out.md"
    with pytest.raises(TranscriptionRefused, match="OUTPUT_EXISTS"):
        transcribe_file(wav_file(tmp_path / "fixture.wav"), output, Conflicting())
    assert output.read_text(encoding="utf-8") == "previous content"
    assert not list(tmp_path.glob(".syllva-stt-*"))


def test_selected_model_with_incompatible_audio_clock_is_refused(tmp_path):
    for name in ["tokenizer.json", "config.json", "model.bin", "vocabulary.json"]:
        (tmp_path / name).write_bytes(f"fixture {name}".encode())
    (tmp_path / "preprocessor_config.json").write_text('{"sampling_rate": 8000}', encoding="utf-8")
    with pytest.raises(TranscriptionRefused, match="MODEL_PREPROCESSOR_INVALID"):
        list(LocalWhisper(tmp_path).segments(Recording(b"", RATE), language="ko"))


def test_model_prose_cannot_forge_an_extra_imported_locator():
    from syllva.normalization.transcript import extract_timestamp_marks

    class Brackets:
        def segments(self, recording, *, language):
            yield Segment(0, 1, "Example (1:23) 【00:08:52】 or [1x:02:03] incomplete [11:11")
            yield Segment(2, 3, "Valid speech.")

    body = render(Recording(b"", 3 * RATE), Brackets())
    marks, partial = extract_timestamp_marks(body)
    assert [m.start_seconds for m in marks] == [0, 2] and not partial
    assert "Example （1:23） 〔00:08:52〕" in body
