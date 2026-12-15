"""Issue 67: offline file-in CLI, provider boundary, and timestamped text import."""

from __future__ import annotations

import io
import json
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


def test_pinned_provider_gets_local_bytes_not_paths_or_remote_ids(tmp_path, monkeypatch):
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
    replies = [[Segment(0, 1, "Synthetic output")]]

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
            return iter(replies.pop(0)), None

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model))
    assert 0 < stt_local.WINDOW_SECONDS <= 300
    engine = LocalWhisper(tmp_path)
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
