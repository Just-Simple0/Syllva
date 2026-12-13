"""Real AAC container decoding, with a deterministic speech engine only."""

from __future__ import annotations

import io
import os
from urllib.parse import quote

import pytest
from test_v2_ui_transcription import PATH, audio, finished, login  # noqa: F401 - fixture import

from syllva import stt_local

pytestmark = pytest.mark.contract


def _av():
    try:
        import av
    except ImportError:
        if os.environ.get("SYLLVA_TEST_M4A") == "1":
            pytest.fail("M4A acceptance requires PyAV")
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


def test_m4a_http_preview_requires_explicit_import(audio):  # noqa: F811 - fixture injection
    raw = _make_aac()  # Skip before any decoder requests if absent; the dedicated CI job requires it.
    app, sessions, provider, db = audio
    provider.expected_frames = stt_local.read_audio_stream(io.BytesIO(raw), ".m4a").frames
    primary, other = login(app, sessions, "main"), login(app, sessions, "other")

    def send(payload: bytes, name: str):
        return primary.post(PATH, content=payload, headers={
            "X-Syllva-Filename": quote(name), "Content-Type": "application/octet-stream",
        })

    assert send(b"not audio", "fixture.mp3").status_code == 400
    invalid = send(b"not audio", "fixture.m4a")
    invalid_path = PATH + "/" + invalid.json()["job_id"]
    assert finished(primary, invalid_path)["error"] == "M4A_FORMAT_UNSUPPORTED"
    assert provider.calls == 0 and primary.delete(invalid_path).status_code == 200
    reply = send(raw, "합성 강의.m4a")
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
