"""Real AAC/MP3 decoding, with a deterministic speech engine only."""

from __future__ import annotations

import io
import os
import time
from urllib.parse import quote

import pytest
from test_v2_ui_transcription import PATH, audio, finished, login  # noqa: F401 - fixture import

from syllva import stt_local
from syllva.cli.main import main
from syllva.library.blobs import BlobStore

pytestmark = pytest.mark.contract


def _av():
    try:
        import av
    except ImportError:
        if os.environ.get("SYLLVA_TEST_M4A") == "1":
            pytest.fail("M4A and MP3 acceptance requires PyAV")
        pytest.skip("optional local audio decoder not installed")
    return av


def _make_aac(*, gap_seconds: int = 0) -> bytes:
    av = _av()
    target = io.BytesIO()
    with av.open(target, mode="w", format="ipod") as container:
        stream = container.add_stream("aac", rate=48000)
        stream.codec_context.layout = "stereo"
        for offset in range(0, 48000, 960):
            frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
            frame.sample_rate, frame.pts = 48000, offset + (gap_seconds * 48000 if offset >= 24000 else 0)
            frame.planes[0].update(b"\x10\x00" * (960 * 2))
            container.mux(stream.encode(frame))
        container.mux(stream.encode(None))
    return target.getvalue()


def test_read_m4a_and_refuse_other_format_and_duration(tmp_path, monkeypatch):
    raw = _make_aac()
    source = tmp_path / "synthetic.M4A"
    source.write_bytes(raw)
    recording = stt_local.read_audio(source)
    assert 16000 <= recording.frames < 16500 and len(recording.pcm) == recording.frames * 2
    assert any(recording.pcm), "the decoded recording should not be all silence"
    with pytest.raises(stt_local.TranscriptionRefused, match="M4A_FORMAT_UNSUPPORTED"):
        stt_local.read_audio_stream(io.BytesIO(b"RIFF pretend wav"), ".m4a")
    with pytest.raises(stt_local.TranscriptionRefused, match="AUDIO_UNREADABLE"):
        stt_local.read_audio_stream(io.BytesIO(raw[:40]), ".m4a")
    monkeypatch.setattr(stt_local, "MAX_SECONDS", .5)
    with pytest.raises(stt_local.TranscriptionRefused, match="AUDIO_DURATION_UNSUPPORTED"):
        stt_local.read_audio(source)
    monkeypatch.setattr(stt_local, "MAX_AUDIO_BYTES", len(raw) - 1)
    with pytest.raises(stt_local.TranscriptionRefused, match="AUDIO_TOO_LARGE"):
        stt_local.read_audio(source)


def test_m4a_preserves_a_bounded_gap_in_presentation_time(monkeypatch):
    continuous = stt_local.read_audio_stream(io.BytesIO(_make_aac()), ".m4a")
    spaced_data = _make_aac(gap_seconds=5)
    spaced = stt_local.read_audio_stream(io.BytesIO(spaced_data), ".m4a")
    assert abs(spaced.frames - continuous.frames - 5 * stt_local.RATE) <= 2
    assert spaced.pcm[2 * stt_local.RATE:10 * stt_local.RATE] == bytes(8 * stt_local.RATE)
    assert any(spaced.pcm[11 * stt_local.RATE:])
    monkeypatch.setattr(stt_local, "MAX_SECONDS", 4)
    with pytest.raises(stt_local.TranscriptionRefused, match="AUDIO_DURATION_UNSUPPORTED"):
        stt_local.read_audio_stream(io.BytesIO(spaced_data), ".m4a")


def _make_mp3() -> bytes:
    av = _av()
    target = io.BytesIO()
    with av.open(target, mode="w", format="mp3") as container:
        stream = container.add_stream("libmp3lame", rate=44100)
        stream.codec_context.layout = "stereo"
        frame = av.AudioFrame(format="s16", layout="stereo", samples=44100)
        frame.sample_rate = 44100
        frame.planes[0].update(b"\x10\x00" * (44100 * 2))
        container.mux(stream.encode(frame))
        container.mux(stream.encode(None))
    return target.getvalue()


@pytest.mark.parametrize("suffix", [".m4a", ".mp3"])
def test_audio_http_preview_requires_explicit_import(audio, suffix):  # noqa: F811 - fixture injection
    raw = _make_aac() if suffix == ".m4a" else _make_mp3()
    app, sessions, provider, db = audio
    provider.expected_frames = stt_local.read_audio_stream(io.BytesIO(raw), suffix).frames
    primary, other = login(app, sessions, "main"), login(app, sessions, "other")

    def send(payload: bytes, name: str):
        return primary.post(PATH, content=payload, headers={
            "X-Syllva-Filename": quote(name), "Content-Type": "application/octet-stream",
        })

    assert send(b"not audio", "fixture.flac").status_code == 400
    invalid = send(b"not audio", "fixture" + suffix)
    invalid_path = PATH + "/" + invalid.json()["job_id"]
    assert finished(primary, invalid_path)["error"] == suffix[1:].upper() + "_FORMAT_UNSUPPORTED"
    assert provider.calls == 0 and primary.delete(invalid_path).status_code == 200
    reply = send(raw, "합성 강의" + suffix)
    assert reply.status_code == 202
    loc = PATH + "/" + reply.json()["job_id"]
    assert provider.active.wait(1)
    assert other.get(loc).status_code == 404
    provider.allow.set()
    draft = finished(primary, loc)
    assert draft["state"] == "READY" and draft["preview"].startswith("[00:00:00] TCP")
    assert db.connection.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 0
    item = primary.post(loc + "/import").json()
    assert item["state"] == "NEEDS_REVIEW" and item["name"] == "합성 강의 (로컬 전사).md"
    assert "LOCAL_TRANSCRIPT_REVIEW" in item["blockers"]


def test_mp3_cli_checks_bytes_before_inference_and_preserves_original(tmp_path, monkeypatch):
    raw = _make_mp3()
    source, output = tmp_path / "voice.MP3", tmp_path / "voice.md"
    source.write_bytes(raw)
    calls = []

    class Model:
        def __init__(self, _directory):
            pass

        def segments(self, recording, *, language, active=None):
            assert language == "ko" and any(recording.pcm)
            calls.append(recording.seconds)
            yield stt_local.Segment(0.1, 0.8, "합성 테스트")

    monkeypatch.setattr(stt_local, "LocalWhisper", Model)
    args = ["transcribe", str(source), "--model-dir", str(tmp_path), "--output", str(output)]
    assert main(args) == 0
    assert calls == [pytest.approx(1, abs=.05)] and source.read_bytes() == raw
    assert output.read_text(encoding="utf-8") == "[00:00:00] 합성 테스트\n"
    assert main(args) == 2
    for invalid in (b"ID3\x04\x00\x00\xff\xff\xff\xff" + raw, _make_aac(), raw[:-1], raw + b"junk"):
        with pytest.raises(stt_local.TranscriptionRefused, match="MP3_FORMAT_UNSUPPORTED"):
            stt_local.read_audio_stream(io.BytesIO(invalid), ".mp3")
    with pytest.raises(stt_local.TranscriptionRefused, match="M4A_FORMAT_UNSUPPORTED"):
        stt_local.read_audio_stream(io.BytesIO(raw), ".m4a")
    monkeypatch.setattr(stt_local, "MAX_AUDIO_BYTES", len(raw) - 1)
    with pytest.raises(stt_local.TranscriptionRefused, match="AUDIO_TOO_LARGE"):
        stt_local.read_audio(source)
    assert len(calls) == 1


def test_mp3_two_hour_http_limit_and_full_import(audio):  # noqa: F811 - fixture injection
    _av()
    app, sessions, provider, db = audio
    client = login(app, sessions, "main")
    config = client.get(PATH).json()
    assert config["max_seconds"] == 7200 and config["max_bytes"] == 200 * 1024 * 1024
    # Exactly 200,000 MPEG-2 Layer III frames, each 576 samples at 16 kHz
    # (mono, 32 kbps). The full input is 28.8 MB; no fixture on disk.
    frame = b"\xff\xf3\x48\xc0" + bytes(140)

    def speech(recording, *, language, active):
        assert active() and language == "ko" and recording.frames == 7200 * 16000
        provider.calls += 1
        yield stt_local.Segment(0, .5, "가" * 12000)
        yield stt_local.Segment(7199, 7200, "마지막")

    provider.segments = speech

    def run(count):
        reply = client.post(PATH, content=frame * count, headers={
            "X-Syllva-Filename": "lecture.MP3", "Content-Type": "application/octet-stream",
        })
        assert reply.status_code == 202
        loc = PATH + "/" + reply.json()["job_id"]
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            data = client.get(loc).json()
            if data["state"] in ("READY", "FAILED"):
                assert not list(db.layout.tmp_dir.iterdir())
                return loc, data
            time.sleep(.1)
        pytest.fail("two-hour decode did not finish")

    loc, draft = run(200000)
    assert draft["state"] == "READY" and draft["truncated"] and len(draft["preview"]) == 12000
    assert client.get("/api/intake/candidates").json()["candidates"] == []
    assert client.post(loc + "/import").json()["state"] == "NEEDS_REVIEW"
    key = db.connection.execute("SELECT blob_sha256 FROM source_versions").fetchone()[0]
    stored = BlobStore(db.layout.blobs_dir, db.layout.tmp_dir).read_bytes(key, verify=True)
    assert stored.decode("utf-8").endswith("[01:59:59] 마지막\n")
    loc, failed = run(200001)
    assert failed["error"] == "AUDIO_DURATION_UNSUPPORTED" and not failed["preview"]
    assert provider.calls == 1 and client.post(loc + "/import").status_code == 409
    assert db.connection.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0] == 1
