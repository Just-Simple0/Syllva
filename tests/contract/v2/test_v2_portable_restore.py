"""Restore contract on synthetic archives, ordinary I/O faults and user folder choices only."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import sys
import zipfile
from contextlib import closing

import pytest
from test_v2_portable_backup import assert_code, put

from syllva.library.paths import layout
from syllva.state.v2 import portable_backup as backup
from syllva.state.v2 import portable_restore as restore
from syllva.state.v2 import portable_restore_tree as publication
from syllva.state.v2.database import open_database

pytestmark = pytest.mark.contract
supported = pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="atomic no-replace directory publication")


@pytest.fixture
def archive(v2_db, tmp_path):
    content = b"first synthetic lesson"
    key, _ = put(v2_db, content)
    path = tmp_path / "selected-backup"
    summary = backup.export_backup(v2_db, path)
    assert summary == backup.BackupSummary(1, len(content))
    return path, key, content


def duplicate_archive(source, out, *, manifest=None, skip=None, db=None, extra=False, damaged_blob=False):
    # Model ordinary incomplete transfer, mismatching catalog or a future v1-incompatible export.
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as changed:
        for entry in original.namelist():
            if entry == skip:
                continue
            data = original.read(entry)
            if entry == "manifest.json" and manifest:
                data = json.dumps({**json.loads(data), **manifest}).encode()
            elif entry == "state.sqlite3" and db is not None:
                data = db
            elif entry.startswith("blobs/") and damaged_blob:
                data = b"X" * len(data)
            changed.writestr(entry, data)
        if extra:
            changed.writestr("extra-notes.txt", b"not a portable member")


@supported
def test_explicit_new_tree_is_private_readable_but_never_activated(v2_db, archive, tmp_path):
    source, key, content = archive
    active = v2_db.layout
    target = layout(tmp_path / "new-empty-name")
    assert not target.root.exists()
    summary = restore.restore_backup(active, source, target.root)
    assert summary == backup.BackupSummary(1, len(content))
    assert {p.name for p in target.root.iterdir()} == {"state.sqlite3", "blobs", "logs", "tmp", "backups"}
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in (target.root, target.blobs_dir, target.tmp_dir,
                                                                       target.logs_dir, target.backups_dir, target.blobs_dir/key[:2]))
    blob = target.blobs_dir/key[:2]/key
    assert blob.read_bytes() == content and stat.S_IMODE(blob.stat().st_mode) == 0o444
    assert stat.S_IMODE(target.db_path.stat().st_mode) == 0o600
    assert not target.lock_path.exists()  # no activation
    assert v2_db.lock.held
    with open_database(target) as opened:
        assert opened.applied_migrations == [] and [r[0] for r in opened.connection.execute("SELECT sha256 FROM blobs")] == [key]


@supported
@pytest.mark.parametrize("choice", ["empty-dir", "folder", "file", "active", "alias-active", "no-folder", "relative", "no-source", "no-dest"])
def test_destination_never_overwrites_or_touches_active(v2_db, archive, tmp_path, choice):
    source, _, _ = archive
    selected, code = tmp_path / "choice", "TARGET_EXISTS"
    if choice in ("folder", "empty-dir"):
        selected.mkdir()
        if choice == "folder":
            (selected / "keep").write_bytes(b"keep")
    elif choice == "file":
        selected.write_bytes(b"keep")
    elif choice == "active":
        selected, code = v2_db.layout.root / "fresh", "INVALID_TARGET"
    elif choice == "alias-active":
        selected.symlink_to(v2_db.layout.root, target_is_directory=True)
        selected, code = selected / "fresh", "INVALID_TARGET"
    elif choice == "no-folder":
        selected, code = selected / "absent", "INVALID_TARGET"
    elif choice == "relative":
        selected, code = type(tmp_path)("relative"), "INVALID_TARGET"
    else:
        code = "CANCELLED"
        if choice == "no-source":
            source = None
        else:
            selected = None
    assert_code(code, lambda: restore.restore_backup(v2_db.layout, source, selected))
    assert v2_db.lock.held and not (v2_db.layout.root / "fresh").exists() and not list(tmp_path.glob(".syllva-restore-*"))
    if choice == "empty-dir":
        assert list(selected.iterdir()) == []
    if choice == "folder":
        assert (selected / "keep").read_bytes() == b"keep"
    elif choice == "file":
        assert selected.read_bytes() == b"keep"


@supported
@pytest.mark.parametrize("case", ["truncated", "missing-blob", "blob-bytes", "db-digest", "unknown-version", "count",
                                  "catalog-size", "extra-file", "db-only", "limit"])
def test_incomplete_or_unsupported_backup_refuses_without_partial(v2_db, archive, tmp_path, monkeypatch, case):
    source, key, _ = archive
    copy, target = tmp_path / "incomplete", tmp_path / "new"
    code = "INVALID_BACKUP"
    if case == "truncated":
        copy.write_bytes(source.read_bytes()[:-12])
    elif case == "missing-blob":
        duplicate_archive(source, copy, skip=f"blobs/{key[:2]}/{key}", manifest={"blob_count": 0, "blob_bytes": 0})
        code = "INCOMPLETE_LIBRARY"
    elif case == "db-only":
        with zipfile.ZipFile(source) as pkg:
            copy.write_bytes(pkg.read("state.sqlite3"))
    elif case == "limit":
        copy = source
        monkeypatch.setattr(restore, "_MAX_ARCHIVE", source.stat().st_size - 1)
        code = "BACKUP_LIMIT"
    else:
        values = {"db-digest": {"database_sha256": "0" * 64}, "unknown-version": {"version": 2}, "count": {"blob_count": False},
                  "catalog-size": {"blob_bytes": 0}}
        duplicate_archive(source, copy, manifest=values.get(case), extra=case == "extra-file", damaged_blob=case == "blob-bytes")
        if case == "unknown-version":
            code = "UNSUPPORTED_BACKUP"
    assert_code(code, lambda: restore.restore_backup(v2_db.layout, copy, target))
    assert not target.exists() and not list(tmp_path.glob(".syllva-restore-*"))


@supported
@pytest.mark.parametrize("state", ["profile", "pending-reason", "link-generation", "references", "schema", "migration"])
def test_nonportable_or_inconsistent_state_rejected_even_with_matching_database_digest(v2_db, archive, tmp_path, state):
    source, _, _ = archive
    snapshot = tmp_path / "synthetic-state.sqlite3"
    with zipfile.ZipFile(source) as pkg:
        snapshot.write_bytes(pkg.read("state.sqlite3"))
    with closing(sqlite3.connect(snapshot, isolation_level=None)) as db:
        if state == "profile":
            db.execute("INSERT INTO canvas_profile(id,profile_id,origin,user_id,display_name,token_state,created_at) "
                       "VALUES(1,?,'https://school.invalid','1','Synthetic','PENDING','t')", ("c" + "1" * 32,))
        elif state == "pending-reason":
            db.execute("INSERT INTO intake_candidates(candidate_id,channel,display_name,state,reason_code,suggestion_json,"
                       "created_at,updated_at) VALUES('c','USER_DROP','a','UNSUPPORTED','BAD',?, 't','t')", ('{"error":"synthetic"}',))
        elif state == "link-generation":
            db.execute("INSERT INTO canvas_collections(canvas_course_id,status,started_at,profile_generation) "
                       "VALUES('1','RUNNING','t','ordinary-device-generation')")
        elif state == "references":
            db.execute("INSERT INTO blobs VALUES(?, 0, 't')", (hashlib.sha256(b'').hexdigest(),))
        elif state == "migration":
            db.execute("UPDATE schema_migrations SET checksum='different build' WHERE version=20")
        else:
            db.execute("CREATE TABLE next_version (id INTEGER PRIMARY KEY)")
        db.execute("VACUUM")
    data = snapshot.read_bytes()
    packaged = tmp_path / "other-version"
    duplicate_archive(source, packaged, manifest={"database_sha256": hashlib.sha256(data).hexdigest()}, db=data)
    target = tmp_path / "destination"
    code = {"schema": "UNSUPPORTED_LIBRARY", "migration": "UNSUPPORTED_LIBRARY",
            "references": "INCOMPLETE_LIBRARY"}.get(state, "NONPORTABLE_METADATA")
    assert_code(code, lambda: restore.restore_backup(v2_db.layout, packaged, target))
    assert not target.exists() and not list(tmp_path.glob(".syllva-restore-*"))


@supported
@pytest.mark.parametrize("case", ["cancel-during", "space", "late-empty", "late-populated", "unsupported", "published-sync", "moved-output", "moved-member"])
def test_interruption_or_changed_finder_target(v2_db, archive, tmp_path, monkeypatch, case):
    source, key, content = archive
    root = tmp_path / "chosen-parent"
    root.mkdir()
    target = root / "new"
    stop = False
    publish = publication._publish
    copy = restore._copy
    def one_file(*args, **kwargs):
        nonlocal stop
        if case == "space":
            raise OSError(errno.ENOSPC, "simulated full volume")
        copy(*args, **kwargs)
        stop = case == "cancel-during"
    def before_publish(fd, staging, name):
        if case.startswith("late-"):
            target.mkdir()
            if case == "late-populated":
                (target / "keep").write_bytes(b"keep")
        elif case == "unsupported":
            raise backup.BackupError("UNSUPPORTED_FILESYSTEM")
        publish(fd, staging, name)
        if case == "moved-output":
            target.rename(root / "moved")
        elif case == "moved-member":
            (target / "state.sqlite3").rename(root / "moved-db")
    original_sync = os.fsync
    def sync(fd):
        if case == "published-sync" and target.is_dir() and os.path.samestat(os.fstat(fd), root.stat()):
            raise OSError(errno.EIO, "simulated directory sync failure")
        original_sync(fd)
    monkeypatch.setattr(restore, "_copy", one_file)
    monkeypatch.setattr(publication, "_publish", before_publish)
    monkeypatch.setattr(publication.os, "fsync", sync)
    code = {"cancel-during": "CANCELLED", "space": "NO_SPACE", "unsupported": "UNSUPPORTED_FILESYSTEM",
            "published-sync": "PUBLISHED_SYNC_UNCONFIRMED", "moved-output": "PUBLISHED_TARGET_CHANGED",
            "moved-member": "PUBLISHED_TARGET_CHANGED"}.get(case, "TARGET_EXISTS")
    assert_code(code, lambda: restore.restore_backup(v2_db.layout, source, target, cancelled=lambda: stop))
    assert not list(root.glob(".syllva-restore-*"))
    if case.startswith("late-"):
        assert list(target.iterdir()) == ([] if case == "late-empty" else [target / "keep"])
        if case == "late-populated":
            assert (target / "keep").read_bytes() == b"keep"
    elif case in ("published-sync", "moved-output", "moved-member"):
        final = root / "moved" if case == "moved-output" else target
        if case == "moved-member":
            assert not (target / "state.sqlite3").exists() and (root / "moved-db").is_file()
        assert (final / "blobs" / key[:2] / key).read_bytes() == content
    else:
        assert not target.exists()


def test_unsupported_platform_refuses_before_access(tmp_path, monkeypatch):
    monkeypatch.setattr(restore.sys, "platform", "unsupported")
    assert_code("UNSUPPORTED_FILESYSTEM", lambda: restore.restore_backup(layout(tmp_path),
                tmp_path / "not-read", tmp_path / "not-created"))
