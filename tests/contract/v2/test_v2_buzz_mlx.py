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


_TIMESTAMP_BEGIN = 50365


def _timing_provider():
    ids = {"<|0.00|>": _TIMESTAMP_BEGIN, "<|30.00|>": _TIMESTAMP_BEGIN + 1500}
    return SimpleNamespace(_processor=SimpleNamespace(tokenizer=SimpleNamespace(convert_tokens_to_ids=ids.get)))


def _timing_item(seek, start_tick, end_tick, text="테스트"):
    offset = (seek * 160) / RATE
    return {"seek": seek, "start": offset + start_tick * .02, "end": offset + end_tick * .02,
            "text": text, "tokens": [_TIMESTAMP_BEGIN + start_tick, 20, _TIMESTAMP_BEGIN + end_tick]}


@pytest.mark.parametrize(("frames", "seek", "start_tick", "end_tick", "observed_end"), [
    # Exact inputs/endpoint tokens observed on the pinned Mac GPU with synthetic Korean PCM.
    (11203, 0, 0, 50, 1.0),
    (459040, 0, 391, 1499, 29.98),
    # A final 30 s decode context can start late inside a full 5 min PCM window.
    (4800000, 27131, 0, 1499, 301.29),
])
def test_padded_terminal_timestamp_is_bound_to_real_source_end(frames, seek, start_tick, end_tick, observed_end):
    model = _timing_provider()
    item = _timing_item(seek, start_tick, end_tick)
    original = dict(item)
    assert item["end"] == pytest.approx(observed_end)
    assert item["end"] > frames / RATE + .05  # the common clock correctly refuses this raw time
    with pytest.raises(TranscriptionRefused, match="^STT_TIMESTAMPS_INVALID$"):
        stt_mlx._check_times(item["start"], item["end"], frames / RATE)
    assert stt_mlx._mlx_window_end(model, item, frames, terminal=True) == frames / RATE
    assert item == original  # do not rewrite provider text, order, tokens, or measured start


@pytest.mark.parametrize(("bad", "terminal"), [
    ({"tokens": []}, True),
    ({"tokens": [_TIMESTAMP_BEGIN, 20]}, True),
    ({"tokens": [_TIMESTAMP_BEGIN, _TIMESTAMP_BEGIN + 50]}, True),
    ({"tokens": [_TIMESTAMP_BEGIN, 20, _TIMESTAMP_BEGIN + 49]}, True),
    ({"tokens": [_TIMESTAMP_BEGIN + 51, 20, _TIMESTAMP_BEGIN + 50]}, True),
    ({"tokens": [_TIMESTAMP_BEGIN, -1, _TIMESTAMP_BEGIN + 50]}, True),
    ({"tokens": [_TIMESTAMP_BEGIN, True, _TIMESTAMP_BEGIN + 50]}, True),
    ({"tokens": [_TIMESTAMP_BEGIN, _TIMESTAMP_BEGIN + 50] + [20] * 448}, True),
    ({"end": 30.02, "tokens": [_TIMESTAMP_BEGIN, 20, _TIMESTAMP_BEGIN + 1501]}, True),
    ({"end": 29.98}, True),
    ({"end": 1.001}, True),
    ({"end": .71}, True),  # don't turn an off-grid old tolerance into padding proof
    ({"end": float("inf")}, True),
    ({"end": float("nan")}, True),
    ({"start": float("inf")}, True),
    ({"start": float("nan")}, True),
    ({"start": -.01}, True),
    ({"start": .7001875}, True),
    ({"start": .72, "tokens": [_TIMESTAMP_BEGIN + 36, 20, _TIMESTAMP_BEGIN + 50]}, True),
    ({"start": .081}, True),
    ({"seek": 1}, True),
    ({"seek": True}, True),
    ({"seek": 100}, True),
    ({"seek": -1}, True),
    ({"text": "  "}, True),
    ({"text": 1}, True),
    ({}, False),
])
def test_mlx_padding_does_not_authorize_invalid_or_nonterminal_segments(bad, terminal):
    model = _timing_provider()
    item = {**_timing_item(0, 0, 50), **bad}
    with pytest.raises(TranscriptionRefused, match="^STT_TIMESTAMPS_INVALID$"):
        stt_mlx._mlx_window_end(model, item, 11203, terminal=terminal)


@pytest.mark.parametrize("ids", [
    lambda _: None, lambda _: _TIMESTAMP_BEGIN,
    {"<|0.00|>": _TIMESTAMP_BEGIN, "<|30.00|>": _TIMESTAMP_BEGIN + 1499}.get,
])
def test_padded_endpoint_requires_timestamp_range_from_verified_tokenizer(ids):
    model = _timing_provider()
    model._processor.tokenizer.convert_tokens_to_ids = ids
    with pytest.raises(TranscriptionRefused, match="^STT_TIMESTAMPS_INVALID$"):
        stt_mlx._mlx_window_end(model, _timing_item(0, 0, 50), 11203, terminal=True)


def test_mlx_full_window_boundary_adjacent_speech_and_absolute_tail_clock():
    pytest.importorskip("numpy")
    frames = 300 * RATE + 459040
    recording = Recording(b"\x00\x00" * frames, frames)
    model = _timing_provider()
    observed = [
        [_timing_item(0, 0, 50, "처음"), _timing_item(27131, 0, 1499, "경계")],
        [_timing_item(0, 0, 391, "다음"), _timing_item(0, 391, 1499, "끝")],
    ]
    calls = []
    def generate(waveform, **_):
        index = len(calls)
        calls.append(len(waveform))
        return SimpleNamespace(segments=observed[index])
    model.generate = generate

    segments = list(stt_mlx.BuzzWhisper._windows(model, recording, "ko", None))
    assert calls == [4800000, 459040]
    assert [(x.start, x.end, x.text) for x in segments] == [
        (0.0, 1.0, "처음"),
        (271.31, 300.0, "경계"),
        (300.0, 307.82, "다음"),
        (307.82, frames / RATE, "끝"),
    ]
    # The shared ordering/evidence guard is unchanged: an earlier valid
    # timestamp after a later one still cannot reach an imported draft.
    observed[0][0:1] = [_timing_item(800, 0, 50, "나중"), _timing_item(100, 0, 50, "일러짐")]
    calls.clear()
    class Engine:
        def segments(self, record, *, language, active=None):
            return stt_mlx.BuzzWhisper._windows(model, record, language, active)
    with pytest.raises(TranscriptionRefused, match="^STT_TIMESTAMPS_INVALID$"):
        render(recording, Engine())


def test_ulp_at_an_exact_sample_boundary_is_not_an_extra_audio_interval():
    # Seek 20 ms + five 20 ms timestamp ticks is mathematically 1,920 samples,
    # although the provider's two floating terms add to 0.12000000000000001.
    item = _timing_item(2, 0, 5)
    assert item["end"] > 1920 / RATE
    model = _timing_provider()
    assert stt_mlx._mlx_window_end(model, item, 1920, terminal=True) == 1920 / RATE


def test_mlx_out_of_bounds_time_cannot_use_another_backends_clock_guard():
    item = _timing_item(0, 0, 50)
    item["end"] = .72
    # Generic render/faster-whisper behavior was deliberately unchanged.
    stt_mlx._check_times(0., .72, .70)
    with pytest.raises(TranscriptionRefused, match="^STT_TIMESTAMPS_INVALID$"):
        stt_mlx._mlx_window_end(_timing_provider(), item, 11200, terminal=True)


def test_observed_full_window_tail_stays_on_300_second_boundary():
    # Real GPU result on a synthetic PCM window packed with short speech bursts.
    item = _timing_item(29768, 0, 117)
    assert item["start"] == pytest.approx(297.68)
    assert item["end"] == pytest.approx(300.02)
    assert stt_mlx._mlx_window_end(_timing_provider(), item, 300 * RATE, terminal=True) == 300.0
