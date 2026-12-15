"""WAV → local draft → explicitly reviewed intake, through the actual HTTP boundary."""

from __future__ import annotations

import io
import threading
import time
import wave
from collections.abc import Iterator
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.state.v2.database import Database
from syllva.stt_local import Recording, Segment
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.sessions import SessionStore
from syllva.ui.transcription import TranscriptionApi

ORIGIN, URL = "syllva://localhost", "http://127.0.0.1:49152"
PATH = "/api/transcription"
pytestmark = pytest.mark.contract


class SyntheticEngine:
    def __init__(self) -> None:
        self.active = threading.Event()
        self.allow = threading.Event()
        self.calls = 0
        self.expected_frames = 16000

    def segments(self, recording: Recording, *, language: str, active=None) -> Iterator[Segment]:
        self.calls += 1
        self.active.set()
        assert self.allow.wait(4)
        assert language == "ko" and recording.frames == self.expected_frames
        yield Segment(0, .5, "TCP 연결 [00:30] <img src=x onerror=alert(1)>")


def wav_bytes(*, channels: int = 1) -> bytes:
    f = io.BytesIO()
    with wave.open(f, "wb") as writer:
        writer.setparams((channels, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\x01\x00" * 16000 * channels)
    return f.getvalue()


@pytest.fixture
def audio(v2_db: Database):
    blobs = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
    engine = SyntheticEngine()
    sessions = SessionStore()
    intake = LocalIntake(v2_db.writer(), blobs)
    library = LibraryApi(v2_db, blobs, intake, kick=lambda: intake.run_pending(), upload_limit=64 * 1024)
    app = create_app(sessions, port=49152, allowed_origins=[ORIGIN], library=library,
                     transcription=TranscriptionApi(library, sessions.alive, engine))
    yield app, sessions, engine, v2_db
    engine.allow.set()


def login(app, store: SessionStore, label: str) -> TestClient:
    client = TestClient(app, base_url=URL)
    csrf = client.post("/api/session", json={"bootstrap": store.issue_bootstrap(label)},
                       headers={"Origin": ORIGIN}).json()["csrf"]
    client.headers.update({"Origin": ORIGIN, "X-Syllva-CSRF": csrf})
    return client


def send(client: TestClient, wav: bytes | Iterator[bytes], **extra):
    return client.post(PATH, content=wav, headers={"X-Syllva-Filename": quote("네트워크.wav"),
                                                   "Content-Type": "application/octet-stream", **extra})


def finished(client: TestClient, loc: str) -> dict:
    for _ in range(100):
        status = client.get(loc).json()
        if status.get("state") in ("READY", "FAILED"):
            return status
        time.sleep(.01)
    pytest.fail("background job did not finish")


def test_background_preview_import_stays_session_bound(audio) -> None:
    app, store, provider, db = audio
    primary, secondary = login(app, store, "main"), login(app, store, "notes")
    assert send(primary, wav_bytes(), **{"X-Syllva-CSRF": "wrong"}).status_code == 403
    assert send(primary, wav_bytes(), Origin="http://foreign.invalid").status_code == 403
    assert send(TestClient(app, base_url=URL), wav_bytes(), Origin=ORIGIN).status_code == 401
    reply = send(primary, wav_bytes())
    assert reply.status_code == 202
    assert provider.active.wait(1)
    ident = reply.json()["job_id"]
    loc = PATH + "/" + ident
    assert primary.get(PATH).json()["job_id"] == ident
    assert secondary.get(PATH).json()["job_id"] is None
    assert primary.get(loc).json()["state"] == "RUNNING"
    assert secondary.get(loc).status_code == secondary.post(loc + "/import").status_code == 404
    assert send(secondary, wav_bytes()).status_code == 409
    assert primary.post(loc + "/import").status_code == 409
    provider.allow.set()
    draft = finished(primary, loc)
    assert draft["state"] == "READY" and draft["preview"].startswith("[00:00:00] TCP")
    assert "[00:30]" not in draft["preview"] and "onerror=" in draft["preview"]
    assert primary.get("/api/intake/candidates").json()["candidates"] == []
    assert db.connection.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 0
    assert primary.post(loc + "/import", headers={"X-Syllva-CSRF": ""}).status_code == 403
    item = primary.post(loc + "/import").json()
    assert item["state"] == "NEEDS_REVIEW" and item["suggested_kind"] == "TRANSCRIPT"
    assert "LOCAL_TRANSCRIPT_REVIEW" in item["blockers"]
    assert primary.post(loc + "/import").status_code == 404
    assert provider.calls == 1
    assert db.connection.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 1


def test_invalid_audio_discard_and_session_replacement(audio, monkeypatch) -> None:
    app, store, provider, _ = audio
    old = login(app, store, "main")
    from syllva.ui import http

    with monkeypatch.context() as patch:
        patch.setattr(http, "MAX_AUDIO_BYTES", 128)
        assert send(old, iter([b"x" * 80, b"x" * 80])).status_code == 413
    bad = send(old, wav_bytes(channels=2))
    loc = PATH + "/" + bad.json()["job_id"]
    assert finished(old, loc)["error"] == "WAV_FORMAT_UNSUPPORTED" and provider.calls == 0
    assert old.delete(loc).status_code == 200
    assert old.get(loc).status_code == 404
    task = send(old, wav_bytes())
    assert task.status_code == 202
    assert provider.active.wait(1)
    other = login(app, store, "main")
    provider.allow.set()
    assert old.get(PATH).status_code == 401
    assert other.get(PATH).json()["job_id"] is None
    assert other.get(PATH + "/" + task.json()["job_id"]).status_code == 404
    assert other.get("/api/intake/candidates").json()["candidates"] == []


@pytest.mark.parametrize("suffix", ["wav", "m4a", "MP3"])
def test_audio_controls_in_real_script(suffix: str) -> None:
    import shutil
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    harness = root / "tests/ui/audio_harness.cjs"
    if not shutil.which("node") or not (harness.parent / "node_modules/jsdom").is_dir():
        pytest.skip("Node.js and the UI test dependencies are required")
    subprocess.run(["node", str(harness), str(root / "src/syllva/ui/static"), suffix], check=True, timeout=10)


def test_unconfigured_audio_and_normal_intake_can_coexist(v2_db: Database) -> None:
    blobs = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
    store = SessionStore()
    intake = LocalIntake(v2_db.writer(), blobs)
    lib = LibraryApi(v2_db, blobs, intake, kick=lambda: intake.run_pending(), upload_limit=64 * 1024)
    app = create_app(store, port=49152, allowed_origins=[ORIGIN], library=lib,
                     transcription=TranscriptionApi(lib, store.alive, None))
    client = login(app, store, "main")
    assert client.get(PATH).json()["enabled"] is False
    assert send(client, wav_bytes()).json() == {"error": "STT_UNAVAILABLE"}
    reply = client.post("/api/library/upload", content=b"[00:00] normal text transcript",
                        headers={"X-Syllva-Filename": "manual.txt", "Content-Type": "application/octet-stream"})
    assert reply.status_code == 200 and reply.json()["state"] == "NEEDS_REVIEW"
