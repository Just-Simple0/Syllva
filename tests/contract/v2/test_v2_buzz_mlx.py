"""Fixed-model identity, offline input boundary, and desktop readiness (#117)."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from syllva import buzz_manifest as manifest
from syllva import stt_mlx
from syllva.core import transcription_models as models
from syllva.stt_local import RATE, Recording, TranscriptionRefused, render


def test_pinned_manifest_and_cache_boundary(tmp_path):
    assert manifest.REVISION == "b73fdad446cfa19ad50dd919d06d7f96af1726ff"
    assert len({name for name, _, _ in manifest.FILES}) == 12
    assert sum(n for _, n, _ in manifest.FILES) == 1_650_679_458
    assert all(len(bytes.fromhex(sha)) == 32 and Path(name).name == name for name, _, sha in manifest.FILES)
    assert manifest.model_directory(manifest.mac_model_root(tmp_path)).name.endswith(manifest.REVISION)


@pytest.fixture
def tiny(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Apple Silicon model assets use POSIX regular-file descriptors")
    folder = tmp_path / "store" / manifest.DIRECTORY_NAME
    folder.mkdir(parents=True)
    entries = [(manifest.WEIGHTS, b"the test weights"), ("config.json", b'{"test":true}')]
    for name, data in entries:
        (folder / name).write_bytes(data)
    monkeypatch.setattr(manifest, "FILES", tuple((n, len(b), hashlib.sha256(b).hexdigest()) for n, b in entries))
    return folder


@pytest.mark.parametrize("damage", ["wrong-hash", "truncated", "missing", "symlink", "pipe", "folder"])
def test_invalid_assets_refused(tiny, damage):
    file = tiny / manifest.WEIGHTS
    if damage == "wrong-hash":
        file.write_bytes(b"x" * file.stat().st_size)
    elif damage == "truncated":
        file.write_bytes(b"x")
    else:
        file.unlink()
        if damage == "symlink":
            file.symlink_to(tiny / "config.json")
        elif damage == "pipe":
            os.mkfifo(file)
        elif damage == "folder":
            file.mkdir()
    with pytest.raises(TranscriptionRefused, match="MODEL_ASSET_(INVALID|MISSING)"):
        manifest.validate_model(tiny)


def test_input_is_captured_not_passed_as_model_directory(tiny):
    (tiny / "not-allowlisted.py").write_text("raise AssertionError")
    with manifest.verified_assets(tiny) as opened:
        assert opened.weights.read() == b"the test weights"
        assert opened.metadata == {"config.json": b'{"test":true}'}
        (tiny / "config.json").write_text("changed")
        assert opened.metadata["config.json"] == b'{"test":true}'
    assert opened.weights.closed


def test_weight_mutation_between_verification_and_evaluation_refused(tiny):
    with pytest.raises(TranscriptionRefused, match="MODEL_ASSET_INVALID"), manifest.verified_assets(tiny):
        (tiny / manifest.WEIGHTS).write_bytes(b"other")


def test_runtime_not_enabled_by_ambient_model_folder_or_unsupported_host(tmp_path, monkeypatch):
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert not stt_mlx.fixed_bundle()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert not stt_mlx.fixed_bundle()
    (tmp_path / stt_mlx.BUNDLE_MARKER).touch()
    assert stt_mlx.fixed_bundle()
    monkeypatch.setattr(sys, "platform", "linux")
    assert not stt_mlx.runtime_supported()
    assert not stt_mlx.gpu_self_check()


@pytest.mark.parametrize(("failure","state"), [(None, "FIXED_MODEL_READY"), ("MODEL_ASSET_MISSING","FIXED_MODEL_MISSING"),
                                              ("MODEL_ASSET_INVALID", "FIXED_MODEL_INVALID")])
def test_startup_does_not_block_other_features_or_report_unchecked_as_ready(tmp_path, monkeypatch, failure, state):
    release, checked = threading.Event(), threading.Event()
    def check(_):
        assert release.wait(5)
        if failure:
            raise TranscriptionRefused(failure)
    old = models.TranscriptionModels._check_fixed
    def wrapped(self, path):
        try:
            return old(self, path)
        finally:
            checked.set()
    monkeypatch.setattr(models, "fixed_bundle", lambda: True)
    monkeypatch.setattr(models, "runtime_supported", lambda: True)
    monkeypatch.setattr(models, "validate_model", check)
    monkeypatch.setattr(models, "gpu_self_check", lambda: True)
    monkeypatch.setattr(models.TranscriptionModels, "_check_fixed", wrapped)
    selected = models.TranscriptionModels(tmp_path, env_model="old-ct2-override")
    assert selected.snapshot() == (None, "FIXED_MODEL_CHECKING")
    with pytest.raises(TranscriptionRefused, match="FIXED_MODEL_MANAGED"):
        selected.change(None, nullcontext(True))
    release.set()
    assert checked.wait(5)
    engine, label = selected.snapshot()
    assert label == state and isinstance(engine, stt_mlx.BuzzWhisper) == (failure is None)
    assert not (tmp_path / "transcription-model.json").exists()


def test_broken_native_runtime_never_claims_ready_even_with_valid_model(tmp_path, monkeypatch):
    model = models.TranscriptionModels.__new__(models.TranscriptionModels)
    model._lock = threading.Lock()
    model._attempt = 2
    monkeypatch.setattr(models, "validate_model", lambda _: None)
    monkeypatch.setattr(models, "gpu_self_check", lambda: False)
    model._check_fixed(tmp_path)
    assert model.snapshot() == (None, "RUNTIME_UNAVAILABLE")


def test_install_then_delete_during_check_cannot_publish_stale_ready(tmp_path, monkeypatch):
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    checks = []
    def validate(_):
        checks.append(None)
        if len(checks) == 1:
            started.set()
            assert release.wait(5)
        else:
            raise TranscriptionRefused("MODEL_ASSET_MISSING")
    old = models.TranscriptionModels._check_fixed
    def wrapped(self, path):
        try:
            old(self, path)
        finally:
            done.set()
    monkeypatch.setattr(models, "fixed_bundle", lambda: True)
    monkeypatch.setattr(models, "runtime_supported", lambda: True)
    monkeypatch.setattr(models, "validate_model", validate)
    monkeypatch.setattr(models, "gpu_self_check", lambda: True)
    monkeypatch.setattr(models.TranscriptionModels, "_check_fixed", wrapped)
    selected = models.TranscriptionModels(tmp_path, env_model=None)
    assert started.wait(5)
    selected.refresh_fixed()
    selected.refresh_fixed()
    assert selected.snapshot() == (None, "FIXED_MODEL_CHECKING")
    release.set()
    assert done.wait(5)
    assert len(checks) == 2 and selected.snapshot() == (None, "FIXED_MODEL_MISSING")


def test_host_checks_real_mac_wheel_tag_before_native_import(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(stt_mlx.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(stt_mlx.platform, "mac_ver", lambda: ("15.7.1", None, None))
    monkeypatch.setattr(stt_mlx, "distribution", lambda name: SimpleNamespace(
        version=stt_mlx.PINS[name], read_text=lambda _: "Tag: cp312-cp312-macosx_26_0_arm64\n"))
    assert not stt_mlx.runtime_supported()
    monkeypatch.setattr(stt_mlx.platform, "mac_ver", lambda: ("26.1.0", None, None))
    assert stt_mlx.runtime_supported()


def test_local_pcm_window_offsets_language_and_rejection(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(stt_mlx, "WINDOW_SECONDS", 1)
    recording = Recording((b"\x00\x40" * RATE) * 2, 2 * RATE)
    calls = []
    def generate(waveform, **options):
        assert isinstance(waveform, np.ndarray) and waveform.dtype == np.float32 and (waveform == .5).all()
        calls.append(options)
        return SimpleNamespace(segments=[{"start": .01, "end": .8, "text": "말"}])
    model = SimpleNamespace(generate=generate)
    class Engine:
        def segments(self, record, *, language, active=None):
            return stt_mlx.BuzzWhisper._windows(model, record, language, active)
    assert render(recording, Engine()) == "[00:00:00] 말\n[00:00:01] 말\n"
    assert len(calls) == 2 and all(x["language"] == "ko" and x["temperature"] == 0.0 and
                                  x["condition_on_previous_text"] is False for x in calls)
    with pytest.raises(TranscriptionRefused, match="STT_SESSION_ENDED"):
        render(recording, Engine(), active=lambda: False)
    model.generate = lambda *a, **kw: SimpleNamespace(segments=[{"start": .2, "end": 1.2, "text": "bad"}])
    with pytest.raises(TranscriptionRefused, match="STT_TIMESTAMPS_INVALID"):
        render(recording, Engine())
