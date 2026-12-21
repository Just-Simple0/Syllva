"""All inputs, settings and failure targets are test-owned; never open a user library."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import sqlite3
import stat
import zipfile
from contextlib import closing, contextmanager

import pytest
from conftest import gate, seed_catalog
from test_v2_canvas_attachments import Reader, listing, setup
from test_v2_canvas_collect import linked, rows  # noqa: F401 - pytest fixture import
from test_v2_intake_local import make_pdf_bytes

from syllva.ingestion.local import ingest_new
from syllva.intake.v2 import LocalIntake
from syllva.intake.v2.pipeline import IntakeError
from syllva.library.blobs import BlobStore
from syllva.library.paths import layout
from syllva.state.v2 import portable_backup as backup
from syllva.state.v2.database import open_database
from syllva.state.v2.ownership import Actor

pytestmark = pytest.mark.contract
posix = pytest.mark.skipif(os.name != "posix", reason="v1 native publication requires POSIX descriptor-relative I/O")


def put(db, content=b"synthetic academic source", name="notes.txt"):
    blobs = BlobStore(db.layout.blobs_dir, db.layout.tmp_dir)
    incoming = ingest_new(db.writer(), blobs, io.BytesIO(content), display_name=name)
    return incoming.blob_sha256, blobs.path_for(incoming.blob_sha256)


def assert_code(code, fn):
    with pytest.raises(backup.BackupError) as caught:
        fn()
    assert caught.value.code == code and str(caught.value) == code


@posix
def test_snapshot_only_referenced_bytes_no_device_settings_or_freed_pages(v2_db, tmp_path, monkeypatch):
    conn = v2_db.connection
    key, path = put(v2_db)
    orphan, untracked = b"SYNTHETIC_ORPHAN", b"SYNTHETIC_CACHE"
    for data, register in ((orphan, True), (untracked, False)):
        blob = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir).put_bytes(data)
        if register:
            conn.execute("INSERT INTO blobs VALUES (?,?, 't')", (blob.sha256, len(data)))
    for rel in ("model-cache", "tmp/pending-audio-path", "logs/log", "settings", "credential-store"):
        (v2_db.layout.root / rel).write_bytes(untracked)
    conn.execute("INSERT INTO canvas_profile(id,profile_id,origin,user_id,display_name,token_state,created_at) "
                 "VALUES(1,?, 'https://device-sentinel.invalid','1','SYNTHETIC_AUTH_NAME','PENDING','t')", ("c" + "1" * 32,))
    conn.execute("INSERT INTO intake_candidates(candidate_id,channel,display_name,state,reason_code,reason_message,"
                 "suggestion_json,created_at,updated_at) VALUES('c','USER_DROP','unsupported','UNSUPPORTED','BAD',?,?, 't','t')",
                 ("/synthetic/pending-device-path", json.dumps({"blockers": ["CLASSIFY_ERROR"], "error": str(tmp_path),
                                                              "canvas_basis": {"link_generation": "SYNTHETIC_GENERATION"}})))
    # This later committed write must remain in the live library only.
    original = backup._project

    def concurrent(snapshot):
        put(v2_db, b"AFTER_WAL_SNAPSHOT", "later.txt")
        original(snapshot)

    monkeypatch.setattr(backup, "_project", concurrent)
    target = tmp_path / "chosen.syllva-backup"
    result = backup.export_backup(v2_db, target)
    assert result == backup.BackupSummary(1, path.stat().st_size)
    assert target.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(target) as bundle:
        assert set(bundle.namelist()) == {"state.sqlite3", "manifest.json", f"blobs/{key[:2]}/{key}"}
        assert bundle.read(f"blobs/{key[:2]}/{key}") == path.read_bytes()
        baked = bundle.read("state.sqlite3")
        manifest = json.loads(bundle.read("manifest.json"))
        assert manifest["database_sha256"] == hashlib.sha256(baked).hexdigest()
        assert manifest["blob_count"] == 1 and manifest["version"] == 1
    for sentinel in (b"device-sentinel.invalid", b"SYNTHETIC_AUTH_NAME", b"/synthetic/pending-device-path",
                     b"SYNTHETIC_GENERATION", str(tmp_path).encode(), b"AFTER_WAL_SNAPSHOT", orphan, untracked):
        assert sentinel not in target.read_bytes()
    detached = tmp_path / "detached.sqlite3"
    detached.write_bytes(baked)
    with closing(sqlite3.connect(detached.as_uri() + "?mode=ro&immutable=1", uri=True)) as other:
        assert other.execute("SELECT count(*) FROM canvas_profile").fetchone()[0] == 0
        assert other.execute("SELECT reason_code,reason_message FROM intake_candidates").fetchone() == ("BAD", None)
        assert json.loads(other.execute("SELECT suggestion_json FROM intake_candidates").fetchone()[0]) == {"blockers": ["CLASSIFY_ERROR"]}
        assert other.execute("SELECT display_name FROM source_files").fetchall() == [("notes.txt",)]
        assert other.execute("SELECT sha256 FROM blobs").fetchall() == [(key,)]
    assert conn.execute("SELECT token_state FROM canvas_profile").fetchone()[0] == "PENDING"
    assert conn.execute("SELECT count(*) FROM source_files").fetchone()[0] == 2
    assert conn.execute("SELECT reason_message FROM intake_candidates").fetchone()[0] == "/synthetic/pending-device-path"


@posix
@pytest.mark.parametrize("failure", ["missing", "wrong-size", "wrong-hash", "missing-dir", "out-of-space", "cancel", "late-existing"])
def test_failure_never_publishes_partial_or_changes_other_backups(v2_db, tmp_path, monkeypatch, failure):
    payload = b"synthetic PDF bytes"
    key, source = put(v2_db, payload)
    folder = tmp_path / "output"
    folder.mkdir()
    previous = folder / "prior.backup"
    previous.write_bytes(b"untouched")
    target = folder / "new.backup"
    stop = False
    if failure == "missing":
        source.unlink()
    elif failure == "missing-dir":
        source.rename(tmp_path / "missing-blob")
        source.parent.rmdir()
    elif failure in ("wrong-hash", "wrong-size"):
        source.chmod(0o600)
        source.write_bytes(b"X" * (len(payload) if failure == "wrong-hash" else len(payload) + 1))
    elif failure == "out-of-space":
        def no_space(*args):
            raise OSError(errno.ENOSPC, "synthetic no space")
        monkeypatch.setattr(backup.os, "fsync", no_space)
    else:
        build = backup._build

        def after(*args):
            nonlocal stop
            result = build(*args)
            if failure == "cancel":
                stop = True
            else:
                target.write_bytes(b"created after export began")
            return result

        monkeypatch.setattr(backup, "_build", after)
    code = {"cancel": "CANCELLED", "out-of-space": "NO_SPACE", "late-existing": "TARGET_EXISTS"}.get(failure, "INCOMPLETE_LIBRARY")
    assert_code(code, lambda: backup.export_backup(v2_db, target, cancelled=lambda: stop))
    assert set(folder.iterdir()) == ({previous, target} if failure == "late-existing" else {previous})
    if target.exists():
        assert target.read_bytes() == b"created after export began"
    assert previous.read_bytes() == b"untouched"
    assert v2_db.connection.execute("SELECT blob_sha256 FROM source_versions").fetchone()[0] == key


@posix
@pytest.mark.parametrize("kind", ["library", "inside-alias", "exists", "symlink", "no-parent", "symlink-loop", "relative", "cancelled-dialog"])
def test_destination_is_explicit_new_and_outside_library(v2_db, tmp_path, kind):
    target = tmp_path / "target"
    old = tmp_path / "old"
    old.write_bytes(b"keep")
    code = "INVALID_TARGET"
    if kind == "library":
        target = v2_db.layout.root / "new.backup"
    elif kind == "inside-alias":
        target.symlink_to(v2_db.layout.tmp_dir, target_is_directory=True)
        target = target / "new.backup"
    elif kind == "exists":
        target, code = old, "TARGET_EXISTS"
    elif kind == "symlink":
        target.symlink_to(old)
        code = "TARGET_EXISTS"
    elif kind == "no-parent":
        target = target / "no-parent.backup"
    elif kind == "symlink-loop":
        target.symlink_to(target.name, target_is_directory=True)
        target = target / "new.backup"
    elif kind == "relative":
        target = type(tmp_path)("relative.backup")
    else:
        target, code = None, "CANCELLED"
    assert_code(code, lambda: backup.export_backup(v2_db, target))
    assert old.read_bytes() == b"keep"
    assert not (v2_db.layout.root / "new.backup").exists()
    assert not (v2_db.layout.tmp_dir / "new.backup").exists()


@posix
@pytest.mark.parametrize("kind", ["legacy-filename", "opaque-checkpoint", "unknown-schema", "extended-suggestion"])
def test_unknown_data_fails_closed_instead_of_silently_losing_it(v2_db, tmp_path, kind):
    if kind == "legacy-filename":
        put(v2_db, name=r"C:\synthetic\old.txt")
    elif kind == "opaque-checkpoint":
        v2_db.connection.execute("INSERT INTO checkpoints VALUES ('legacy','opaque','t')")
    elif kind == "unknown-schema":
        with closing(sqlite3.connect(v2_db.layout.db_path)) as setup:
            setup.execute("CREATE TABLE future_column_holder (unreviewed TEXT)")
    else:
        v2_db.connection.execute("INSERT INTO intake_candidates(candidate_id,channel,display_name,state,reason_code,suggestion_json,"
                                 "created_at,updated_at) VALUES('c','USER_DROP','a','UNSUPPORTED','BAD',?, 't','t')",
                                 ('{"new_source_pointer":"synthetic"}',))
    target = tmp_path / "backup"
    code = "NONPORTABLE_METADATA" if kind in ("legacy-filename", "extended-suggestion") else "UNSUPPORTED_LIBRARY"
    assert_code(code, lambda: backup.export_backup(v2_db, target))
    assert not target.exists()
    assert not list(tmp_path.glob(".syllva-backup-*"))


@pytest.mark.skipif(os.name == "posix", reason="explicit stop on platforms without v1 native publication")
def test_nonposix_backend_never_falls_back_to_overwrite(v2_db, tmp_path):
    existing = tmp_path / "backup"
    existing.write_bytes(b"keep")
    assert_code("UNSUPPORTED_FILESYSTEM", lambda: backup.export_backup(v2_db, existing))
    assert existing.read_bytes() == b"keep"


@posix
def test_all_owner_tables_including_previous_notes_are_read_from_snapshot(v2_db, tmp_path):
    conn = v2_db.connection
    seed_catalog(conn)  # does not populate blob_refs; actual owner FKs must still count
    store = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
    expected = {}
    for data in (b"lecture", b"summary body", b"note body", b"earlier edit"):
        key = store.put_bytes(data).sha256
        expected[key] = data
        conn.execute("INSERT OR IGNORE INTO blobs VALUES (?,?,'t')", (key, len(data)))
    conn.execute("INSERT INTO user_notes(note_id,body_blob_sha256,created_at,updated_at) VALUES('N',?,'t','t')",
                 (hashlib.sha256(b"note body").hexdigest(),))
    conn.execute("INSERT INTO user_edits(record_kind,record_id,previous_blob_sha256,edited_at) VALUES('note',1,?,'t')",
                 (hashlib.sha256(b"earlier edit").hexdigest(),))
    target = tmp_path / "chosen"
    assert backup.export_backup(v2_db, target).blob_count == 4
    with zipfile.ZipFile(target) as archive:
        assert all(archive.read(f"blobs/{key[:2]}/{key}") == data for key, data in expected.items())


@posix
def test_export_in_incomplete_writer_transaction_refuses_without_deadlock(v2_db, tmp_path):
    target = tmp_path / "new"
    with v2_db.writer().transaction():
        assert_code("LIBRARY_BUSY", lambda: backup.export_backup(v2_db, target))
    assert not target.exists() and not list(tmp_path.glob(".syllva-backup-*"))


@posix
def test_cancel_during_referenced_blob_does_not_leave_a_partial_target(v2_db, tmp_path, monkeypatch):
    put(v2_db, b"x" * (backup._CHUNK + 128))
    original, started, reads = backup._blob, False, 0

    @contextmanager
    def opened(*args):
        nonlocal started
        with original(*args) as stream:
            started = True
            yield stream

    def stop():
        nonlocal reads
        if started:
            reads += 1
        return reads >= 2

    monkeypatch.setattr(backup, "_blob", opened)
    target = tmp_path / "chosen"
    assert_code("CANCELLED", lambda: backup.export_backup(v2_db, target, cancelled=stop))
    assert not target.exists() and not list(tmp_path.glob(".syllva-backup-*"))


@posix
def test_chosen_folder_replaced_during_export_does_not_redirect_the_package(v2_db, tmp_path, monkeypatch):
    chosen, moved = tmp_path / "chosen", tmp_path / "moved"
    chosen.mkdir()
    build = backup._build

    def displaced(*args):
        result = build(*args)
        chosen.rename(moved)
        chosen.symlink_to(v2_db.layout.root, target_is_directory=True)
        return result

    monkeypatch.setattr(backup, "_build", displaced)
    assert_code("TARGET_CHANGED", lambda: backup.export_backup(v2_db, chosen / "new"))
    assert not (v2_db.layout.root / "new").exists() and not list(moved.iterdir())


@posix
def test_post_publication_sync_failure_is_not_silent_success_or_deletion(v2_db, tmp_path, monkeypatch):
    fsync = os.fsync

    def no_dir_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "synthetic directory sync failure")
        fsync(fd)

    monkeypatch.setattr(backup.os, "fsync", no_dir_sync)
    target = tmp_path / "chosen"
    assert_code("PUBLISHED_SYNC_UNCONFIRMED", lambda: backup.export_backup(v2_db, target))
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None and archive.read("manifest.json")
    assert not list(tmp_path.glob(".syllva-backup-*"))


@posix
@pytest.mark.parametrize("change", ["move-folder", "new-folder", "move-file", "new-file", "late-cancellation"])
def test_verify_exact_path_again_after_link_and_sync(v2_db, tmp_path, monkeypatch, change):
    # Model a user moving or replacing a file/folder in Finder during a save.
    chosen, moved = tmp_path / "chosen", tmp_path / "moved"
    chosen.mkdir()
    target = chosen / "lesson.backup"
    destination = target
    fsync, stop = backup.os.fsync, False

    def sync_then_change(fd):
        nonlocal destination, stop
        fsync(fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return
        if change in ("move-folder", "new-folder"):
            chosen.rename(moved)
            destination = moved / target.name
            if change == "new-folder":
                chosen.mkdir()
                target.write_bytes(b"unrelated file")
        elif change in ("move-file", "new-file"):
            destination = chosen / "moved.backup"
            target.rename(destination)
            if change == "new-file":
                target.write_bytes(b"unrelated file")
        else:
            stop = True

    monkeypatch.setattr(backup.os, "fsync", sync_then_change)
    if change == "late-cancellation":
        assert backup.export_backup(v2_db, target, cancelled=lambda: stop).blob_count == 0
        assert stop and destination == target
    else:
        assert_code("PUBLISHED_TARGET_CHANGED", lambda: backup.export_backup(v2_db, target))
        if change.startswith("new-"):
            assert target.read_bytes() == b"unrelated file"
        else:
            assert not target.exists()
    with zipfile.ZipFile(destination) as archive:
        assert archive.testzip() is None and archive.read("manifest.json")
    assert not list(destination.parent.glob(".syllva-backup-*"))


@posix
@pytest.mark.parametrize("phase", ["RECEIVED", "CLASSIFYING", "NEEDS_REVIEW"])
def test_pending_canvas_revision_can_only_be_confirmed_manually(linked, tmp_path, phase):  # noqa: F811
    pytest.importorskip("pypdf")
    original, revision = (make_pdf_bytes([text]) for text in ("Synthetic original", "Synthetic revision"))
    name = "Lec.3 TCP.pdf"
    first, intake, _ = setup(linked, listing(), Reader(original, display_name=name))
    assert first.run()[0]["status"] == "COMPLETE"
    [(first_id,)] = rows(linked, "SELECT candidate_id FROM intake_candidates")
    assert intake.classify(first_id).state == "AUTO_CONFIRMED"
    assert intake.process(first_id).state == "READY"
    proof = gate(linked.connection, "VERIFY_MATERIAL", "material", "NET-M01", "synthetic-verify")
    linked.connection.execute("INSERT INTO material_usage(material_id,verified,verified_gate_id) "
                              "SELECT id,1,? FROM materials WHERE material_id='NET-M01'", (proof,))
    later, intake, _ = setup(linked, listing(), Reader(revision, display_name=name, updated_at="2026-11-02T00:00:00Z"))
    assert later.run()[0]["status"] == "COMPLETE"
    [(next_id,)] = rows(linked, "SELECT candidate_id FROM canvas_files ORDER BY id DESC LIMIT 1")
    if phase == "NEEDS_REVIEW":
        intake.classify(next_id)
    elif phase == "CLASSIFYING":
        linked.writer().transition_intake_state(Actor.INGESTER, next_id, phase, now="synthetic")
    before = intake.get(next_id)
    assert before.state == phase and before.suggestion["canvas_replacement"]["material_id"] == "NET-M01"
    materials = "SELECT material_id,source_file_id,processing_status FROM materials ORDER BY id"
    versions = "SELECT source_file_id,blob_sha256,supersedes_id FROM source_versions ORDER BY id"
    receipts = "SELECT candidate_id,source_version_id,status FROM canvas_files ORDER BY id"
    audit = "SELECT action,target_id,nonce_id FROM human_gate_log ORDER BY id"
    expect = [rows(linked, query) for query in (materials, versions, receipts, audit)]
    target = tmp_path / "backup"
    backup.export_backup(linked, target)
    assert intake.get(next_id) == before
    assert [rows(linked, query) for query in (materials, versions, receipts, audit)] == expect

    # Test-owned output only. This is not the product restore path.
    detached = layout(tmp_path / "detached").ensure()
    store = BlobStore(detached.blobs_dir, detached.tmp_dir)
    with zipfile.ZipFile(target) as archive:
        detached.db_path.write_bytes(archive.read("state.sqlite3"))
        for entry in archive.namelist():
            if entry.startswith("blobs/"):
                assert store.put_bytes(archive.read(entry)).sha256 == entry.rsplit("/", 1)[-1]
    with open_database(detached) as reopened:
        exported = LocalIntake(reopened.writer(), store)
        assert exported.recover() == 0 and exported.run_pending() == []
        candidate = exported.get(next_id)
        assert candidate.state == "NEEDS_REVIEW" and candidate.material_id is None
        assert candidate.suggestion["blockers"] == ["OFFLINE_MANUAL_REVIEW"]
        assert "canvas_replacement" not in candidate.suggestion and "canvas_basis" not in candidate.suggestion
        with pytest.raises(IntakeError, match="not a replacement"):
            exported.confirm_canvas_replacement(next_id, "NET-M01")
        assert [rows(reopened, query) for query in (materials, versions, receipts, audit)] == expect
        assert rows(reopened, "SELECT * FROM canvas_revision_acceptances") == []
        assert all(store.read_bytes(hashlib.sha256(data).hexdigest(), verify=True) == data for data in (original, revision))
        manual = exported.confirm(next_id, course_key="NET", kind="LECTURE_SLIDES")
        assert manual.state == "CONFIRMED" and manual.material_id != "NET-M01"
        assert rows(reopened, audit) == expect[3]
        assert rows(reopened, "SELECT verified,verified_gate_id FROM material_usage") == [(1, proof)]
