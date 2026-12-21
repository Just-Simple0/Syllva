"""WAV → local draft → explicitly reviewed intake, through the actual HTTP boundary."""

from __future__ import annotations

import io
import json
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
from syllva.ui.relay import RelayVerifier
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


def send(client: TestClient, wav: bytes | Iterator[bytes], *, path: str = PATH, **extra):
    return client.post(path, content=wav, headers={"X-Syllva-Filename": quote("네트워크.wav"),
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
    assert item["candidate_id"] and primary.get("/api/intake/candidates").json()["candidates"] == [item]
    assert primary.post(loc + "/import").status_code == 404
    assert provider.calls == 1
    assert db.connection.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 1


def test_handoff_busy_during_the_real_audio_draft_import(v2_db: Database, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from syllva.core.recovered_handoff import Admission

    blobs = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
    sessions = SessionStore()
    intake = LocalIntake(v2_db.writer(), blobs)
    library = LibraryApi(v2_db, blobs, intake, kick=lambda: intake.run_pending(), upload_limit=64 * 1024)
    engine = SyntheticEngine()
    api = TranscriptionApi(library, sessions.alive, engine)
    admission = Admission()
    app = create_app(sessions, port=49152, allowed_origins=[ORIGIN], library=library, transcription=api,
                     local_admission=admission.wrap)
    client = login(app, sessions, "main")
    engine.allow.set()
    staged = send(client, wav_bytes())
    assert staged.status_code == 202
    loc = f"{PATH}/{staged.json()['job_id']}"
    assert finished(client, loc)["state"] == "READY"

    entered, release = threading.Event(), threading.Event()
    original_receive = intake.receive

    def receive(*args, **kwargs):
        entered.set()
        assert release.wait(5), "test must release the synthetic import"
        return original_receive(*args, **kwargs)

    monkeypatch.setattr(intake, "receive", receive)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(client.post, loc + "/import")
        try:
            assert entered.wait(5)
            assert not admission.freeze_if_idle()  # the live HTTP request already guards this path
            assert api.blocks_handoff()  # independent protection while the draft is IMPORTING
        finally:
            release.set()
        result = pending.result(timeout=5)

    assert result.status_code == 200 and result.json()["state"] == "NEEDS_REVIEW"
    assert not api.blocks_handoff()
    assert admission.freeze_if_idle()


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


def test_incomplete_transfer_never_starts_a_worker_or_strands_a_job(audio) -> None:
    app, store, provider, db = audio
    client = login(app, store, "main")
    wav = wav_bytes()
    path = f"{PATH}?language=ko&bytes={len(wav)}"
    for url, body in [(PATH, b""), (path, wav[:-1]), (path, wav + b"x")]:
        reply = send(client, body, path=url)
        assert reply.status_code == 400 and reply.json()["error"] == "AUDIO_TRANSFER_INCOMPLETE"
        assert client.get(PATH).json()["job_id"] is None
        assert not list(db.layout.tmp_dir.iterdir())
    assert provider.calls == 0
    provider.allow.set()
    reply = send(client, iter([wav[:128], wav[128:]]), path=path)
    assert reply.status_code == 202
    assert finished(client, PATH + "/" + reply.json()["job_id"])["state"] == "READY"
    assert client.get("/api/intake/candidates").json()["candidates"] == []


@pytest.mark.parametrize("transport", ["http", "syllva"])
@pytest.mark.parametrize("suffix", ["wav", "m4a", "MP3"])
def test_audio_controls_in_real_script(suffix: str, transport: str) -> None:
    import shutil
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    harness = root / "tests/ui/audio_harness.cjs"
    if not shutil.which("node") or not (harness.parent / "node_modules/jsdom").is_dir():
        pytest.skip("Node.js and the UI test dependencies are required")
    subprocess.run(["node", str(harness), str(root / "src/syllva/ui/static"), suffix, transport], check=True, timeout=10)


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


@pytest.fixture
def model_audio(v2_db, monkeypatch):
    from syllva.core import transcription_models
    from syllva.core.secret import Secret

    monkeypatch.setattr(transcription_models, "_available", lambda: True)
    selected = []

    def create_engine(path):
        selected.append((path, SyntheticEngine()))
        return selected[-1][1]

    monkeypatch.setattr(transcription_models, "LocalWhisper", create_engine)
    models = transcription_models.TranscriptionModels(v2_db.layout.root, env_model=None)
    blobs = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
    store = SessionStore()
    intake = LocalIntake(v2_db.writer(), blobs)
    lib = LibraryApi(v2_db, blobs, intake, kick=lambda: intake.run_pending(), upload_limit=64 * 1024)
    secret = bytes(32)
    app = create_app(store, port=49152, allowed_origins=[ORIGIN], library=lib, relay=RelayVerifier(Secret(secret)),
                     transcription=TranscriptionApi(lib, store.alive, None, models=models))
    yield app, store, secret, models, selected
    for _, engine in selected:
        engine.allow.set()


def relayed_login(app, store, secret, label):
    import base64

    from syllva.ui.relay import relay_mac

    tag = base64.urlsafe_b64encode(relay_mac(secret, label)).decode().rstrip("=")
    client = TestClient(app, base_url=URL, headers={"X-Syllva-Window": label, "X-Syllva-Relay": tag})
    exchange = client.post("/api/session", json={"bootstrap": store.issue_bootstrap(label)}, headers={"Origin": ORIGIN})
    assert exchange.status_code == 200
    return client, {"Origin": ORIGIN, "X-Syllva-CSRF": exchange.json()["csrf"]}


def model_directory(parent, name):
    directory = parent / name
    directory.mkdir()
    for asset in ("config.json", "tokenizer.json", "vocabulary.txt", "model.bin"):
        (directory / asset).write_bytes(f"synthetic {asset}".encode())
    return directory


NATIVE_ACTION = "/api/desktop/transcription-model"
NATIVE_HEADERS = {"X-Syllva-Native-Transcription-Model": "1"}


def test_model_switch_and_clear_do_not_invalidate_inflight_job_or_draft(model_audio, tmp_path):
    app, sessions, secret, models, selected = model_audio
    main, auth = relayed_login(app, sessions, secret, "main")
    first, second = (model_directory(tmp_path, name) for name in ("로컬 모델", "2nd Model"))
    assert main.post(NATIVE_ACTION, json={"path": str(first)}, headers=NATIVE_HEADERS).json() == {"ok": True}
    old_engine = selected[-1][1]

    # Deliberately change the model before the upload is even handed off to the worker.
    def body():
        assert main.post(NATIVE_ACTION, json={"path": str(second)}, headers=NATIVE_HEADERS).json() == {"ok": True}
        yield wav_bytes()

    reply = send(main, body(), **auth)
    assert reply.status_code == 202 and old_engine.active.wait(2)
    assert [p for p, _ in selected] == [first, second]
    loc = PATH + "/" + reply.json()["job_id"]
    newer_engine = selected[-1][1]
    assert main.post(NATIVE_ACTION, json={"path": None}, headers=NATIVE_HEADERS).json() == {"ok": True}
    assert main.get(PATH).json()["enabled"] is False
    assert main.get(loc).json()["state"] == "RUNNING"
    old_engine.allow.set()
    assert finished(main, loc)["state"] == "READY"
    assert main.get(PATH).json()["job_id"] == reply.json()["job_id"]
    assert newer_engine.calls == 0 and models.snapshot() == (None, "MODEL_NOT_SET")
    assert main.post(loc + "/import", headers=auth).json()["state"] == "NEEDS_REVIEW"
    assert send(main, wav_bytes(), **auth).json()["error"] == "STT_UNAVAILABLE"


def test_native_model_refuses_unauthorized_bad_or_stale_selection(model_audio, tmp_path):
    app, sessions, secret, models, selected = model_audio
    owner, auth = relayed_login(app, sessions, secret, "main")
    other, _ = relayed_login(app, sessions, secret, "other")
    directory = model_directory(tmp_path, "local-model")
    payload = {"path": str(directory)}
    assert other.post(NATIVE_ACTION, json=payload, headers=NATIVE_HEADERS).status_code == 401
    assert owner.post(NATIVE_ACTION, json=payload, headers=auth).status_code == 403
    assert TestClient(app, base_url=URL).post(NATIVE_ACTION, json=payload, headers=NATIVE_HEADERS).status_code == 403
    assert owner.post(NATIVE_ACTION, json={"path": 42}, headers=NATIVE_HEADERS).status_code == 400
    for raw in ("relative", "https://model.invalid/weights", "/broken\x00", "\udc80", "x" * 4097):
        assert owner.post(NATIVE_ACTION, content=json.dumps({"path": raw}),
                          headers=NATIVE_HEADERS).json()["error"] == "MODEL_PATH_UNSUPPORTED"
    assert owner.post(NATIVE_ACTION, json=payload, headers=NATIVE_HEADERS).status_code == 200
    assert owner.post(NATIVE_ACTION, json={"path": str(tmp_path)}, headers=NATIVE_HEADERS).json() == {"error": "MODEL_ASSET_MISSING"}
    assert models.snapshot()[0] is selected[0][1]
    relayed_login(app, sessions, secret, "main")
    assert owner.post(NATIVE_ACTION, json={"path": None}, headers=NATIVE_HEADERS).json() == {"error": "NO_SESSION"}
    assert models.snapshot()[0] is selected[0][1]


def test_model_preflight_and_save_failures_leave_previous_value(v2_db, tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext

    from syllva.core import transcription_models as stt
    from syllva.stt_local import TranscriptionRefused

    monkeypatch.setattr(stt, "_available", lambda: True)
    models = stt.TranscriptionModels(v2_db.layout.root, env_model=None)
    first, second = (model_directory(tmp_path, name) for name in ("first", "second"))
    models.change(str(first), nullcontext(True))
    previous = models.snapshot()
    store = v2_db.layout.root / "transcription-model.json"

    with pytest.raises(TranscriptionRefused, match="NO_SESSION"):
        models.change(str(second), nullcontext(False))  # revoked after preflight
    (second / "preprocessor_config.json").write_text('{"sampling_rate": 8000}', encoding="utf-8")
    with pytest.raises(TranscriptionRefused, match="MODEL_PREPROCESSOR_INVALID"):
        models.change(str(second), nullcontext(True))

    def fail_replace(*_args):
        raise OSError(str(second))  # the fixed diagnostic never includes this path

    (second / "preprocessor_config.json").unlink()
    with monkeypatch.context() as patch:
        patch.setattr(stt.os, "replace", fail_replace)
        with pytest.raises(TranscriptionRefused, match="^MODEL_SETTINGS_UNWRITABLE$"):
            models.change(str(second), nullcontext(True))
    assert not list(v2_db.layout.tmp_dir.iterdir())
    assert json.loads(store.read_text(encoding="utf-8")) == str(first)
    assert models.snapshot() == previous
    env = stt.TranscriptionModels(v2_db.layout.root, env_model=str(second))
    assert env.snapshot()[1] == "ENV_MODEL"
    with pytest.raises(TranscriptionRefused, match="ENV_MODEL_OVERRIDE"):
        env.change(None, nullcontext(True))
    invalid_env = stt.TranscriptionModels(v2_db.layout.root, env_model="relative")
    assert invalid_env.snapshot() == (None, "ENV_MODEL_INVALID")
    monkeypatch.setattr(stt, "_available", lambda: False)
    assert stt.TranscriptionModels(v2_db.layout.root, env_model=str(second)).snapshot() == (None, "RUNTIME_UNAVAILABLE")


def test_slow_model_selection_cannot_resurrect_a_cleared_preference(v2_db, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from syllva.core import transcription_models as stt
    from syllva.stt_local import TranscriptionRefused

    monkeypatch.setattr(stt, "_available", lambda: True)
    models = stt.TranscriptionModels(v2_db.layout.root, env_model=None)
    first = model_directory(tmp_path, "selected")
    models.change(str(first), nullcontext(True))
    real_check = stt.check_model_files
    entered, resume = threading.Event(), threading.Event()
    errors = []

    def slow(path):
        entered.set()
        assert resume.wait(4)
        real_check(path)

    monkeypatch.setattr(stt, "check_model_files", slow)

    def choose():
        try:
            models.change(str(first), nullcontext(True))
        except TranscriptionRefused as exc:
            errors.append(exc.code)

    worker = threading.Thread(target=choose)
    worker.start()
    try:
        assert entered.wait(4)
        models.change(None, nullcontext(True))
    finally:
        resume.set()
        worker.join(4)
    assert errors == ["MODEL_SELECTION_SUPERSEDED"]
    assert models.snapshot() == (None, "MODEL_NOT_SET")
    assert not (v2_db.layout.root / "transcription-model.json").exists()


@pytest.mark.parametrize(("selected", "valid"), [
    (r"C:\강의 폴더\모델", True),
    (r"\\?\D:\강의 폴더\모델", True),
    (r"\\server\share\model", False),
    (r"\\?\UNC\server\share\model", False),
    (r"\\.\C:\model", False),
    (r"C:model", False),
    (r"C:\model:stream", False),
    (r"C:\model\NUL.txt", False),
    (r"C:\model\AUX .txt", False),
    (r"C:\model\..\other", False),
])
def test_windows_model_path_shape(selected, valid):
    from syllva.core.transcription_models import _windows_folder

    assert _windows_folder(selected) is valid


def test_runtime_metadata_in_a_default_bundle_is_not_a_transcription_runtime(v2_db, monkeypatch):
    from syllva.core import transcription_models as stt

    monkeypatch.setattr(stt, "version", lambda _: "1.2.1")
    monkeypatch.setattr(stt, "find_spec", lambda _: None)
    assert stt.TranscriptionModels(v2_db.layout.root, env_model=None).snapshot() == (None, "RUNTIME_UNAVAILABLE")
