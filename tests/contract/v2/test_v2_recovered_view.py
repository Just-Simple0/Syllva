"""A recovered library stays an input; only private fixture scratch is writable."""
from __future__ import annotations

import base64
import errno
import hashlib
import io
import os
import socket
import sqlite3
import sys
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_v2_intake_local import make_pdf_bytes

from syllva.core import recovered_view
from syllva.core.recovered_view import (
    RecoveredViewError,
    open_recovered_view,
    preflight_recovered_view,
)
from syllva.core.secret import Secret
from syllva.gate import mac
from syllva.gate.service import GateService
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.library.dblock import DatabaseLock, DatabaseLocked
from syllva.library.paths import layout
from syllva.state.v2.database import open_database
from syllva.state.v2.portable_backup import export_backup
from syllva.state.v2.portable_restore import restore_backup
from syllva.study.consolidated_notes import ConsolidatedNotes
from syllva.study.exam_drafts import ExamDrafts
from syllva.study.practice_store import PracticeStore

pytestmark = [
    pytest.mark.contract,
    pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="native recovered readonly fixture"),
]
STAMP = "2026-01-01T00:00:00Z"
TRANSCRIPT = "[00:01:00] synthetic Korean 강의 기록.\n"


@pytest.fixture
def recovered(tmp_path, request):
    case = getattr(request, "param", "")
    mock = case == "mock-with-newer-correct"
    active = layout(tmp_path / "ordinary")
    backup, restored = tmp_path / "class.syllvabackup", tmp_path / "restored"
    scratch = (tmp_path / "private").resolve()
    scratch.mkdir(mode=0o700)
    pdf = make_pdf_bytes(["First synthetic lecture page"])
    with open_database(active) as db:
        db.connection.execute("INSERT INTO courses(course_key,name,code,semester,created_at) "
                              "VALUES('NET','Synthetic course','NET','fixture',?)", (STAMP,))
        intake = LocalIntake(db.writer(), BlobStore(active.blobs_dir, active.tmp_dir))
        item = intake.receive(io.BytesIO(pdf), display_name="Lec.1 fixture.pdf",
                              mime_type="application/pdf", course_hint="NET")
        assert intake.classify(item.candidate_id).state == "AUTO_CONFIRMED"
        lecture = intake.process(item.candidate_id)
        item = intake.receive(io.BytesIO(TRANSCRIPT.encode()), display_name="fixture.txt")
        intake.classify(item.candidate_id)
        item = intake.confirm(item.candidate_id, course_key="NET", kind="TRANSCRIPT")
        transcript = intake.process(item.candidate_id)
        assert transcript.state == lecture.state == "READY"

        draft = ExamDrafts(db.writer(), intake.blobs)
        exam, revision = draft.save({"exam_id": None, "expected_revision": 0, "course_key": "NET",
                                     "title": "Fixture exam", "notice_revision": "notice-1", "ranges": [
                                         {"material_id": lecture.material_id, "source_version": 1, "unit": "PAGE",
                                          "start": 1, "end": 1},
                                     ]})
        secret = b"X" * 32
        gate = GateService(db.writer(), lambda _: True, secret=Secret(secret), shell_version="fixture",
                           exam_target=lambda _writer, exam_id: draft.confirmation_target(exam_id))

        def confirm(action, subject, params):
            nonce = gate.begin("fixture", "main", action, subject, params)
            proof = gate.view(nonce, "main")["request_hash"]
            signed = base64.urlsafe_b64encode(mac.compute(secret, nonce, proof)).decode().rstrip("=")
            assert gate.confirm(nonce, "main", signed)["status"] == "COMMITTED"

        confirm("VERIFY_MATERIAL", lecture.material_id, {"material_id": lecture.material_id})
        confirm("CONFIRM_EXAM_SCOPE", exam, {"exam_id": exam, "material_ids": [lecture.material_id]})

        def alive(_):
            return True

        def lease(_):
            return nullcontext(True)

        notes = ConsolidatedNotes(db.writer(), draft)
        citations = notes.snapshot(exam)["locators"]
        assert citations
        note = {"scope_revision": revision, "section": 1, "expected_revision": 0, "title": "Recorded note",
                "body": "The note is retained.", "change_reason": "Fixture", "citation": citations[0]}
        preview = notes.edit(exam, note, save=False, session="fixture", alive=alive, lease=lease)
        notes.edit(exam, {**note, "preview_token": preview["preview_token"]},
                   save=True, session="fixture", alive=alive, lease=lease)
        practice = PracticeStore(db.writer(), draft)
        prompt = {"locator": citations[0], "question": "Recorded question?",
                  "choices": ["First", "Second"], "correct_choice": 1, "explanation": "Historical explanation"}
        supplied = {"questions": [prompt, {**prompt, "question": "Second question?"}]} if mock else prompt
        practice.author(exam, {**supplied, "revision": revision}, session="fixture",
                        session_alive=alive, session_lease=lease)

        def submit(choice):
            attempt = practice.start(exam, "fixture", "main", {"revision": revision, "retry_of": None},
                                     session_alive=alive, session_lease=lease)
            body = {"choices": {"Q1": choice, "Q2": 1}} if mock else {"selected_choice": choice}
            return practice.submit(exam, attempt["attempt_id"], "fixture", "main", body,
                                   session_alive=alive, session_lease=lease)["outcome"]

        assert submit(0) == "WRONG"
        if case.endswith("-with-newer-correct"):
            for _ in range(51):
                assert submit(1) == "CORRECT"
        # The recovered view must not re-enable this unfinished attempt.
        practice.start(exam, "fixture", "main", {"revision": revision, "retry_of": None},
                       session_alive=alive, session_lease=lease)

        if case == "replaced":
            pdf = make_pdf_bytes(["Unverified second source revision"])
            revised = intake.replace(lecture.material_id, io.BytesIO(pdf), display_name="Lec.1 fixture.pdf")
            assert intake.process(revised.candidate_id).state == "READY"
        if case in ("image-only", "unaudited-image"):
            pdf = make_pdf_bytes([None, None])
            scan = intake.receive(io.BytesIO(pdf), display_name="Lec.9 scan.pdf",
                                  mime_type="application/pdf", course_hint="NET")
            assert intake.classify(scan.candidate_id).state == "AUTO_CONFIRMED"
            scan = intake.process(scan.candidate_id)
            assert scan.state == "FAILED"
            if case == "unaudited-image":
                db.connection.execute("UPDATE intake_candidates SET reason_code='PROCESSING_ERROR' WHERE candidate_id=?",
                                      (scan.candidate_id,))
        export_backup(db, backup)
    restore_backup(active, backup, restored)
    backup.unlink()
    return active, restored, scratch, lecture.material_id, transcript.material_id, exam, pdf


def _id(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def _open(path, scratch):
    return open_recovered_view(path, selected_identity=_id(path), scratch_parent=scratch)


def _tree(path):
    files = sorted(path.rglob("*"))
    return [(p.relative_to(path), p.stat().st_mode, p.stat().st_mtime_ns,
             hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None) for p in files]


def _failure(code, caught):
    assert type(caught.value) is RecoveredViewError
    assert caught.value.code == str(caught.value) == code


def test_view_round_trip_is_detached_read_only_and_never_opens_default(recovered, monkeypatch):
    active, root, scratch, lecture, transcript, exam, pdf = recovered
    expected, unchanged = _tree(active.root), _tree(root)
    monkeypatch.setenv("SYLLVA_DATA_DIR", str(active.root))
    sqlite = sqlite3.connect
    opened = []

    def connect(database_name, *args, **kwargs):
        if database_name != ":memory:":
            assert isinstance(database_name, str) and database_name.startswith(scratch.as_uri() + "/")
            assert database_name.endswith("?mode=ro&immutable=1")
        opened.append(database_name)
        return sqlite(database_name, *args, **kwargs)

    def no_network(*args, **kwargs):
        pytest.fail("recovered reader tried to open a socket")

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(socket, "socket", no_network)
    with _open(root, scratch) as view:
        assert _tree(root) == unchanged
        assert len(list(scratch.iterdir())) == 1
        assert {p.name for p in next(scratch.iterdir()).iterdir()} == {"db.lock", "state.sqlite3"}
        listing = view.catalog()["items"]
        assert {entry["material_id"] for entry in listing} == {lecture, transcript}
        assert next(entry for entry in listing if entry["material_id"] == lecture)["recorded_material_verified"]
        with view.pdf(lecture, 1) as original:
            assert original.source_status == "READY"
            handle = original.stream
            assert not handle.writable()
            assert handle.read() == pdf
            with pytest.raises(RecoveredViewError) as caught:
                view.transcript(transcript, 1)
            _failure("VIEW_BUSY", caught)
        assert view.transcript(transcript, 1) == TRANSCRIPT
        assert view.notes(exam) == [{"section": 1, "revision": 1, "title": "Recorded note",
                                     "body": "The note is retained.", "evidence_status": "HISTORICAL",
                                     "citation": None}]
        misses = view.wrong_answers(exam)
        assert len(misses) == 1 and misses[0]["selected_choice"] == 0
        assert misses[0]["question_id"] == "Q1" and misses[0]["evidence_status"] == "HISTORICAL"
        assert "session_digest" not in misses[0] and "correct_choice" not in misses[0]
        with pytest.raises(sqlite3.OperationalError):
            view._db.execute("DELETE FROM materials")
        with pytest.raises(RecoveredViewError) as busy, _open(root, scratch):
            pytest.fail("opened two offline sessions")
        _failure("VIEW_BUSY", busy)
    assert len(opened) == 2 and opened[-1] == ":memory:"  # bundled schema reference only
    assert not list(scratch.iterdir()) and _tree(active.root) == expected and _tree(root) == unchanged
    with pytest.raises(RecoveredViewError) as caught:
        view.catalog()
    _failure("VIEW_CLOSED", caught)


@pytest.mark.parametrize("marker", ["db.lock", "state.sqlite3-wal", "state.sqlite3-shm", "state.sqlite3-journal"])
def test_lock_or_sidecar_never_touches_sqlite_or_creates_a_session(recovered, marker, monkeypatch):
    active, root, scratch, *_ = recovered
    def no_sqlite(*args, **kwargs):
        pytest.fail("not inactive, must not open SQLite")
    monkeypatch.setattr(sqlite3, "connect", no_sqlite)
    (root / marker).write_bytes(b"synthetic marker")
    with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
        pytest.fail("accepted a live or previously activated folder")
    _failure("NOT_INACTIVE", caught)
    assert not list(scratch.iterdir()) and (root / marker).read_bytes() == b"synthetic marker"
    with pytest.raises(RecoveredViewError) as caught, _open(active.root, scratch):
        pytest.fail("accepted the ordinary library")
    _failure("NOT_INACTIVE", caught)


@pytest.mark.parametrize("cause", ["missing-db", "missing-blob", "unknown-schema", "mismatched-picked-folder", "unsafe-scratch"])
def test_missing_foreign_or_moved_input_refuses_without_source_writes(recovered, cause):
    _, root, scratch, *_ = recovered
    expected = _id(root)
    if cause == "missing-db":
        (root / "state.sqlite3").unlink()
    if cause == "missing-blob":
        next(p for p in (root / "blobs").rglob("*") if p.is_file()).unlink()
    if cause == "unknown-schema":
        with sqlite3.connect(root / "state.sqlite3") as db:
            db.execute("CREATE TABLE future_schema(unsupported TEXT)")
        db.close()
    if cause == "mismatched-picked-folder":
        previous = root.with_name("selected-before-move")
        root.rename(previous)
        root.mkdir()
    if cause == "unsafe-scratch":
        scratch.chmod(0o755)
    before = _tree(root)
    with pytest.raises(RecoveredViewError) as caught, open_recovered_view(
        root, selected_identity=expected, scratch_parent=scratch,
    ):
        pytest.fail("accepted an invalid recovery")
    _failure({"missing-db": "INVALID_LIBRARY", "missing-blob": "INVALID_LIBRARY",
              "unknown-schema": "UNSUPPORTED_LIBRARY", "mismatched-picked-folder": "SELECTION_CHANGED",
              "unsafe-scratch": "VIEW_UNAVAILABLE"}[cause], caught)
    assert not list(scratch.iterdir()) and _tree(root) == before


def test_read_rejects_stale_version_corrupted_blob_and_new_active_marker(recovered):
    _, root, scratch, lecture, _, _, pdf = recovered
    key = hashlib.sha256(pdf).hexdigest()
    asset = root / "blobs" / key[:2] / key
    with _open(root, scratch) as view:
        with pytest.raises(RecoveredViewError) as caught, view.pdf(lecture, 99):
            pytest.fail("returned a different version")
        _failure("SOURCE_STALE", caught)
        asset.chmod(0o600)
        asset.write_bytes(pdf[:-1] + (b"X" if pdf[-1:] != b"X" else b"Y"))
        with pytest.raises(RecoveredViewError) as caught, view.pdf(lecture, 1):
            pytest.fail("leaked unverified prefix or returned corrupt bytes")
        _failure("INCOMPLETE_LIBRARY", caught)
        # Unexpected changes to the real lock inode invalidate the view.
        # A cooperating normal Core cannot write the inode while it's leased.
        marker = root / "db.lock"
        marker.write_bytes(b"synthetic")
        with pytest.raises(RecoveredViewError) as caught:
            view.catalog()
        _failure("SELECTION_CHANGED", caught)
        marker.unlink()
        with pytest.raises(RecoveredViewError) as caught:
            view.catalog()
        _failure("SELECTION_CHANGED", caught)
    assert not list(scratch.iterdir())


def test_cancel_and_caller_eof_clean_temporary_session(recovered):
    _, root, scratch, lecture, *_ = recovered

    def cancelled_after_start():
        return bool(list(scratch.iterdir()))

    with pytest.raises(RecoveredViewError) as caught, open_recovered_view(
        root, selected_identity=_id(root), scratch_parent=scratch, cancelled=cancelled_after_start,
    ):
        pytest.fail("cancel did not stop the snapshot")
    _failure("CANCELLED", caught)
    assert not list(scratch.iterdir())

    def caller():
        with _open(root, scratch) as view, view.pdf(lecture, 1) as original:
            yield view, original.stream

    command_loop = caller()
    lease, asset = next(command_loop)
    assert list(scratch.iterdir()) and not asset.closed
    command_loop.close()  # A future command loop must unwind this context on stdin EOF.
    assert not list(scratch.iterdir()) and asset.closed
    with pytest.raises(RecoveredViewError) as caught:
        lease.catalog()
    _failure("VIEW_CLOSED", caught)


def test_source_change_during_snapshot_refuses_before_opening_sqlite(recovered, monkeypatch):
    _, root, scratch, *_ = recovered
    copy = recovered_view._copy_to_scratch

    def changes(*args, **kwargs):
        result = copy(*args, **kwargs)
        db = root / "state.sqlite3"
        info = db.stat()
        os.utime(db, ns=(info.st_atime_ns, info.st_mtime_ns - 1_000_000_000))
        return result

    def no_sqlite(*args, **kwargs):
        pytest.fail("possibly stale copy must not be opened")

    monkeypatch.setattr(recovered_view, "_copy_to_scratch", changes)
    monkeypatch.setattr(sqlite3, "connect", no_sqlite)
    with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
        pytest.fail("accepted a changed source")
    _failure("SELECTION_CHANGED", caught)
    assert not list(scratch.iterdir())


def test_existing_scratch_lock_refuses_and_does_not_report_its_path(recovered, monkeypatch):
    _, root, scratch, *_ = recovered
    before = _tree(root)

    @contextmanager
    def locked(_path):
        raise DatabaseLocked("sensitive synthetic scratch identity")
        yield  # pragma: no cover

    monkeypatch.setattr(recovered_view, "DatabaseLock", locked)
    with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
        pytest.fail("read without an owned database lock")
    _failure("VIEW_LOCKED", caught)
    assert not list(scratch.iterdir()) and _tree(root) == before


def test_credential_bearing_folder_is_refused_never_recovered_or_connected(recovered, monkeypatch):
    from syllva.canvas.credential import CanvasCredentials

    _, root, scratch, *_ = recovered
    with closing(sqlite3.connect(root / "state.sqlite3", isolation_level=None)) as db:
        db.execute("INSERT INTO canvas_profile(id,profile_id,origin,user_id,display_name,token_state,created_at) "
                   "VALUES(1,?,'https://synthetic.invalid','1','Synthetic','PENDING','t')", ("c" + "1" * 32,))
        db.execute("VACUUM")
    before = _tree(root)

    def forbidden(*args, **kwargs):
        pytest.fail("never initialize or contact Canvas for a recovered view")

    monkeypatch.setattr(CanvasCredentials, "__init__", forbidden)
    monkeypatch.setattr(CanvasCredentials, "recover", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
        pytest.fail("fallback opened an offline source as a regular library")
    _failure("NONPORTABLE_METADATA", caught)
    assert _tree(root) == before and not list(scratch.iterdir())


@pytest.mark.parametrize("recovered", ["single-with-newer-correct", "mock-with-newer-correct"], indirect=True)
def test_newer_correct_history_does_not_evict_a_recorded_wrong_answer(recovered):
    _, root, scratch, _, _, exam, _ = recovered
    with _open(root, scratch) as view:
        wrong = view.wrong_answers(exam)
    assert len(wrong) == 1
    assert (wrong[0]["question_id"], wrong[0]["selected_choice"], wrong[0]["outcome"]) == ("Q1", 0, "WRONG")


@pytest.mark.parametrize("fault", ["create", "write", "close"])
def test_database_scratch_failures_are_not_library_failures(recovered, monkeypatch, fault):
    _, root, scratch, *_ = recovered
    before = _tree(root)
    normal = Path.open

    class FullFile:
        def write(self, _block):
            raise OSError(errno.ENOSPC, "synthetic scratch path")

    @contextmanager
    def wrapped(path, *args, **kwargs):
        with normal(path, *args, **kwargs) as stream:
            yield FullFile() if fault == "write" else stream
            if fault == "close":
                raise OSError(errno.ENOSPC, "synthetic delayed write")

    def open_file(path, *args, **kwargs):
        if path.name == "state.sqlite3" and scratch in path.parents and args == ("xb",):
            if fault == "create":
                raise OSError(errno.ENOSPC, "synthetic scratch creation")
            return wrapped(path, *args, **kwargs)
        return normal(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
        pytest.fail("a failed scratch copy must not open a view")
    _failure("VIEW_UNAVAILABLE", caught)
    assert _tree(root) == before and not list(scratch.iterdir())


@pytest.mark.parametrize("fault", ["create", "write", "flush"])
def test_asset_scratch_failures_clean_the_lease_but_do_not_corrupt_the_view(recovered, monkeypatch, fault):
    _, root, scratch, lecture, _, _, _ = recovered
    before = _tree(root)
    normal = recovered_view.tempfile.NamedTemporaryFile

    class FullFile:
        def write(self, _block):
            raise OSError(errno.ENOSPC, "synthetic output storage")

    def bad_flush():
        raise OSError(errno.ENOSPC, "synthetic delayed flush")

    @contextmanager
    def bad_temporary(**kwargs):
        if fault == "create":
            raise OSError(errno.ENOSPC, "synthetic asset creation")
        with normal(**kwargs) as file:
            yield SimpleNamespace(file=FullFile() if fault == "write" else file.file,
                                  name=file.name, flush=bad_flush if fault == "flush" else file.flush)

    with _open(root, scratch) as view:
        monkeypatch.setattr(recovered_view.tempfile, "NamedTemporaryFile", bad_temporary)
        with pytest.raises(RecoveredViewError) as caught, view.pdf(lecture, 1):
            pytest.fail("a failed scratch copy must not expose an asset")
        _failure("VIEW_UNAVAILABLE", caught)
        monkeypatch.setattr(recovered_view.tempfile, "NamedTemporaryFile", normal)
        with view.pdf(lecture, 1) as original:
            assert original.stream.read(5) == b"%PDF-"
    assert _tree(root) == before and not list(scratch.iterdir())


@pytest.mark.parametrize("target", ["database", "asset"])
def test_source_io_failures_remain_library_failures_not_scratch_diagnoses(recovered, monkeypatch, target):
    _, root, scratch, lecture, _, _, _ = recovered
    original = recovered_view._file

    class BrokenSource:
        def read(self, _size):
            raise OSError(errno.EIO, "synthetic input path")

    @contextmanager
    def failing(parent, name):
        with original(parent, name) as (stream, info):
            if (name == "state.sqlite3") == (target == "database"):
                yield BrokenSource(), info
            else:
                yield stream, info

    monkeypatch.setattr(recovered_view, "_file", failing)
    if target == "database":
        with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
            pytest.fail("an unreadable source DB must not open a view")
        _failure("INVALID_LIBRARY", caught)
    else:
        with _open(root, scratch) as view, pytest.raises(RecoveredViewError) as caught, view.pdf(lecture, 1):
            pytest.fail("an unreadable asset must not be exposed")
        _failure("INCOMPLETE_LIBRARY", caught)
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("task", ["view", "asset"])
def test_consumer_pipe_error_retains_identity_while_owned_resources_close(recovered, task):
    _, root, scratch, lecture, _, _, _ = recovered
    pipe = BrokenPipeError("synthetic caller signal")
    asset = None
    with pytest.raises(BrokenPipeError) as observed, _open(root, scratch) as view:
        if task == "asset":
            with view.pdf(lecture, 1) as original:
                asset = original.stream
                raise pipe
        raise pipe
    assert observed.value is pipe and not list(scratch.iterdir())
    if asset is not None:
        assert asset.closed


@pytest.mark.parametrize("recovered", ["replaced"], indirect=True)
def test_recorded_material_verification_does_not_review_a_replacement(recovered):
    _, root, scratch, material, _, _, replacement = recovered
    with _open(root, scratch) as view:
        row = next(item for item in view.catalog()["items"] if item["material_id"] == material)
        assert row["source_version"] == 2 and row["recorded_material_verified"] is True
        assert "verified" not in row and "recorded_verified" not in row
        with pytest.raises(RecoveredViewError) as caught, view.pdf(material, 1):
            pytest.fail("a historical gate must not select its earlier source")
        _failure("SOURCE_STALE", caught)
        with view.pdf(material, 2) as original:
            assert original.stream.read() == replacement


@pytest.mark.parametrize("recovered", ["image-only", "unaudited-image"], indirect=True)
def test_raw_image_only_pdf_requires_exact_intake_observation_without_claiming_evidence(recovered, request):
    _, root, scratch, _, _, _, image_pdf = recovered
    before = _tree(root)
    with _open(root, scratch) as view:
        row = next(item for item in view.catalog()["items"] if item["title"] == "Lec.9 scan.pdf")
        assert row["status"] == "NEEDS_REVIEW" and not row["recorded_material_verified"]
        material, version = row["material_id"], row["source_version"]
        if request.node.callspec.params["recovered"] == "image-only":
            with view.pdf(material, version) as original:
                assert original.source_status == "NEEDS_REVIEW"
                assert original.stream.read() == image_pdf
        else:
            with pytest.raises(RecoveredViewError) as caught, view.pdf(material, version):
                pytest.fail("a failed or unaudited source must not be returned")
            _failure("SOURCE_STALE", caught)
    assert _tree(root) == before


def test_older_restore_without_lock_requires_fresh_restore_no_source_write(recovered, monkeypatch):
    active, root, scratch, *_ = recovered
    marker = root / "db.lock"
    marker.unlink()
    before = _tree(root)
    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kw: pytest.fail("opened an unbound SQLite file"))
    with pytest.raises(RecoveredViewError) as caught:
        preflight_recovered_view(root, selected_identity=_id(root), active_root=active.root)
    _failure("RESTORE_AGAIN", caught)
    with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
        pytest.fail("opened an old restore without a writer lock inode")
    _failure("RESTORE_AGAIN", caught)
    assert _tree(root) == before and not list(scratch.iterdir())


def test_preflight_uses_metadata_only_and_lease_excludes_original_writer(recovered, monkeypatch):
    active, root, scratch, *_ = recovered
    marker = root / "db.lock"
    before = _tree(root)
    with monkeypatch.context() as scope:
        scope.setattr(sqlite3, "connect", lambda *_args, **_kw: pytest.fail("preflight opened SQLite"))
        expected = preflight_recovered_view(root, selected_identity=_id(root), active_root=active.root)
    with open_recovered_view(root, selected_identity=_id(root), expected=expected, scratch_parent=scratch):
        with pytest.raises(DatabaseLocked):
            DatabaseLock(marker).acquire()  # actual ordinary writer primitive, same inode
        assert marker.read_bytes() == b""
    assert _tree(root) == before
    with DatabaseLock(marker) as writer:
        assert writer.held
        with pytest.raises(RecoveredViewError) as caught, _open(root, scratch):
            pytest.fail("opened while the writer owns the selected inode")
        _failure("VIEW_LOCKED", caught)


@pytest.mark.parametrize("change", ["lock", "database", "blob-dir"])
def test_preflight_stamp_detects_moved_record_before_sqlite(recovered, monkeypatch, change):
    active, root, scratch, *_ = recovered
    stamp = preflight_recovered_view(root, selected_identity=_id(root), active_root=active.root)
    parent, choice = root.parent, root / {"lock": "db.lock", "database": "state.sqlite3", "blob-dir": "blobs"}[change]
    choice.rename(parent / (choice.name + "-previous"))
    if change == "blob-dir":
        choice.mkdir(mode=0o700)
    else:
        choice.write_bytes((parent / (choice.name + "-previous")).read_bytes())
        choice.chmod(0o600)
    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kw: pytest.fail("opened after a changed choice"))
    with pytest.raises(RecoveredViewError) as caught, open_recovered_view(
        root, selected_identity=_id(root), expected=stamp, scratch_parent=scratch,
    ):
        pytest.fail("opened another restored generation")
    _failure("SELECTION_CHANGED", caught)


def _fixture_pipe(tmp_path, *, offline, heartbeat_s=30.0, default=None):
    """Real stdio program and OS pipes, no account, service, or GUI."""
    import queue
    import subprocess
    import threading

    fake_home = tmp_path / "fixture-home"
    fake_home.mkdir(exist_ok=True, mode=0o700)
    normal = default if default is not None else fake_home / "untouched"
    env = {"HOME": str(fake_home), "TMPDIR": str(tmp_path), "SYLLVA_DATA_DIR": str(normal),
           "PATH": "/usr/bin:/bin", "PYTHONPATH": os.pathsep.join(filter(None, (
               str(Path(__file__).resolve().parents[3] / "src"), os.environ.get("PYTHONPATH")))),
           "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    common = """
import socket
from syllva.core import stdio
def forbidden(*args, **kwargs):
    raise AssertionError("fixture disallows real services")
socket.socket.connect = forbidden
socket.socket.connect_ex = forbidden
"""
    if offline:
        patched = """
import sys
class NoServices:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(("syllva.canvas.credential", "syllva.canvas.client",
                                "syllva.core.transcription_models", "syllva.ui.http", "keyring", "uvicorn")):
            forbidden()
sys.meta_path.insert(0, NoServices())
stdio.layout = forbidden
stdio.configure = forbidden
stdio.bind_loopback = forbidden
socket.socket.bind = forbidden
"""
    else:
        patched = """
from syllva.canvas.credential import CanvasCredentials
from syllva.core import transcription_models
CanvasCredentials.recover = lambda self: None
CanvasCredentials.status = lambda self: {"connected": False}
transcription_models.fixed_bundle = lambda: False
transcription_models._available = lambda: False
bind = socket.socket.bind
def local_fixture_bind(sock, address):
    if address != ("127.0.0.1", 0):
        forbidden()
    return bind(sock, address)
socket.socket.bind = local_fixture_bind
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", common + patched + f"\nstdio.PING_TIMEOUT_S={heartbeat_s!r}\nstdio.main_stdio()"],
        env=env, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stdin is not None
    inbox = queue.Queue()

    def pump():
        for line in proc.stdout:
            inbox.put(line)
        inbox.put(None)

    threading.Thread(target=pump, daemon=True).start()

    def send(item):
        import json
        proc.stdin.write(json.dumps({"v": 1, **item}, separators=(",", ":")).encode() + b"\n")
        proc.stdin.flush()

    def receive():
        import json
        line = inbox.get(timeout=10)
        return None if line is None else json.loads(line)

    @contextmanager
    def opened():
        try:
            yield proc, send, receive
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            assert proc.stderr is not None
            assert not proc.stderr.read()

    return opened()


def _viewer_hello(active, root, scratch, auth):
    expected = preflight_recovered_view(root, selected_identity=_id(root), active_root=active.root)
    device, inode = _id(root)
    return {"t": "view.hello", "platform": "darwin", "folder": str(root), "dev": device, "ino": inode,
            "auth": auth, "ticket": "a" * 32, "lock": expected.lock, "db": expected.database,
            "blobs": expected.blobs, "scratch": str(scratch)}


def _body(receive, seq):
    header = receive()
    assert header["t"] == "view.body" and header["seq"] == seq
    body = bytearray()
    while True:
        reply = receive()
        assert reply["seq"] == seq
        if reply["t"] == "view.done":
            assert header["size"] == len(body)
            return header, bytes(body)
        assert reply["t"] == "view.chunk" and reply["offset"] == len(body)
        body.extend(base64.b64decode(reply["data"], validate=True))


@pytest.mark.skipif(sys.platform != "darwin", reason="the selected native mode is macOS only")
def test_real_inherited_viewer_protocol_reads_assets_and_leaves_no_default_services(recovered, tmp_path):
    import json

    active, root, scratch, lecture, transcript, exam, pdf = recovered
    untouched = tmp_path / "fixture-home" / "untouched"
    before_default, before_root = _tree(active.root), _tree(root)
    auth = base64.urlsafe_b64encode(b"R" * 32).decode().rstrip("=")
    frame = _viewer_hello(active, root, scratch, auth)
    with _fixture_pipe(tmp_path, offline=True) as (proc, send, receive):
        send(frame)
        assert receive() == {"v": 1, "t": "view.ready", "ticket": "a" * 32}
        with pytest.raises(DatabaseLocked):
            DatabaseLock(root / "db.lock").acquire()
        for seq, op, fields, check in (
            (1, "catalog", {"after": ""}, lambda b: {i["material_id"] for i in json.loads(b)["items"]} == {lecture, transcript}),
            (2, "pdf", {"record": lecture, "revision": 1}, lambda b: b == pdf),
            (3, "transcript", {"record": transcript, "revision": 1}, lambda b: b.decode() == TRANSCRIPT),
            (4, "exams", {"after": ""}, lambda b: json.loads(b)["items"][0]["exam_id"] == exam),
            (5, "history", {"exam": exam}, lambda b: (
                json.loads(b)["notes"][0]["body"] == "The note is retained."
                and json.loads(b)["mistakes"][0]["question_id"] == "Q1")),
        ):
            send({"t": "view.read", "auth": auth, "seq": seq, "op": op, **fields})
            info, data = _body(receive, seq)
            assert check(data) and str(root).encode() not in data and auth.encode() not in data
            if op == "pdf":
                assert info["status"] == "READY"
        send({"t": "view.read", "auth": auth, "seq": 6, "op": "catalog", "after": "", "folder": str(root)})
        assert receive() == {"v": 1, "t": "view.error", "seq": 6, "code": "BAD_REQUEST"}
        send({"t": "view.close", "auth": auth})
        assert proc.wait(timeout=5) == 0
    assert not list(scratch.iterdir()) and not untouched.exists()
    assert _tree(active.root) == before_default and _tree(root) == before_root


@pytest.mark.skipif(sys.platform != "darwin", reason="the selected native mode is macOS only")
@pytest.mark.parametrize(("end", "code"), [("eof", 5), ("other-epoch", 2), ("not-heartbeat", 5)])
def test_offline_pipe_lifetime_auth_and_cleanup(recovered, tmp_path, end, code):
    import time

    active, root, scratch, *_ = recovered
    auth = base64.urlsafe_b64encode(b"N" * 32).decode().rstrip("=")
    before = _tree(root)
    with _fixture_pipe(tmp_path, offline=True, heartbeat_s=1.2 if end == "not-heartbeat" else 30.) as (proc, send, receive):
        send(_viewer_hello(active, root, scratch, auth))
        assert receive()["t"] == "view.ready"
        if end == "eof":
            proc.stdin.close()
        elif end == "other-epoch":
            send({"t": "view.ping", "auth": base64.urlsafe_b64encode(b"O" * 32).decode().rstrip("=")})
        else:
            seq = 0
            while proc.poll() is None:
                seq += 1
                try:
                    send({"t": "view.read", "auth": auth, "seq": seq, "op": "catalog", "after": ""})
                except BrokenPipeError:
                    break
                reply = receive()
                if reply is None:
                    break
                while reply["t"] != "view.done" and (reply := receive()) is not None:
                    pass
                time.sleep(.08)
            assert 2 <= seq <= 35
        assert proc.wait(timeout=5) == code
    assert _tree(root) == before and not list(scratch.iterdir())


@pytest.mark.skipif(sys.platform != "darwin", reason="the selected native mode is macOS only")
def test_real_ordinary_handoff_releases_lock_before_its_successful_exit(recovered, tmp_path):
    import time

    active, root, _, *_ = recovered
    auth = base64.urlsafe_b64encode(b"O" * 32).decode().rstrip("=")
    device, inode = _id(root)
    ticket = "1" * 32
    with _fixture_pipe(tmp_path, offline=False, default=active.root) as (proc, send, receive):
        send({"t": "hello", "platform": "darwin", "secret_b64": auth, "shell_version": "fixture"})
        assert receive()["t"] == "ready"
        # The short-lived initial intake pass may not yet be idle.
        for _ in range(20):
            send({"t": "view.check", "ticket": ticket, "folder": str(root), "dev": device, "ino": inode})
            result = receive()
            assert result["ticket"] == ticket
            if result["t"] == "view.checked":
                break
            assert result["code"] == "VIEW_BUSY"
            time.sleep(.02)
        assert result["t"] == "view.checked" and tuple(result["normal_lock"]) == _id(active.lock_path)
        assert str(root) not in str(result)
        send({"t": "view.end", "ticket": ticket, "folder": str(root)})
        assert receive() == {"v": 1, "t": "view.released", "ticket": ticket}
        with DatabaseLock(active.lock_path) as lock:
            assert lock.held
        assert proc.wait(timeout=5) == 0


def test_handoff_refuses_an_active_admission_and_does_not_retire_it(recovered):
    import asyncio

    from syllva.core.recovered_handoff import Admission, ViewerHandoff

    active, root, _, *_ = recovered
    admission = Admission()
    parked = []
    handoff = ViewerHandoff(active.root, admission, busy=lambda: False,
                            park_worker=lambda: not parked.append("park"), normal_lock=lambda: _id(active.lock_path))
    device, inode = _id(root)
    ticket = "a" * 32

    def check():
        result = handoff.handle({"v": 1, "t": "view.check", "ticket": ticket, "folder": str(root),
                                 "dev": device, "ino": inode})
        assert result["t"] == "view.checked"

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def app(scope, receive, send):
            entered.set()
            await release.wait()

        async def send(note):
            sent.append(note)

        guarded = admission.wrap(app)
        in_flight = asyncio.create_task(guarded({"type": "http"}, None, send))
        await entered.wait()
        check()
        assert handoff.handle({"v": 1, "t": "view.end", "ticket": ticket, "folder": str(root)})["code"] == "VIEW_BUSY"
        assert not parked
        release.set()
        await in_flight
        await guarded({"type": "http"}, None, send)
        assert not sent  # refusal left ordinary admission active
        check()
        assert handoff.handle({"v": 1, "t": "view.end", "ticket": ticket, "folder": str(root)}) is None
        assert parked == ["park"] and handoff.releasing == ticket
        await guarded({"type": "http"}, None, send)
        assert sent[0]["status"] == 503

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "darwin", reason="the native offline switch owns Darwin flock leases")
@pytest.mark.parametrize("target", ["default", "selected"])
def test_contending_ordinary_child_cannot_touch_viewer_leased_library(recovered, tmp_path, target):
    import fcntl

    active, selected, scratch, *_ = recovered
    root = active.root if target == "default" else selected
    # Preserve a synthetic pre-existing mode and an old log that an admitted
    # ordinary Core would legitimately normalize/prune on startup.
    for path in (root / "logs", root / "tmp"):
        path.chmod(0o750)
    historical = root / "logs" / "syllva-20000101.jsonl"
    historical.write_bytes(b'{"synthetic":"old ordinary log"}\n')

    def snapshot():
        return [(p.relative_to(root), p.stat().st_mode, p.stat().st_mtime_ns, p.stat().st_ctime_ns,
                 p.read_bytes() if p.is_file() else None) for p in [root, *sorted(root.rglob("*"))]]

    @contextmanager
    def shell_lease():
        # Match the Shell's non-writing lease of the actual default lock.
        with active.lock_path.open("rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    lease = shell_lease() if target == "default" else _open(selected, scratch)
    before = snapshot()
    with lease, _fixture_pipe(tmp_path, offline=False, default=root) as (proc, send, receive):
        auth = base64.urlsafe_b64encode(b"S" * 32).decode().rstrip("=")
        send({"t": "hello", "platform": "darwin", "secret_b64": auth, "shell_version": "fixture"})
        result = receive()
        assert result["t"] == "error" and result["code"] == "DB_LOCKED"
        assert proc.wait(timeout=5) == 3
        assert snapshot() == before
    assert historical.exists() and snapshot() == before and not list(scratch.iterdir())
