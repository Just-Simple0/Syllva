"""The private restore entry on synthetic files, never a user's live library."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_v2_portable_backup import put

from syllva.core import backup_job
from syllva.library.paths import layout
from syllva.state.v2 import portable_restore as restore
from syllva.state.v2 import portable_restore_tree as publication
from syllva.state.v2.database import open_database
from syllva.state.v2.portable_backup import BackupError, export_backup

pytestmark = pytest.mark.contract
JOB, OTHER = "3" * 32, "4" * 32
posix = pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="native exclusive publication")


def request(source, target, key=JOB):
    info, parent = source.stat(), target.parent.stat()
    return {"v": 1, "t": "restore.start", "job": key, "source": str(source), "destination": str(target),
            "source_identity": list(restore._identity(info)), "parent_dev": parent.st_dev, "parent_ino": parent.st_ino}


def status(key=JOB):
    return {"v": 1, "t": "restore.status", "job": key}


def read_terminal(api):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        reply = api.handle(status())
        if reply.get("state") != "RUNNING":
            return reply
        time.sleep(.005)
    pytest.fail("restore did not finish")


@pytest.fixture
def paths(tmp_path):
    source = tmp_path / "synthetic-archive.syllvabackup"
    source.write_bytes(b"selection")
    parent = tmp_path / "selected-parent"
    parent.mkdir()
    return source, parent / "synthetic-restore"


@pytest.mark.parametrize("bad", [
    {"t": "restore.open"}, {"source_identity": []}, {"source_identity": [1, 2, 3, -4, None]},
    {"source_identity": [True, 2, 3, 4, 5]}, {"source": "relative.syllvabackup"},
    {"source": "/fixture/other.pdf"}, {"parent_dev": -1}, {"job": JOB.upper().replace("3", "Z")},
    {"v": False}, {"destination": "relative"}, {"replace": True},
])
def test_restore_requires_exact_native_selection_without_any_io(v2_db, paths, monkeypatch, bad):
    calls = []
    monkeypatch.setattr(backup_job, "restore_backup", lambda *a, **kw: calls.append((a, kw)))
    api = backup_job.NativeBackup(v2_db)
    source, target = paths
    try:
        assert api.handle(request(source, target) | bad)["code"] in {"BAD_REQUEST", "INVALID_BACKUP", "INVALID_TARGET"}
    finally:
        api.close()
    assert not calls and not list(target.parent.iterdir())


@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_single_worker_and_no_cross_operation_cancel(v2_db, paths, monkeypatch, operation):
    entered, release = threading.Event(), threading.Event()
    cancelled_after_release, signals = [], []

    def work(*args, cancelled, **kwargs):
        signals.append(cancelled)
        entered.set()
        assert release.wait(4)
        cancelled_after_release.append(cancelled())
        if cancelled():
            raise BackupError("CANCELLED")

    monkeypatch.setattr(backup_job, "restore_backup", work)
    monkeypatch.setattr(backup_job, "export_backup", work)
    source, target = paths
    reply = request(source, target)
    part = source.parent.stat()
    backup = {"v": 1, "t": "backup.start", "job": OTHER, "destination": str(source),
              "parent_dev": part.st_dev, "parent_ino": part.st_ino}
    running, blocked, wrong, right = (
        (reply, backup, "backup", "restore") if operation == "restore" else (backup, reply, "restore", "backup")
    )
    api = backup_job.NativeBackup(v2_db)
    try:
        assert api.handle(running)["state"] == "RUNNING" and entered.wait(2)
        assert api.handle(blocked)["code"] == "BUSY"
        ask = {"v": 1, "t": f"{wrong}.cancel", "job": running["job"]}
        assert api.handle(ask)["code"] == "UNKNOWN_JOB" and not signals[0]()
        assert api.handle({"v": 1, "t": f"{right}.status", "job": running["job"], "source": str(source)})["code"] == "BAD_REQUEST"
        assert api.handle(ask | {"t": f"{right}.cancel"})["state"] == "RUNNING"
    finally:
        release.set()
        api.close()
    assert cancelled_after_release == [True]


@posix
@pytest.mark.parametrize("change", ["source-replaced", "source-edited", "different-parent", "changed-during-copy"])
def test_verified_choice_identity_is_rechecked_before_writes_and_publication(v2_db, paths, monkeypatch, change):
    source, target = paths
    source.unlink()
    export_backup(v2_db, source)
    selected = request(source, target)
    entered = []
    original_workspace, unpack = restore.new_workspace, restore._unpack

    def enter(*args, **kwargs):
        entered.append(True)
        return original_workspace(*args, **kwargs)

    def changed(*args, **kwargs):
        unpack(*args, **kwargs)
        info = source.stat()
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns - 1_000_000_000))

    monkeypatch.setattr(restore, "new_workspace", enter)
    if change == "source-replaced":
        old = source.with_name("before-selection")
        source.rename(old)
        source.write_bytes(old.read_bytes())
    if change == "source-edited":
        info = source.stat()
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns - 1_000_000_000))
    if change == "different-parent":
        target.parent.rename(source.parent / "old-parent")
        target.parent.mkdir()
    if change == "changed-during-copy":
        monkeypatch.setattr(restore, "_unpack", changed)
    api = backup_job.NativeBackup(v2_db)
    try:
        api.handle(selected)
        assert read_terminal(api) == {"t": "restore.state", "job": JOB, "state": "FAILED",
                                      "code": "TARGET_CHANGED" if change == "different-parent" else "BACKUP_CHANGED"}
        assert entered == ([True] if change in ("different-parent", "changed-during-copy") else [])
        assert not list(target.parent.iterdir())
        assert not list((source.parent / "old-parent").glob("*"))
        assert v2_db.lock.held
    finally:
        api.close()


@posix
def test_directory_cleanup_error_after_publish_is_not_cancelled_and_keeps_restored_tree(v2_db, paths, monkeypatch):
    source, target = paths
    source.unlink()
    export_backup(v2_db, source)
    directory = publication._directory

    @contextmanager
    def fail_on_close(path, parent=None):
        with directory(path, parent) as fd:
            yield fd
            if path == target.parent.resolve() and target.exists():
                raise OSError("synthetic parent close")

    monkeypatch.setattr(publication, "_directory", fail_on_close)
    with pytest.raises(BackupError) as exc:
        restore.restore_backup(v2_db.layout, source, target, cancelled=target.exists)
    assert exc.value.code == "PUBLISHED_CLEANUP_INCOMPLETE"
    assert (target / "state.sqlite3").is_file() and source.is_file()


@pytest.mark.parametrize("hello", ["darwin", "linux"])
def test_real_stdio_restore_stays_inactive_and_paths_are_not_returned(v2_db, paths, tmp_path, hello):
    if sys.platform not in ("darwin", "linux"):
        pytest.skip("building the synthetic archive requires POSIX")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from support.shell_sim import ShellSim
    source, target = paths
    source.unlink()
    key, _ = put(v2_db, b"synthetic material")
    export_backup(v2_db, source)
    original = source.read_bytes()
    active = tmp_path / "active-test-library"
    sim = ShellSim(active)
    try:
        sim.hello(platform=hello)
        sim.send(request(source, target))
        reply = sim.recv()
        if sys.platform != "darwin" or hello != "darwin":
            assert reply["code"] == "UNKNOWN_TYPE" and not target.exists()
            return
        until = time.monotonic() + 5
        while reply["state"] == "RUNNING":
            assert time.monotonic() < until
            sim.send(status())
            reply = sim.recv()
            time.sleep(.01)
        assert reply == {"v": 1, "t": "restore.state", "job": JOB, "state": "RESTORED", "code": ""}
        assert (target / "db.lock").read_bytes() == b"" and source.read_bytes() == original
        assert (target / "blobs" / key[:2] / key).read_bytes() == b"synthetic material"
        with open_database(layout(target)) as restored:
            assert not restored.applied_migrations
            assert restored.connection.execute("SELECT count(*) FROM canvas_profile").fetchone()[0] == 0
        logs = b"".join(p.read_bytes() for p in (active / "logs").iterdir() if p.is_file())
        all_output = b"".join(sim.raw_stdout) + sim.stderr + logs
        assert source.name.encode() not in all_output and target.name.encode() not in all_output
        assert str(source) not in json.dumps(reply)
    finally:
        sim.stop()


def test_restore_quit_cancels_and_waits_for_the_worker(v2_db, paths, monkeypatch):
    from test_v2_native_backup import Pipe

    from syllva.core.stdio import _loop

    # An ordinary prolonged file copy, not a real app or external dependency.
    started, observed_cancel, release = (threading.Event() for _ in range(3))
    def restore(*args, cancelled, **kwargs):
        started.set()
        deadline = time.monotonic() + 4
        while not cancelled():
            assert time.monotonic() < deadline
            time.sleep(.005)
        observed_cancel.set()
        assert v2_db.lock.held and release.wait(4)
        raise BackupError("CANCELLED")

    monkeypatch.setattr(backup_job, "restore_backup", restore)
    api, pipe, exits = backup_job.NativeBackup(v2_db), Pipe(), []
    def simulate():
        try:
            exits.append(_loop(pipe, None, backups=api))
        finally:
            api.close()
    core = threading.Thread(target=simulate)
    core.start()
    try:
        assert pipe.ask(request(*paths))["state"] == "RUNNING" and started.wait(2)
        assert pipe.ask({"v": 1, "t": "ping", "seq": 4}) == {"t": "pong", "seq": 4}
        assert pipe.ask({"v": 1, "t": "shutdown"}) == {"t": "bye"}
        assert observed_cancel.wait(2) and core.is_alive()
    finally:
        release.set()
        pipe.input.put(None)
        core.join(4)
    assert not core.is_alive() and exits == [0] and not paths[1].exists()
