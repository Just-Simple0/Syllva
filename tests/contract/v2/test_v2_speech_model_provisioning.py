"""Bounded model provisioning through its trusted service entry point (no network/real assets)."""
from __future__ import annotations

import errno
import hashlib
import http.client
import io
import os
import subprocess
import sys
import threading
import urllib.error
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from syllva import buzz_manifest
from syllva.core import speech_model_provisioning as mod

pytestmark = pytest.mark.contract
posix = pytest.mark.skipif(os.name != "posix", reason="Apple Silicon cache uses POSIX filesystem")
PAYLOADS = {"config.json": b"config", "model.safetensors": b"synthetic weight bytes only"}
TOTAL = sum(map(len, PAYLOADS.values()))


class Rig:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch):
        self.root = root
        self.model = mod.model_directory(root)
        self.service = mod.SpeechModelProvisioner(root, runtime_available=lambda: True)
        self.fetches: list[str] = []
        self.payloads = dict(PAYLOADS)
        self.early_disconnect = False
        files = tuple((k, len(v), hashlib.sha256(v).hexdigest()) for k, v in self.payloads.items())
        monkeypatch.setattr(mod, "FILES", files)
        monkeypatch.setattr(mod, "_supported", lambda: True)
        monkeypatch.setattr(mod, "_open_asset", self.fetch)
        monkeypatch.setattr(mod, "_CHUNK", 4)

    @contextmanager
    def fetch(self, name: str, size: int, stop: mod._WireStop) -> Iterator[io.BytesIO]:
        self.fetches.append(name)
        if self.early_disconnect and name == "model.safetensors":
            class Interrupted(io.BytesIO):
                def read1(self, n: int = -1) -> bytes:
                    if self.tell() > 0:
                        raise http.client.IncompleteRead(b"")
                    return super().read1(n)
            with Interrupted(self.payloads[name]) as buf:
                yield buf
        else:
            with io.BytesIO(self.payloads[name]) as buf:
                yield buf


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(tmp_path / "app-model-cache", monkeypatch)


def test_fixed_real_manifest_no_weights_in_checkout() -> None:
    assert mod.MODEL_ID == "voyagar/BuzzASR-korean-mlx-8bit"
    assert mod.REVISION == "b73fdad446cfa19ad50dd919d06d7f96af1726ff"
    assert len(mod.FILES) == len({n for n, _, _ in mod.FILES}) == 12
    assert sum(size for _, size, _ in mod.FILES) == 1_650_679_458
    assert all(size > 0 and len(digest) == 64 for _, size, digest in mod.FILES)
    assert ("model.safetensors", 1_644_890_110,
            "51e3f3401548cc97e22b21b12fd3fbbc846f119d38a100d9d8af777a59bf5d78") in mod.FILES
    assert mod.FILES == buzz_manifest.FILES


@posix
def test_only_explicit_install_downloads_and_next_run_reuses_offline(rig: Rig) -> None:
    assert rig.service.cache_status() is mod.CacheStatus.MISSING
    assert not rig.root.exists() and not rig.fetches
    events: list[tuple[int, int]] = []
    path = rig.service.install(progress=lambda n, total: events.append((n, total)))
    assert path == rig.model
    assert sorted(x.name for x in path.iterdir()) == sorted(PAYLOADS)
    assert all((path / name).read_bytes() == data for name, data in PAYLOADS.items())
    assert [n for n, _ in events] == sorted(n for n, _ in events)
    assert {total for _, total in events} == {TOTAL}
    assert events[-1][0] == TOTAL
    assert len(rig.fetches) == len(PAYLOADS)
    rig.payloads.clear()
    restart = mod.SpeechModelProvisioner(rig.root, runtime_available=lambda: True)
    assert restart.cache_status() is mod.CacheStatus.READY
    assert restart.install() == path and len(rig.fetches) == len(PAYLOADS)


@posix
@pytest.mark.parametrize("action", ["skip", "install"])
def test_first_explicit_action_from_empty_mac_home(tmp_path, monkeypatch, action):
    home = tmp_path / "fresh-home"
    home.mkdir(mode=0o700)
    rig = Rig(buzz_manifest.mac_model_root(home), monkeypatch)
    assert rig.service.cache_status() is mod.CacheStatus.MISSING
    assert not rig.service.is_deferred() and not rig.fetches and not list(home.iterdir())
    if action == "skip":
        rig.service.defer()
        assert rig.service.is_deferred()
        assert not rig.fetches and not rig.model.parent.exists()
        restart = mod.SpeechModelProvisioner(rig.root, runtime_available=lambda: True)
        assert restart.is_deferred()
    else:
        assert rig.service.install() == rig.model
        assert sorted(rig.fetches) == sorted(PAYLOADS)
    assert all(p.stat().st_mode & 0o077 == 0 for p in (rig.root, *list(rig.root.parents)[:2]))


@posix
@pytest.mark.parametrize("action", ["skip", "install"])
@pytest.mark.parametrize("bad", ["linked_library", "linked_support", "non_directory", "writable_library", "foreign_home"])
def test_first_explicit_action_refuses_untrusted_mac_support_parents(tmp_path, monkeypatch, bad, action):
    home, outside = tmp_path / "fresh-home", tmp_path / "untouched-fixture"
    home.mkdir(mode=0o700)
    outside.mkdir(mode=0o700)
    sentinel = outside / "retained.txt"
    sentinel.write_bytes(b"keep fixture untouched")
    library = home / "Library"
    if bad == "linked_library":
        library.symlink_to(outside, target_is_directory=True)
    elif bad == "non_directory":
        library.write_bytes(b"not a directory")
    elif bad == "foreign_home":
        monkeypatch.setattr(mod.os, "geteuid", lambda: os.getuid() + 1)
    else:
        library.mkdir(mode=0o700)
        if bad == "linked_support":
            (library / "Application Support").symlink_to(outside, target_is_directory=True)
        else:
            library.chmod(0o720)
    rig = Rig(buzz_manifest.mac_model_root(home), monkeypatch)
    with pytest.raises(mod.ProvisionError, match="^CACHE_UNAVAILABLE$"):
        (rig.service.defer if action == "skip" else rig.service.install)()
    assert not rig.fetches and not rig.root.exists() and sorted(outside.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"keep fixture untouched"


@posix
@pytest.mark.parametrize("bad", [b"", b"c" * 6, b"c" * 7])
def test_size_or_hash_mismatch_is_not_ready_and_retry_starts_clean(rig: Rig, bad: bytes) -> None:
    rig.payloads["config.json"] = bad
    with pytest.raises(mod.ProvisionError, match="^INTEGRITY_FAILED$"):
        rig.service.install()
    assert not rig.model.exists()
    assert not (rig.model.parent / mod._STAGE).exists()
    assert rig.service.cache_status() is mod.CacheStatus.MISSING
    rig.payloads["config.json"] = PAYLOADS["config.json"]
    assert rig.service.install() == rig.model


@posix
def test_interrupted_download_retains_no_prefix_and_reports_fixed_error(rig: Rig) -> None:
    rig.early_disconnect = True
    with pytest.raises(mod.ProvisionError, match="^DOWNLOAD_FAILED$"):
        rig.service.install()
    assert not rig.model.exists()
    rig.early_disconnect = False
    assert rig.service.install() == rig.model


@posix
@pytest.mark.parametrize("where", ["before", "part", "last_byte"])
def test_cancel_before_atomic_publication(rig: Rig, where: str) -> None:
    flag = where == "before"

    def progress(n: int, total: int) -> None:
        nonlocal flag
        flag = n > 0 if where == "part" else n == total

    with pytest.raises(mod.ProvisionError, match="^CANCELLED$"):
        rig.service.install(cancelled=lambda: flag, progress=progress)
    assert not rig.model.exists() and not (rig.model.parent / mod._STAGE).exists()
    if where == "before":
        assert not rig.root.exists() and not rig.fetches
    assert rig.service.install() == rig.model


@posix
def test_stage_is_read_back_before_publish(rig: Rig) -> None:
    def corrupt_when_download_finishes(n: int, total: int) -> None:
        if n == total:
            (rig.model.parent / mod._STAGE / "config.json").write_bytes(b"tamper")

    with pytest.raises(mod.ProvisionError, match="^INTEGRITY_FAILED$"):
        rig.service.install(progress=corrupt_when_download_finishes)
    assert rig.service.cache_status() is mod.CacheStatus.MISSING


@posix
def test_changed_or_missing_owned_bytes_can_be_repaired_explicitly(rig: Rig) -> None:
    rig.service.install()
    (rig.model / "config.json").write_bytes(b"tamper")
    (rig.model / "model.safetensors").unlink()
    assert rig.service.cache_status() is mod.CacheStatus.INVALID
    assert len(rig.fetches) == 2
    rig.service.install()
    assert rig.service.cache_status() is mod.CacheStatus.READY
    assert not (rig.model.parent / mod._OLD).exists()
    assert len(rig.fetches) == 4


@posix
def test_recovery_after_abandoned_stage(rig: Rig) -> None:
    stage = rig.model.parent / mod._STAGE
    rig.root.mkdir(mode=0o700)
    rig.model.parent.mkdir(mode=0o700)
    stage.mkdir(mode=0o700)
    (stage / "config.json").write_bytes(b"incomplete")
    assert rig.service.cache_status() is mod.CacheStatus.MISSING
    assert rig.service.install() == rig.model
    assert not stage.exists() and rig.service.cache_status() is mod.CacheStatus.READY


@posix
@pytest.mark.parametrize("slot", ["root", "cache", "stage", "final", "asset", "hardlink", "foreign_file"])
def test_never_follow_links_or_remove_foreign_content(rig: Rig, tmp_path: Path, slot: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    protected = outside / "private.txt"
    protected.write_bytes(b"keep")
    if slot == "root":
        rig.root.symlink_to(outside, target_is_directory=True)
    else:
        rig.root.mkdir(mode=0o700)
        if slot == "cache":
            rig.model.parent.symlink_to(outside, target_is_directory=True)
        else:
            rig.model.parent.mkdir(mode=0o700)
            if slot in {"stage", "final"}:
                target = rig.model.parent / mod._STAGE if slot == "stage" else rig.model
                target.symlink_to(outside, target_is_directory=True)
            else:
                rig.model.mkdir(mode=0o700)
                for n, data in PAYLOADS.items():
                    if n != "config.json" or slot == "foreign_file":
                        (rig.model / n).write_bytes(data)
                if slot == "asset":
                    (rig.model / "config.json").symlink_to(protected)
                elif slot == "hardlink":
                    os.link(protected, rig.model / "config.json")
                else:
                    (rig.model / "my-notes.md").write_bytes(b"private notes")
    assert rig.service.cache_status() is not mod.CacheStatus.READY
    with pytest.raises(mod.ProvisionError):
        rig.service.install()
    assert not rig.fetches
    assert {p.name for p in outside.iterdir()} == {"private.txt"}
    assert protected.read_bytes() == b"keep"
    if slot == "foreign_file":
        assert (rig.model / "my-notes.md").read_bytes() == b"private notes"


@posix
def test_short_capacity_and_full_disk_are_local_and_retryable(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(mod.os, "fstatvfs", lambda _: SimpleNamespace(f_bavail=1, f_frsize=1))
        with pytest.raises(mod.ProvisionError, match="^INSUFFICIENT_SPACE$"):
            rig.service.install()
    assert not rig.fetches
    with monkeypatch.context() as m:
        def full_disk(fd: int) -> None:
            raise OSError(errno.ENOSPC, "private path")
        m.setattr(mod.os, "fsync", full_disk)
        with pytest.raises(mod.ProvisionError, match="^INSUFFICIENT_SPACE$"):
            rig.service.install()
    assert not rig.model.exists()
    assert rig.service.install() == rig.model


@posix
def test_lock_covers_threads_and_another_process_and_kernel_releases(rig: Rig) -> None:
    other = mod.SpeechModelProvisioner(rig.root, runtime_available=lambda: True)
    observed = False

    def check_other(n: int, total: int) -> None:
        nonlocal observed
        if not observed:
            observed = True
            assert other.cache_status() is mod.CacheStatus.BUSY
            with pytest.raises(mod.ProvisionError, match="^BUSY$"):
                other.install()

    rig.service.install(progress=check_other)
    assert observed
    script = ("import fcntl,sys,os; fd=os.open(sys.argv[1],os.O_RDONLY|os.O_DIRECTORY); "
              "fcntl.flock(fd,fcntl.LOCK_EX); print('locked',flush=True); sys.stdin.readline()")
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script, str(rig.model.parent)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as proc:
        assert proc.stdout and proc.stdout.readline() == b"locked\n"
        try:
            assert other.cache_status() is mod.CacheStatus.BUSY
            with pytest.raises(mod.ProvisionError, match="^BUSY$"):
                other.install()
        finally:
            proc.kill()
            proc.wait(timeout=10)
    assert other.cache_status() is mod.CacheStatus.READY


def test_unsupported_has_no_disk_or_network_side_effects(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_supported", lambda: False)
    assert rig.service.cache_status() is mod.CacheStatus.UNSUPPORTED
    with pytest.raises(mod.ProvisionError, match="^UNSUPPORTED$"):
        rig.service.install()
    assert not rig.root.exists() and not rig.fetches


@pytest.mark.parametrize("bad", [
    "http://huggingface.co/", "https://other.invalid/test", "file:///tmp/test",
    "https://huggingface.co:8443/", "https://u:p@us.aws.cdn.hf.co/data",
    "https://us.aws.cdn.hf.co.evil.invalid/stolen", "https://us.aws.cdn.hf.co/data#fragment",
    "https://huggingface.co/voyagar/BuzzASR-korean-mlx-8bit/resolve/main/config.json",
])
def test_redirect_host_and_revision_are_pinned(bad: str) -> None:
    assert not mod._allowed_url(bad, "config.json")


class Reply(io.BytesIO):
    def __init__(self, status: int = 200, **headers: str):
        super().__init__(b"config")
        self.status = status
        self.headers = headers

    def getcode(self) -> int:
        return self.status


def test_http_opener_validates_each_redirect_and_bounds_redirect_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "FILES", (("config.json", 6, "fixture"),))

    class Opener:
        def __init__(self) -> None:
            self.urls: list[str] = []
            self.next = f"https://huggingface.co/api/resolve-cache/models/{mod.MODEL_ID}/{mod.REVISION}/config.json"
            self.repeat = False

        def open(self, req: Any, *, timeout: int) -> Reply:
            self.urls.append(req.full_url)
            assert req.get_method() == "GET" and not req.has_header("Authorization")
            if len(self.urls) == 1 or self.repeat:
                raise urllib.error.HTTPError(req.full_url, 302, "redirect", {"Location": self.next}, io.BytesIO())
            return Reply(**{"Content-Length": "6"})

    opener = Opener()
    monkeypatch.setattr(mod.urllib.request, "build_opener", lambda *handlers: opener)
    with mod._open_asset("config.json", 6, mod._WireStop()) as source:
        assert source.read() == b"config"
    assert len(opener.urls) == 2
    opener.urls.clear()
    opener.next = "http://other.invalid/data"
    with pytest.raises(mod.ProvisionError, match="^DOWNLOAD_FAILED$"), mod._open_asset("config.json", 6, mod._WireStop()):
        pass
    assert len(opener.urls) == 1
    opener.urls.clear()
    opener.repeat, opener.next = True, "https://us.aws.cdn.hf.co/object"
    with pytest.raises(mod.ProvisionError, match="^DOWNLOAD_FAILED$"), mod._open_asset("config.json", 6, mod._WireStop()):
        pass
    assert len(opener.urls) == 4


@pytest.mark.parametrize(("reply", "code"), [
    (Reply(status=206), "DOWNLOAD_FAILED"), (Reply(**{"Content-Encoding": "gzip"}), "DOWNLOAD_FAILED"),
    (Reply(**{"Content-Length": "9999999"}), "INTEGRITY_FAILED"),
])
def test_unexpected_http_headers_never_expose_stream(
    monkeypatch: pytest.MonkeyPatch, reply: Reply, code: str
) -> None:
    monkeypatch.setattr(mod, "FILES", (("config.json", 6, "fixture"),))
    monkeypatch.setattr(mod.urllib.request, "build_opener",
                        lambda *handlers: SimpleNamespace(open=lambda *a, **kw: reply))
    with pytest.raises(mod.ProvisionError, match=f"^{code}$"), mod._open_asset("config.json", 6, mod._WireStop()):
        pass


@pytest.mark.parametrize(("name", "size"), [("../other", 5), ("config.json", 5)])
def test_transport_refuses_unpinned_files_before_assembling_a_request(
    monkeypatch: pytest.MonkeyPatch, name: str, size: int
) -> None:
    def unexpected(*args: Any) -> None:
        pytest.fail("network capability must not be created")
    monkeypatch.setattr(mod.urllib.request, "build_opener", unexpected)
    with pytest.raises(mod.ProvisionError, match="^DOWNLOAD_FAILED$"), mod._open_asset(name, size, mod._WireStop()):
        pass


@posix
@pytest.mark.parametrize("already_corrupt", [False, True])
def test_late_directory_flush_failure_restores_previous_state(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, already_corrupt: bool
) -> None:
    if already_corrupt:
        rig.service.install()
        (rig.model / "config.json").write_bytes(b"tamper")
    original_fsync = os.fsync

    def final_directory_full(fd: int) -> None:
        if os.path.samestat(os.fstat(fd), rig.model.parent.stat()):
            raise OSError(errno.ENOSPC, "full")
        original_fsync(fd)

    with monkeypatch.context() as m:
        m.setattr(mod.os, "fsync", final_directory_full)
        with pytest.raises(mod.ProvisionError, match="^INSUFFICIENT_SPACE$"):
            rig.service.install()
    if already_corrupt:
        assert rig.service.cache_status() is mod.CacheStatus.INVALID
        assert (rig.model / "config.json").read_bytes() == b"tamper"
    else:
        assert rig.service.cache_status() is mod.CacheStatus.MISSING
    assert not (rig.model.parent / mod._STAGE).exists()
    assert not (rig.model.parent / mod._OLD).exists()
    assert rig.service.install() == rig.model


@pytest.mark.parametrize(("version", "arch", "expected"), [
    ("14.7.2", "arm64", False), ("15.0", "arm64", True), ("26.1", "arm64", True),
    ("26.1", "x86_64", False), ("", "arm64", False), ("unknown", "arm64", False),
])
def test_platform_guard_matches_arm64_macos15_wheel(
    monkeypatch: pytest.MonkeyPatch, version: str, arch: str, expected: bool
) -> None:
    monkeypatch.setattr(mod.sys, "platform", "darwin")
    monkeypatch.setattr(mod.platform, "machine", lambda: arch)
    monkeypatch.setattr(mod.platform, "mac_ver", lambda: (version, (), arch))
    assert mod._supported() is expected


def test_missing_packaged_runtime_never_downloads(rig: Rig) -> None:
    app = mod.SpeechModelProvisioner(rig.root, runtime_available=lambda: False)
    assert app.cache_status() is mod.CacheStatus.RUNTIME_UNAVAILABLE
    with pytest.raises(mod.ProvisionError, match="^RUNTIME_UNAVAILABLE$"):
        app.install()
    assert not rig.fetches and not rig.root.exists()


@posix
@pytest.mark.parametrize("stalled", ["headers", "redirect"])
@pytest.mark.parametrize("trigger", ["cancel", "timeout"])
def test_stalled_header_cannot_own_cache_after_cancel_or_deadline(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, stalled: str, trigger: str
) -> None:
    # Deliberately block regardless of socket timeout: model slow headers/DNS.
    # The obsolete call returns late, as another successful install finishes.
    entered, let_go, stopped = threading.Event(), threading.Event(), threading.Event()
    cancel = threading.Event()
    urls: list[str] = []

    def request(req: Any, *, timeout: int) -> Reply:
        urls.append(req.full_url)
        if stalled == "redirect" and len(urls) == 1:
            raise urllib.error.HTTPError(req.full_url, 302, "redirect", {
                "Location": "https://us.aws.cdn.hf.co/object"
            }, io.BytesIO())
        entered.set()
        if not let_go.wait(5):
            raise AssertionError("test timed out")
        # Returning a redirect must not start a new GET after cancellation.
        raise urllib.error.HTTPError(req.full_url, 302, "late redirect", {
            "Location": "https://us.aws.cdn.hf.co/late"
        }, io.BytesIO())

    wire = _REAL_OPEN
    @contextmanager
    def wrapped(name: str, size: int, stop: mod._WireStop) -> Iterator[Any]:
        try:
            with wire(name, size, stop) as response:
                yield response
        finally:
            stopped.set()

    monkeypatch.setattr(mod, "_open_asset", wrapped)
    monkeypatch.setattr(mod.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=request))
    monkeypatch.setattr(mod, "_OPEN_SECONDS", 0.25 if trigger == "timeout" else 30.0)
    result: list[str] = []

    def run() -> None:
        try:
            rig.service.install(cancelled=cancel.is_set)
        except mod.ProvisionError as exc:
            result.append(exc.code)

    installer = threading.Thread(target=run, daemon=True)
    installer.start()
    try:
        assert entered.wait(2)
        if trigger == "cancel":
            cancel.set()
        installer.join(2)
        assert not installer.is_alive()
        assert result == ["CANCELLED" if trigger == "cancel" else "DOWNLOAD_FAILED"]
        assert rig.service.cache_status() is mod.CacheStatus.MISSING
        assert not (rig.model.parent / mod._STAGE).exists()
        # Old producer is STILL stuck yet cannot block new install or write.
        monkeypatch.setattr(mod, "_open_asset", rig.fetch)
        assert rig.service.install() == rig.model
    finally:
        let_go.set()
        assert stopped.wait(2)
    assert len(urls) == (2 if stalled == "redirect" else 1)
    assert rig.service.cache_status() is mod.CacheStatus.READY


_REAL_OPEN = mod._open_asset


@posix
def test_late_dns_result_never_dials_after_abandon(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, let_go = threading.Event(), threading.Event()
    opened: list[bool] = []
    outcome: list[str] = []

    def late(*a: Any, **kw: Any) -> list[tuple[Any, ...]]:
        entered.set()
        assert let_go.wait(5)
        return [(mod.socket.AF_INET, mod.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 1))]

    def unexpected(*a: Any, **kw: Any) -> None:
        opened.append(True)
        raise AssertionError("no socket may be opened from an abandoned DNS result")

    monkeypatch.setattr(mod.socket, "getaddrinfo", late)
    monkeypatch.setattr(mod.socket, "socket", unexpected)
    wire = mod._WireStop()
    def run() -> None:
        try:
            wire.dial(("huggingface.co", 443), 20)
        except mod.ProvisionError as exc:
            outcome.append(exc.code)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    try:
        assert entered.wait(2)
        wire.stop()
    finally:
        let_go.set()
        t.join(2)
    assert not t.is_alive() and outcome == ["CANCELLED"] and not opened


@posix
def test_repeated_cancel_is_bounded_and_all_permits_recover(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two blocked simulated native lookups cannot spawn more detached workers.
    # Neither can write/publish after cancel; retry succeeds when they unwind.
    let_go = threading.Event()
    entered = [threading.Event(), threading.Event()]
    finished = [threading.Event(), threading.Event()]
    calls: list[str] = []

    @contextmanager
    def stalled(name: str, size: int, stop: mod._WireStop) -> Iterator[io.BytesIO]:
        i = len(calls)
        calls.append(name)
        entered[i].set()
        try:
            assert let_go.wait(5)
            if stop.stopped.is_set():
                raise mod.ProvisionError("CANCELLED")
            yield io.BytesIO(PAYLOADS[name])
        finally:
            finished[i].set()

    monkeypatch.setattr(mod, "_open_asset", stalled)
    try:
        for i in range(2):
            canceled = threading.Event()
            errors: list[str] = []

            def run(event: threading.Event, result: list[str]) -> None:
                try:
                    rig.service.install(cancelled=event.is_set)
                except mod.ProvisionError as exc:
                    result.append(exc.code)
            job = threading.Thread(target=run, args=(canceled, errors), daemon=True)
            job.start()
            assert entered[i].wait(2)
            canceled.set()
            job.join(2)
            assert not job.is_alive() and errors == ["CANCELLED"]
        with pytest.raises(mod.ProvisionError, match="^TRANSPORT_BUSY$"):
            rig.service.install()
        assert len(calls) == 2 and rig.service.cache_status() is mod.CacheStatus.MISSING
        assert not (rig.model.parent / mod._STAGE).exists()
    finally:
        let_go.set()
        assert all(done.wait(2) for done in finished)
    # Wait for the producers' finally blocks (not just their network calls).
    for _ in range(2):
        assert mod._TRANSPORT_SLOTS.acquire(timeout=2)
    for _ in range(2):
        mod._TRANSPORT_SLOTS.release()
    monkeypatch.setattr(mod, "_open_asset", rig.fetch)
    assert rig.service.install() == rig.model
    assert rig.service.cache_status() is mod.CacheStatus.READY


@posix
def test_tls_handshake_is_interruptible_and_releases_both_permits_without_network(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    class PausedTLS:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self.aborted = threading.Event()
            self.left = threading.Event()

        def do_handshake(self) -> None:
            self.entered.set()
            try:
                assert self.aborted.wait(4), "handshake was left to the socket timeout"
                raise OSError("closed")
            finally:
                self.left.set()

        def shutdown(self, how: int) -> None:
            assert how == mod.socket.SHUT_RDWR
            self.aborted.set()

        def close(self) -> None:
            pass

    sockets = [PausedTLS(), PausedTLS()]
    wrapped = iter(sockets)
    # Use the actual HTTPS handler/connection and the normal verifying context;
    # substitute only the TCP dial and the leaf TLS socket at the wire boundary.
    def fake_tcp(conn: Any) -> None:
        conn.sock = object()

    def wrap(context: Any, raw: object, **options: Any) -> PausedTLS:
        assert context.check_hostname and context.verify_mode == mod.ssl.CERT_REQUIRED
        assert options == {"server_hostname": "huggingface.co", "do_handshake_on_connect": False}
        return next(wrapped)

    monkeypatch.setattr(mod, "_open_asset", _REAL_OPEN)
    monkeypatch.setattr(mod.http.client.HTTPConnection, "connect", fake_tcp)
    monkeypatch.setattr(mod.ssl.SSLContext, "wrap_socket", wrap)

    def install(cancel: threading.Event, errors: list[str]) -> None:
        try:
            rig.service.install(cancelled=cancel.is_set)
        except mod.ProvisionError as exc:
            errors.append(exc.code)

    for tls in sockets:
        cancel = threading.Event()
        errors: list[str] = []
        caller = threading.Thread(target=install, args=(cancel, errors), daemon=True)
        caller.start()
        try:
            assert tls.entered.wait(2)
            cancel.set()
            caller.join(2)
            assert not caller.is_alive() and errors == ["CANCELLED"]
            assert tls.aborted.is_set() and tls.left.wait(2)
        finally:
            tls.aborted.set()  # only a test cleanup path
        assert rig.service.cache_status() is mod.CacheStatus.MISSING

    for _ in range(2):
        assert mod._TRANSPORT_SLOTS.acquire(timeout=2)
    for _ in range(2):
        mod._TRANSPORT_SLOTS.release()
    monkeypatch.setattr(mod, "_open_asset", rig.fetch)
    assert rig.service.install() == rig.model
