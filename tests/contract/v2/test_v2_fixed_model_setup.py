"""First-run setup through the actual authenticated HTTP endpoints, using tiny public-file doubles."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from test_v2_speech_model_provisioning import PAYLOADS, TOTAL, Rig
from test_v2_ui_transcription import (
    ORIGIN,
    URL,
    SyntheticEngine,
    finished,
    relayed_login,
    send,
    wav_bytes,
)

from syllva import buzz_manifest as manifest
from syllva.core import speech_model_provisioning as provision
from syllva.core import speech_model_setup as phase
from syllva.core import transcription_models as selection
from syllva.core.secret import Secret
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.relay import RelayVerifier
from syllva.ui.sessions import SessionStore
from syllva.ui.transcription import AUDIO_PATH, MODEL_SETUP_PATH, TranscriptionApi

pytestmark = pytest.mark.contract


@pytest.fixture
def lab(tmp_path, monkeypatch, v2_db):
    if os.name != "posix":
        pytest.skip("Apple Silicon managed cache uses POSIX")
    rig = Rig(tmp_path / "private-runtime", monkeypatch)
    checks, probes, engines = [], [], []
    config = {"gpu": True, "runtime": True, "fixed": True}
    monkeypatch.setattr(manifest, "FILES", provision.FILES)
    monkeypatch.setattr(phase, "FILES", provision.FILES)
    monkeypatch.setattr(selection, "mac_model_root", lambda home: rig.root)
    monkeypatch.setattr(selection, "fixed_bundle", lambda: config["fixed"])
    monkeypatch.setattr(selection, "runtime_supported", lambda: config["runtime"])
    def gpu():
        probes.append(1)
        return config["gpu"]
    def check(path):
        checks.append(1)
        manifest.validate_model(path)
    def engine(*args, **kwargs):
        engines.append(SyntheticEngine())
        return engines[-1]
    monkeypatch.setattr(selection, "gpu_self_check", gpu)
    monkeypatch.setattr(selection, "validate_model", check)
    monkeypatch.setattr(selection, "BuzzWhisper", engine)
    configs = []
    def boot(relay=True):
        models = selection.TranscriptionModels(v2_db.layout.root, env_model=None)
        configs.append(models)
        blobs = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
        intake = LocalIntake(v2_db.writer(), blobs)
        library = LibraryApi(v2_db, blobs, intake, kick=lambda: intake.run_pending(), upload_limit=65536)
        store, key = SessionStore(), bytes(32)
        api = TranscriptionApi(library, store.alive, None, models=models)
        app = create_app(store, port=49152, allowed_origins=[ORIGIN], library=library,
                         relay=RelayVerifier(Secret(key)) if relay else None, transcription=api)
        def login(label="main"):
            client, headers = relayed_login(app, store, key, label)
            client.headers.update(headers)
            return client
        return SimpleNamespace(app=app, client=login(), login=login, models=models)
    yield SimpleNamespace(boot=boot, rig=rig, checks=checks, probes=probes, config=config,
                          db=v2_db, engines=engines)
    for item in engines:
        item.allow.set()
    for models in configs:
        if models.setup:
            models.setup.close()


def state(client):
    result = client.get(AUDIO_PATH)
    assert result.status_code == 200
    return result.json()["model_setup"]


def wait(client, *phases):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = state(client)
        if value["state"] in phases:
            return value
        time.sleep(.01)
    pytest.fail(f"wanted {phases}; last {value}")


def act(client, action, version=None):
    if version is None:
        version = state(client)["version"]
    return client.post(MODEL_SETUP_PATH, json={"action": action, "version": version})


def test_opening_and_polling_are_offline_skip_survives_restart_and_explicit_setup_enables_audio(lab):
    one = lab.boot()
    first = wait(one.client, "MISSING")
    assert first == {"state": "MISSING", "version": 0, "received_bytes": 0, "total_bytes": TOTAL, "error": None}
    assert not lab.rig.root.exists()
    for _ in range(10):
        assert state(one.client) == first
    assert lab.checks == lab.probes == [1] and not lab.rig.fetches
    assert act(one.client, "skip").status_code == 202
    wait(one.client, "DEFERRED")
    assert not lab.rig.model.exists() and not lab.rig.fetches
    assert one.client.get("/api/library/items").status_code == 200
    one.models.setup.close()
    two = lab.boot()
    wait(two.client, "DEFERRED")
    assert act(two.client, "install").status_code == 202
    done = wait(two.client, "READY")
    assert done["received_bytes"] == done["total_bytes"] == TOTAL
    assert lab.rig.fetches == list(PAYLOADS)
    assert state(two.client) == done
    assert two.client.get(AUDIO_PATH).json()["enabled"]
    assert str(lab.rig.root) not in str(two.client.get(AUDIO_PATH).json())
    assert not lab.rig.root.is_relative_to(lab.db.layout.root)
    two.models.setup.close()
    three = lab.boot()
    assert wait(three.client, "READY")["received_bytes"] == 0
    assert act(three.client, "install").status_code == 409 and lab.rig.fetches == list(PAYLOADS)
    assert lab.db.connection.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 0


def test_relay_main_session_csrf_exact_fields_and_epoch_required(lab):
    app = lab.boot()
    owner = app.client
    initial = wait(owner, "MISSING")
    payload = {"action": "install", "version": 0}
    assert TestClient(app.app, base_url=URL).post(MODEL_SETUP_PATH, json=payload).status_code == 403
    assert owner.post(MODEL_SETUP_PATH, json=payload, headers={"X-Syllva-CSRF": ""}).status_code == 403
    assert owner.post(MODEL_SETUP_PATH, json=payload, headers={"Origin": "https://not-app.invalid"}).status_code == 403
    for bad in ({**payload, "path": "/tmp/not-allowed"}, {**payload, "url": "https://no.invalid"},
                {**payload, "action": "update"}, {**payload, "version": True}, [], {}, None):
        assert owner.post(MODEL_SETUP_PATH, json=bad).status_code == 400
    assert owner.post(MODEL_SETUP_PATH + "?url=x", json=payload).status_code == 400
    assert owner.post(MODEL_SETUP_PATH, content=b"x"*129).status_code == 413
    assert act(owner, "cancel").status_code == act(owner, "retry").status_code == 409
    assert act(owner, "install", 2).status_code == 409
    other = app.login("notes")
    assert "model_setup" not in other.get(AUDIO_PATH).json()
    assert other.post(MODEL_SETUP_PATH, json=payload).status_code == 403
    app.login("main")
    assert owner.post(MODEL_SETUP_PATH, json=payload).status_code == 401
    assert initial["version"] == 0 and not lab.rig.fetches and not lab.rig.root.exists()


def test_no_relay_no_setup_and_legacy_build_retains_original_controls(lab):
    boot = lab.boot(relay=False)
    assert "model_setup" not in boot.client.get(AUDIO_PATH).json()
    assert act(boot.client, "install", 0).status_code == 404
    lab.config["fixed"] = False
    legacy = lab.boot()
    assert "model_setup" not in legacy.client.get(AUDIO_PATH).json()
    assert act(legacy.client, "install", 0).status_code == 404
    assert not lab.rig.fetches and not lab.rig.root.exists()


@pytest.mark.parametrize("capability", ["runtime", "gpu"])
def test_before_download_requires_compatible_packaged_runtime_and_gpu(lab, capability):
    lab.config[capability] = False
    app = lab.boot()
    wait(app.client, "UNAVAILABLE")
    assert act(app.client, "install").status_code == 409
    assert not lab.rig.fetches and not lab.rig.root.exists()


def test_runtime_is_rechecked_at_install_even_if_gpu_disappears_since_startup(lab):
    app = lab.boot()
    wait(app.client, "MISSING")
    lab.config["gpu"] = False
    assert act(app.client, "install").status_code == 202
    assert wait(app.client, "FAILED")["error"] == "RUNTIME_UNAVAILABLE"
    assert not lab.rig.fetches and not lab.rig.root.exists()


def test_wrong_bytes_then_retry_cannot_be_cancelled_by_a_stale_command(lab):
    app = lab.boot()
    start = wait(app.client, "MISSING")
    lab.rig.payloads["config.json"] = b"x" * len(PAYLOADS["config.json"])
    assert act(app.client, "install").status_code == 202
    failure = wait(app.client, "FAILED")
    assert failure["error"] == "INTEGRITY_FAILED" and failure["version"] > start["version"]
    assert not app.client.get(AUDIO_PATH).json()["enabled"] and not lab.rig.model.exists()
    lab.rig.payloads.update(PAYLOADS)
    assert act(app.client, "install", start["version"]).status_code == 409
    assert act(app.client, "retry", failure["version"]).status_code == 202
    assert act(app.client, "cancel", failure["version"]).status_code == 409
    wait(app.client, "READY")


def test_progress_single_process_cancel_reconnect_cleanup_and_manual_retry(lab, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    @contextmanager
    def pause(name, size, stop):
        if name != "config.json":
            entered.set()
            assert release.wait(4)
        with io.BytesIO(PAYLOADS[name]) as reader:
            yield reader
    monkeypatch.setattr(provision, "_open_asset", pause)
    app = lab.boot()
    try:
        wait(app.client, "MISSING")
        assert act(app.client, "install").status_code == 202 and entered.wait(3)
        progress = wait(app.client, "DOWNLOADING")
        assert progress["received_bytes"] == len(PAYLOADS["config.json"]) < progress["total_bytes"]
        assert act(app.client, "install").status_code == act(app.client, "skip").status_code == 409
        other = app.login()
        assert state(other) == progress
        assert act(app.client, "cancel", progress["version"]).status_code == 401
        assert act(other, "cancel", progress["version"]).status_code == 202
        wait(other, "CANCELLED")
        assert not lab.rig.model.exists() and not (lab.rig.model.parent / provision._STAGE).exists()
        assert other.get("/api/library/items").status_code == 200
        release.set()
        assert act(other, "retry").status_code == 202
        wait(other, "READY")
    finally:
        release.set()


def test_completed_installer_is_not_readiness_until_packaged_manifest_verifier_agrees(lab, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real = selection.validate_model
    def check(path):
        if path.exists():
            entered.set()
            assert release.wait(5)
        real(path)
    monkeypatch.setattr(selection, "validate_model", check)
    app = lab.boot()
    try:
        wait(app.client, "MISSING")
        assert act(app.client, "install").status_code == 202 and entered.wait(3)
        assert wait(app.client, "CHECKING")["received_bytes"] == TOTAL
        assert not app.client.get(AUDIO_PATH).json()["enabled"]
        (lab.rig.model / "config.json").write_bytes(b"broken")
        release.set()
        wait(app.client, "INVALID")
        assert not app.client.get(AUDIO_PATH).json()["enabled"]
    finally:
        release.set()


def test_setup_repair_does_not_replace_running_job_or_reconcile_draft(lab):
    app = lab.boot()
    client = app.client
    wait(client, "MISSING")
    assert act(client, "install").status_code == 202
    wait(client, "READY")
    old = lab.engines[-1]
    job = send(client, wav_bytes()).json()["job_id"]
    assert old.active.wait(2)
    (lab.rig.model / "config.json").write_bytes(b"damaged bytes")
    app.models.refresh_fixed()
    wait(client, "INVALID")
    assert act(client, "install").status_code == 202
    wait(client, "READY")
    assert client.get(AUDIO_PATH).json()["job_id"] == job and old is not lab.engines[-1]
    assert lab.engines[-1].calls == 0
    old.allow.set()
    assert finished(client, AUDIO_PATH + "/" + job)["state"] == "READY"
    assert client.get(AUDIO_PATH).json()["job_id"] == job


def test_unsafe_deferral_marker_is_not_followed(lab, tmp_path):
    lab.rig.root.mkdir(mode=0o700)
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o700)
    (lab.rig.root / ".setup-deferred-v1").symlink_to(foreign, target_is_directory=True)
    app = lab.boot()
    wait(app.client, "MISSING")
    assert act(app.client, "skip").status_code == 202
    assert wait(app.client, "FAILED")["error"] == "CACHE_UNAVAILABLE"
    assert list(foreign.iterdir()) == [] and not lab.rig.fetches


def test_actual_first_run_controls():
    root = Path(__file__).resolve().parents[3]
    harness = root / "tests/ui/fixed_setup_harness.cjs"
    if not shutil.which("node") or not (harness.parent / "node_modules/jsdom").is_dir():
        pytest.skip("Node.js and the UI test dependencies are required")
    subprocess.run(["node", str(harness), str(root / "src/syllva/ui/static")], check=True, timeout=10)


def test_shutdown_cancels_unpublished_download_and_never_restarts_it(lab, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    @contextmanager
    def paused(name, size, stop):
        entered.set()
        assert release.wait(5)
        with io.BytesIO(PAYLOADS[name]) as reader:
            yield reader
    monkeypatch.setattr(provision, "_open_asset", paused)
    app = lab.boot()
    try:
        wait(app.client, "MISSING")
        assert act(app.client, "install").status_code == 202 and entered.wait(3)
        app.models.setup.close()
        wait(app.client, "CANCELLED")
        assert act(app.client, "retry").status_code == 409
        assert not lab.rig.model.exists() and not (lab.rig.model.parent / provision._STAGE).exists()
        restarted = lab.boot()
        wait(restarted.client, "MISSING")
        assert restarted.client.get("/api/library/items").status_code == 200
        assert not lab.rig.model.exists()
    finally:
        release.set()


def test_session_revoked_while_mutation_body_is_arriving_cannot_admit_work(lab):
    app = lab.boot()
    wait(app.client, "MISSING")
    def late_body():
        app.login("main")
        yield b'{"action":"install","version":0}'
    result = app.client.post(MODEL_SETUP_PATH, content=late_body(), headers={"content-type": "application/json"})
    assert result.status_code == 401 and not lab.rig.fetches


def test_slow_local_skip_preference_never_blocks_other_features_or_polls(lab, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def slow(self):
        entered.set()
        assert release.wait(5)
        return False
    monkeypatch.setattr(provision.SpeechModelProvisioner, "is_deferred", slow)
    try:
        app = lab.boot()
        assert entered.wait(2)
        assert state(app.client)["state"] == "CHECKING"
        assert app.client.get("/api/library/items").status_code == 200
        assert not lab.rig.fetches
        release.set()
        wait(app.client, "MISSING")
    finally:
        release.set()


def test_install_completion_cannot_mix_old_missing_model_with_new_idle_version(lab, monkeypatch):
    """Hold an old GET exactly across publication; it must be followed by another poll."""
    app = lab.boot()
    wait(app.client, "MISSING")
    waiting, resume, published = threading.Event(), threading.Event(), threading.Event()
    accepted, proceed = threading.Event(), threading.Event()
    real_fetch = lab.rig.fetch
    @contextmanager
    def pause_first(name, size, stop):
        if name == "config.json":
            accepted.set()
            assert proceed.wait(5)
        with real_fetch(name, size, stop) as stream:
            yield stream
    monkeypatch.setattr(provision, "_open_asset", pause_first)
    refresh = app.models.setup._refresh
    def just_published():
        refresh()
        published.set()
    monkeypatch.setattr(app.models.setup, "_refresh", just_published)
    result = []
    def old_snapshot():
        old = app.models.snapshot()
        waiting.set()
        assert resume.wait(5)
        return old
    worker = threading.Thread(target=lambda: result.append(app.models.setup.view(old_snapshot)))
    try:
        assert act(app.client, "install").status_code == 202 and accepted.wait(3)
        worker.start()
        assert waiting.wait(2)
        proceed.set()
        # Every installer progress callback and final publication agrees on the
        # controller lock order. A pre-publish read can only report a polling state.
        resume.set()
        worker.join(3)
        assert result[0][1] == "FIXED_MODEL_MISSING" and result[0][2]["state"] == "DOWNLOADING"
        assert published.wait(3)
        wait(app.client, "READY")
    finally:
        proceed.set()
        resume.set()
        if worker.ident is not None:
            worker.join(3)


def remove(client, version=None):
    return client.post(MODEL_SETUP_PATH, json={
        "action": "remove", "version": state(client)["version"] if version is None else version, "confirmed": True,
    })


def ready_client(lab):
    app = lab.boot()
    wait(app.client, "MISSING")
    assert act(app.client, "install").status_code == 202
    wait(app.client, "READY")
    return app.client


def test_confirmed_removal_fences_upload_and_inference_then_preserves_preview_and_external_data(lab, tmp_path):
    client = ready_client(lab)
    external = tmp_path / "external-legacy-model"
    external.mkdir()
    original = external / "model.bin"
    original.write_bytes(b"synthetic external bytes")
    preference = lab.db.layout.root / "transcription-model.json"
    preference.write_bytes(b'"non-managed-model"')
    other_revision = lab.rig.model.parent / "other-revision"
    other_revision.mkdir()
    (other_revision / "metadata").write_bytes(b"not ours")
    before = state(client)["version"]
    assert act(client, "remove", before).status_code == 400
    for bad in (False, 1, "true", None):
        assert client.post(MODEL_SETUP_PATH, json={"action": "remove", "version": before, "confirmed": bad}).status_code == 400
    assert client.post(MODEL_SETUP_PATH, json={"action": "remove", "version": before, "confirmed": True,
                                               "path": "/outside"}).status_code == 400
    def body():
        assert remove(client, before).json() == {"error": "BUSY"}
        yield wav_bytes()
    job = send(client, body()).json()["job_id"]
    assert lab.engines[-1].active.wait(2)
    assert remove(client, before).json() == {"error": "BUSY"}
    lab.engines[-1].allow.set()
    status = AUDIO_PATH + "/" + job
    preview = finished(client, status)
    assert preview["state"] == "READY" and preview["preview"]
    assert remove(client, before).status_code == 202
    wait(client, "DEFERRED")
    assert remove(client, before).status_code == 409 and not lab.rig.model.exists()
    assert not client.get(AUDIO_PATH).json()["enabled"] and client.get(status).json() == preview
    assert client.get("/api/library/items").status_code == 200
    assert client.post(status + "/import").json()["state"] == "NEEDS_REVIEW"
    assert original.read_bytes() == b"synthetic external bytes" and preference.read_bytes() == b'"non-managed-model"'
    assert (other_revision / "metadata").read_bytes() == b"not ours"
    restarted = lab.boot().client
    wait(restarted, "DEFERRED")
    assert lab.rig.fetches == list(PAYLOADS)
    assert act(restarted, "install").status_code == 202
    wait(restarted, "READY")
    assert lab.rig.fetches == list(PAYLOADS) * 2


def test_separate_core_use_lease_blocks_removal_and_stale_ready_cannot_accept_upload(lab):
    first = ready_client(lab)
    other = lab.boot().client
    wait(other, "READY")
    job = send(other, wav_bytes()).json()["job_id"]
    engine = lab.engines[-1]
    assert engine.active.wait(2)
    assert remove(first).status_code == 202
    assert wait(first, "REMOVE_FAILED")["error"] == "BUSY"
    assert lab.rig.model.is_dir()
    engine.allow.set()
    assert finished(other, AUDIO_PATH + "/" + job)["state"] == "READY"
    assert other.delete(AUDIO_PATH + "/" + job).status_code == 200
    assert remove(first).status_code == 202
    wait(first, "DEFERRED")
    assert send(other, wav_bytes()).json()["error"] == "STT_UNAVAILABLE"
    wait(other, "MISSING", "DEFERRED")
    assert not other.get(AUDIO_PATH).json()["enabled"]
    assert lab.rig.fetches == list(PAYLOADS)


def test_accepted_removal_blocks_new_upload_even_before_worker_takes_file_lock(lab, monkeypatch):
    client = ready_client(lab)
    entered, release = threading.Event(), threading.Event()
    original = provision.SpeechModelProvisioner.remove
    def delayed(self):
        entered.set()
        assert release.wait(3)
        original(self)
    monkeypatch.setattr(provision.SpeechModelProvisioner, "remove", delayed)
    try:
        assert remove(client).status_code == 202 and entered.wait(2)
        assert state(client)["state"] == "REMOVING"
        assert send(client, wav_bytes()).json()["error"] == "STT_BUSY"
        assert not client.get(AUDIO_PATH).json()["job_id"] and client.get("/api/library/items").status_code == 200
    finally:
        release.set()
    wait(client, "DEFERRED")


@pytest.mark.parametrize("tamper", ["extra", "replace", "symlink", "hardlink"])
def test_removal_never_adopts_unverified_bytes_or_links_at_the_managed_name(lab, tmp_path, tamper):
    client = ready_client(lab)
    outside = tmp_path / "outside"
    outside.write_bytes(b"external")
    target = lab.rig.model / "config.json"
    if tamper == "extra":
        (lab.rig.model / "unrelated").write_bytes(b"keep")
    elif tamper == "replace":
        target.write_bytes(b"other")
    else:
        target.unlink()
        if tamper == "symlink":
            target.symlink_to(outside)
        else:
            os.link(outside, target)
    assert remove(client).status_code == 202
    if tamper == "extra":
        # Extra content does not execute or prevent model inference. It does
        # prevent recursive deletion of a directory that contains user bytes.
        assert wait(client, "REMOVE_FAILED")["error"] == "UNSAFE_CACHE"
        assert (lab.rig.model / "unrelated").read_bytes() == b"keep"
    else:
        wait(client, "INVALID")
    assert outside.read_bytes() == b"external" and target.exists() and lab.rig.model.is_dir()
    assert len(lab.rig.fetches) == len(PAYLOADS)


def test_byte_valid_but_nonprivate_cache_never_republishes_its_stale_ready_snapshot(lab):
    client = ready_client(lab)
    lab.rig.model.parent.chmod(0o755)
    try:
        assert send(client, wav_bytes()).json()["error"] == "STT_UNAVAILABLE"
        assert wait(client, "INVALID")["state"] == "INVALID"
        assert not client.get(AUDIO_PATH).json()["enabled"]
        assert lab.rig.model.is_dir() and not lab.engines[-1].calls
        assert client.get("/api/library/items").status_code == 200
    finally:
        lab.rig.model.parent.chmod(0o700)


def test_file_swapped_after_hash_is_restored_not_unlinked(lab, monkeypatch):
    client = ready_client(lab)
    target = lab.rig.model / "config.json"
    def replace_after_hash(self):
        replacement = lab.rig.model / "replacement"
        replacement.write_bytes(b"unrelated file with a known name")
        replacement.replace(target)
    monkeypatch.setattr(provision.SpeechModelProvisioner, "defer", replace_after_hash)
    assert remove(client).status_code == 202
    wait(client, "INVALID")
    assert target.read_bytes() == b"unrelated file with a known name"
    assert not (lab.rig.model.parent / provision._REMOVING).exists()


def cleanup(client):
    return client.post(MODEL_SETUP_PATH, json={
        "action": "cleanup", "version": state(client)["version"], "confirmed": True,
    })


def test_interrupted_cleanup_survives_restart_and_retries_only_verified_remaining_bytes(lab, monkeypatch):
    client = ready_client(lab)
    slot = lab.rig.model.parent / provision._REMOVING
    original = os.unlink
    def fail_large_file(path, *args, **kwargs):
        if path == "model.safetensors" and kwargs.get("dir_fd") is not None:
            raise OSError("simulated storage failure")
        return original(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(provision.os, "unlink", fail_large_file)
        assert remove(client).status_code == 202
        assert wait(client, "CLEANUP_REQUIRED")["error"] == "CLEANUP_PENDING"
        assert not client.get(AUDIO_PATH).json()["enabled"] and not lab.rig.model.exists()
        assert [p.name for p in slot.iterdir()] == ["model.safetensors"]
        assert client.get("/api/library/items").status_code == 200
    other = lab.boot().client
    wait(other, "CLEANUP_REQUIRED")
    assert act(other, "cleanup").status_code == 400  # no cleanup without a fresh confirmation
    assert act(other, "install").status_code == 409
    with pytest.raises(provision.ProvisionError, match="CLEANUP_PENDING"):
        lab.rig.service.install()  # a stale second installer must not start the network either
    assert cleanup(other).status_code == 202
    wait(other, "DEFERRED")
    assert not slot.exists() and not lab.rig.model.exists() and lab.rig.fetches == list(PAYLOADS)


def test_changed_retired_file_is_preserved_and_never_mislabeled_as_completed(lab, monkeypatch):
    client = ready_client(lab)
    slot = lab.rig.model.parent / provision._REMOVING
    remaining = slot / "model.safetensors"
    original = os.unlink
    def fixture_change(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == "config.json" and kwargs.get("dir_fd") is not None:
            remaining.write_bytes(b"updated local fixture")
        return result
    with monkeypatch.context() as patch:
        patch.setattr(provision.os, "unlink", fixture_change)
        assert remove(client).status_code == 202
        assert wait(client, "CLEANUP_REQUIRED")["error"] == "CLEANUP_CHANGED"
    assert remaining.read_bytes() == b"updated local fixture"
    other = lab.boot().client
    wait(other, "CLEANUP_REQUIRED")
    assert cleanup(other).status_code == 202
    assert wait(other, "CLEANUP_REQUIRED")["error"] == "CLEANUP_CHANGED"
    assert remaining.read_bytes() == b"updated local fixture" and lab.rig.fetches == list(PAYLOADS)
    assert not lab.rig.model.exists() and other.get("/api/library/items").status_code == 200
