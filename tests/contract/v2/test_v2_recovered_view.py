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
from syllva.core.recovered_view import RecoveredViewError, open_recovered_view
from syllva.core.secret import Secret
from syllva.gate import mac
from syllva.gate.service import GateService
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.library.dblock import DatabaseLocked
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
        # A normal data-layout start would create a marker. The view never
        # ignores it or falls back to a different isolated copy.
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
