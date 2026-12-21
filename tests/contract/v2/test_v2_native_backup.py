"""Native-only backup IPC; no personal profile, online service or real credential."""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest
from test_v2_gate import material as gate_material  # noqa: F401 - synthetic verified-gate fixture

from syllva.core import backup_job
from syllva.core.stdio import _loop
from syllva.state.v2 import portable_format
from syllva.state.v2.portable_backup import BackupError

pytestmark = pytest.mark.contract
JOB, OTHER = "a" * 32, "b" * 32


def start(path, key=JOB):
    st = path.parent.stat()
    return {"v": 1, "t": "backup.start", "job": key, "destination": str(path),
            "parent_dev": st.st_dev, "parent_ino": st.st_ino}


def req(kind, key=JOB):
    return {"v": 1, "t": f"backup.{kind}", "job": key}


def terminal(api, key=JOB):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        reply = api.handle(req("status", key))
        if reply.get("state") != "RUNNING":
            return reply
        time.sleep(.005)
    pytest.fail("job did not finish")


@pytest.mark.parametrize("changes", [
    {"job": "bad"}, {"job": 1}, {"parent_dev": True}, {"parent_ino": -1},
    {"destination": "/tmp/../sample.syllvabackup"}, {"destination": "relative.syllvabackup"},
    {"destination": "/tmp/notes.pdf"}, {"destination": 1}, {"target": "unused"},
    {"v": True}, {"job": "A" * 32}, {"destination": "/bad\x00name.syllvabackup"},
])
def test_strict_request_never_opens_any_destination(v2_db, tmp_path, changes, monkeypatch):
    called = []
    monkeypatch.setattr(backup_job, "export_backup", lambda *a, **kw: called.append(True))
    api = backup_job.NativeBackup(v2_db)
    assert api.handle(start(tmp_path / "synthetic.syllvabackup") | changes)["t"] == "backup.refused"
    api.close()
    assert not called


@pytest.mark.parametrize(("result", "state", "code"), [
    ("late", "SAVED", ""), ("cancel", "CANCELLED", ""), ("NO_SPACE", "FAILED", "NO_SPACE"),
    ("PUBLISHED_TARGET_CHANGED", "UNCERTAIN", "PUBLISHED_TARGET_CHANGED"),
    ("PUBLISHED_CLEANUP_INCOMPLETE", "UNCERTAIN", "PUBLISHED_CLEANUP_INCOMPLETE"),
    ("PUBLISHED_SYNC_UNCONFIRMED", "UNCERTAIN", "PUBLISHED_SYNC_UNCONFIRMED"),
    ("unknown", "UNCERTAIN", "OUTCOME_UNKNOWN"), ("internal-private-detail", "UNCERTAIN", "OUTCOME_UNKNOWN"),
])
def test_exact_job_lifetime_cancellation_and_terminal_mapping(v2_db, tmp_path, monkeypatch, result, state, code):
    entered, release = threading.Event(), threading.Event()
    seen = []
    def export(_db, path, *, cancelled, expected_parent):
        seen.append((path, expected_parent))
        entered.set()
        assert release.wait(4) and cancelled()
        if result == "unknown":
            raise RuntimeError("synthetic path-shaped error")
        if result != "late":
            raise BackupError("CANCELLED" if result == "cancel" else result)

    monkeypatch.setattr(backup_job, "export_backup", export)
    api = backup_job.NativeBackup(v2_db)
    path = tmp_path / "synthetic.syllvabackup"
    msg = start(path)
    try:
        assert api.handle(msg)["state"] == "RUNNING" and entered.wait(2)
        assert api.handle(start(path, OTHER))["code"] == "BUSY"
        assert api.handle(req("cancel", OTHER))["code"] == "UNKNOWN_JOB"
        assert api.handle(req("status") | {"destination": str(path)})["code"] == "BAD_REQUEST"
        assert api.handle(req("cancel"))["state"] == "RUNNING"  # never infer cancel after publication
        release.set()
        assert terminal(api) == {"t": "backup.state", "job": JOB, "state": state, "code": code}
        assert api.handle(msg)["code"] == "DUPLICATE_JOB"
        assert seen == [(path, (msg["parent_dev"], msg["parent_ino"]))]
        assert str(path) not in json.dumps(api.handle(req("status")))
    finally:
        release.set()
        api.close()
    assert api.handle(start(path, OTHER))["code"] == "STOPPING"


@pytest.mark.skipif(sys.platform == "win32", reason="export requires a POSIX filesystem")
def test_native_limit_refusal_is_explicit_without_publishing(v2_db, tmp_path, monkeypatch):
    # Real native worker + exporter; only the size bound is a small test fixture.
    monkeypatch.setattr(portable_format, "MAX_DB", 4096)
    path = tmp_path / "does-not-fit.syllvabackup"
    api = backup_job.NativeBackup(v2_db)
    try:
        assert api.handle(start(path))["state"] == "RUNNING"
        assert terminal(api) == {"t": "backup.state", "job": JOB, "state": "FAILED", "code": "BACKUP_LIMIT"}
        assert not path.exists()
        assert not list(tmp_path.glob(".syllva-backup-*")) and v2_db.lock.held
    finally:
        api.close()


@pytest.mark.skipif(sys.platform == "win32", reason="export requires a POSIX filesystem")
def test_selected_directory_identity_is_bound_before_first_write(v2_db, tmp_path):
    folder = tmp_path / "selected"
    folder.mkdir()
    path = folder / "backup.syllvabackup"
    msg = start(path)
    folder.rename(tmp_path / "original")
    folder.mkdir()
    api = backup_job.NativeBackup(v2_db)
    try:
        api.handle(msg)
        assert terminal(api)["code"] == "TARGET_CHANGED"
        assert not list(folder.iterdir()) and not list((tmp_path / "original").iterdir())
    finally:
        api.close()


class Pipe:
    def __init__(self):
        self.input, self.output = queue.Queue(), queue.Queue()
    def read(self):
        return self.input.get()
    def send(self, data):
        self.output.put(data)
    def ask(self, data):
        self.input.put(data)
        return self.output.get(timeout=5)


@pytest.mark.parametrize("quit_message", [None, {"v": 1, "t": "shutdown"}])
def test_heartbeat_and_close_join_worker_before_releasing_database(v2_db, tmp_path, monkeypatch, quit_message):
    entered, cancelled_event, unwound, release = (threading.Event() for _ in range(4))
    def export(_db, _path, *, cancelled, expected_parent):
        entered.set()
        deadline = time.monotonic() + 5
        while not cancelled():
            assert time.monotonic() < deadline
            time.sleep(.005)
        cancelled_event.set()
        assert _db.lock.held and release.wait(5)
        unwound.set()
        raise BackupError("CANCELLED")
    monkeypatch.setattr(backup_job, "export_backup", export)
    api, pipe, exits = backup_job.NativeBackup(v2_db), Pipe(), []
    def run():
        try:
            exits.append(_loop(pipe, None, backups=api))
        finally:
            api.close()
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert pipe.ask(start(tmp_path / "synthetic.syllvabackup"))["state"] == "RUNNING"
        assert entered.wait(2)
        assert pipe.ask({"t": "ping", "v": 1, "seq": 8}) == {"t": "pong", "seq": 8}
        pipe.input.put(quit_message)
        assert cancelled_event.wait(2)
        assert thread.is_alive() and not unwound.is_set()
    finally:
        release.set()
        pipe.input.put(None)  # release the independent stdin reader after shutdown
        thread.join(5)
    assert unwound.is_set() and not thread.is_alive()
    assert exits == [0 if quit_message else 5]


@pytest.mark.skipif(sys.platform == "win32", reason="requires online POSIX export")
def test_confirmed_gate_preempts_db_copy_and_heartbeat_continues(v2_db, tmp_path, monkeypatch, request):
    synthetic_material = request.getfixturevalue("gate_material")
    from test_v2_gate import SECRET, SESSION, WINDOW, Sessions, _begin, _mac

    from syllva.core.secret import Secret
    from syllva.gate.service import GateService
    sessions = Sessions()
    writer = v2_db.writer()
    service = GateService(writer, sessions.alive, secret=Secret(SECRET), shell_version="fixture")
    nonce = _begin(service, synthetic_material, SESSION, WINDOW)
    proof = _mac(nonce, service.view(nonce, WINDOW)["request_hash"])
    entered = threading.Event()
    snapshot = writer.snapshot_to
    def slow_snapshot(copy, progress):
        def checkpoint(*args):
            entered.set()
            until = time.monotonic() + 4
            while not writer._gate_priority.locked():
                assert time.monotonic() < until, "gate did not get priority"
                time.sleep(.003)
            progress(*args)
        return snapshot(copy, checkpoint)
    monkeypatch.setattr(writer, "snapshot_to", slow_snapshot)
    api, pipe = backup_job.NativeBackup(v2_db), Pipe()
    thread = threading.Thread(target=_loop, args=(pipe, sessions, service, api))
    thread.start()
    target = tmp_path / "new.syllvabackup"
    try:
        assert pipe.ask(start(target))["state"] == "RUNNING" and entered.wait(2)
        reply = pipe.ask({"t": "gate.confirm", "v": 1, "nonce_id": nonce, "window_label": WINDOW, "mac_b64": proof})
        assert reply["status"] == "COMMITTED"
        assert pipe.ask({"t": "ping", "v": 1, "seq": 9}) == {"t": "pong", "seq": 9}
        assert terminal(api)["code"] == "LIBRARY_BUSY" and not target.exists()
        assert v2_db.connection.execute("SELECT COUNT(*) FROM human_gate_log").fetchone()[0] == 1
    finally:
        pipe.input.put(None)
        thread.join(5)
        api.close()


@pytest.mark.parametrize("hello", ["darwin", "linux"])
def test_real_stdio_transport_against_synthetic_library(tmp_path, hello):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from support.shell_sim import ShellSim
    shell = ShellSim(tmp_path / "library")
    destination = tmp_path / "test-only.syllvabackup"
    try:
        shell.hello(platform=hello)
        shell.send(start(destination))
        reply = shell.recv()
        if hello != sys.platform or hello != "darwin":
            assert reply["code"] == "UNKNOWN_TYPE" and not destination.exists()
            return
        assert (reply["t"], reply["state"], reply["job"]) == ("backup.state", "RUNNING", JOB)
        deadline = time.monotonic() + 10
        while reply["state"] == "RUNNING":
            assert time.monotonic() < deadline
            shell.send(req("status"))
            reply = shell.recv()
            time.sleep(.01)
        assert reply == {"v": 1, "t": "backup.state", "job": JOB, "state": "SAVED", "code": ""}
        with zipfile.ZipFile(destination) as package:
            assert set(package.namelist()) == {"manifest.json", "state.sqlite3"}
            assert json.loads(package.read("manifest.json"))["blob_count"] == 0
        assert destination.name.encode() not in b"".join(shell.raw_stdout) + shell.stderr
        for file in (tmp_path / "library/logs").glob("*"):
            if file.is_file():
                assert destination.name.encode() not in file.read_bytes()
    finally:
        shell.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="publish requires local POSIX hard links")
@pytest.mark.parametrize("cleanup_error", [FileExistsError, MemoryError])
def test_after_publication_precedence_over_existing_or_late_cancel(v2_db, tmp_path, monkeypatch, cleanup_error):
    from syllva.state.v2 import portable_backup
    target = tmp_path / "sample.syllvabackup"
    def cleanup(*_args):
        assert target.is_file()
        raise cleanup_error()
    monkeypatch.setattr(portable_backup, "_verify_published", cleanup)
    with pytest.raises(BackupError) as caught:
        portable_backup.export_backup(v2_db, target, cancelled=target.exists)
    assert caught.value.code == "PUBLISHED_CLEANUP_INCOMPLETE"
    with zipfile.ZipFile(target) as saved:
        assert saved.testzip() is None


class Polls:
    def handle(self, message):
        assert message["t"] == "backup.status"
        return {"t": "backup.state"}


@pytest.mark.parametrize("late", [False, True])
def test_continuous_status_and_invalid_or_late_pings_cannot_keep_a_shell_alive(late):
    # Clock ticks are assigned explicitly; the queue remains active throughout.
    pipe, now, exits = Pipe(), [0.0], []
    thread = threading.Thread(target=lambda: exits.append(_loop(pipe, None, backups=Polls(), clock=lambda: now[0])))
    thread.start()
    try:
        assert pipe.ask(req("status")) == {"t": "backup.state"}
        for second in range(1, 30):
            now[0] = float(second)
            assert pipe.ask(req("status")) == {"t": "backup.state"}
            if second == 28:
                assert pipe.ask({"t": "ping", "v": 1, "seq": True}) == {"t": "pong", "seq": None}
        now[0] = 31.0
        pipe.input.put({"t": "ping", "v": 1, "seq": 17} if late else req("status"))
        thread.join(2)
        assert not thread.is_alive() and exits == [5]
        assert pipe.output.empty()
    finally:
        pipe.input.put(None)
        thread.join(2)


def test_timely_ping_queued_behind_another_reply_counts_on_arrival_and_preserves_fifo():
    entered, release, ping_already_queued = (threading.Event() for _ in range(3))
    now, exits = [0.0], []

    class Session:
        def issue_bootstrap(self, _label):
            entered.set()
            assert release.wait(5)
            return "synthetic-token"

    class TimedPipe(Pipe):
        def read(self):
            msg = super().read()
            # The single reader already observed and enqueued the previous ping.
            if msg is not None and msg.get("t") == "backup.status":
                ping_already_queued.set()
            return msg

    pipe = TimedPipe()
    thread = threading.Thread(target=lambda: exits.append(_loop(pipe, Session(), backups=Polls(), clock=lambda: now[0])))
    thread.start()
    try:
        pipe.input.put({"t": "session.bootstrap", "v": 1, "window_label": "main"})
        assert entered.wait(2)
        now[0] = 29.0
        pipe.input.put({"t": "ping", "v": 1, "seq": 2})
        pipe.input.put(req("status"))
        assert ping_already_queued.wait(2)
        now[0] = 40.0
        release.set()
        assert [pipe.output.get(timeout=2)["t"] for _ in range(3)] == ["session.bootstrap_ok", "pong", "backup.state"]
        assert pipe.ask({"t": "shutdown", "v": 1}) == {"t": "bye"}
        thread.join(2)
        assert exits == [0]
    finally:
        release.set()
        pipe.input.put(None)
        thread.join(2)
