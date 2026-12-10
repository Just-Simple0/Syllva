"""v2 migration runner and database opening (implementation spec §3.3-§3.4)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from syllva.library.paths import layout
from syllva.state.v2 import migrate
from syllva.state.v2.database import DatabaseCorrupt, open_database

pytestmark = pytest.mark.unit


def _conn() -> sqlite3.Connection:
    return sqlite3.connect(":memory:", isolation_level=None)


def test_bundled_migrations_are_contiguous_and_split_trigger_bodies_intact() -> None:
    migrations = migrate.bundled_migrations()
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))
    statements = list(migrate.split_statements(migrations[0].sql))
    triggers = [s for s in statements if s.startswith("CREATE TRIGGER")]
    assert triggers and all(s.rstrip().endswith("END;") for s in triggers)


def test_migrate_applies_once_and_records_checksums() -> None:
    conn = _conn()
    bundled = migrate.bundled_migrations()
    assert migrate.migrate(conn) == [m.version for m in bundled]
    assert migrate.migrate(conn) == []
    recorded = conn.execute("SELECT version, checksum FROM schema_migrations ORDER BY version").fetchall()
    assert [tuple(r) for r in recorded] == [(m.version, m.checksum) for m in bundled]


def test_changed_applied_migration_refuses_startup() -> None:
    conn = _conn()
    migrate.migrate(conn)
    conn.execute("UPDATE schema_migrations SET checksum = 'x'")
    with pytest.raises(migrate.MigrationChecksumMismatch):
        migrate.migrate(conn)


def test_unknown_applied_version_is_a_downgrade() -> None:
    conn = _conn()
    migrate.migrate(conn)
    conn.execute("INSERT INTO schema_migrations VALUES (99, 'c', 'now')")
    with pytest.raises(migrate.MigrationDowngrade):
        migrate.migrate(conn)


def test_failed_migration_rolls_back_everything() -> None:
    conn = _conn()
    broken = migrate.Migration(1, "001_broken.sql", "CREATE TABLE a(x);\nCREATE TABLE a(x);\n")
    with pytest.raises(migrate.MigrationError):
        migrate.migrate(conn, [broken])
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'a'").fetchone() is None
    assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 0


def test_incomplete_statement_is_rejected() -> None:
    with pytest.raises(migrate.MigrationError):
        list(migrate.split_statements("CREATE TABLE a(x"))


def test_open_database_sets_pragmas(tmp_path: Path) -> None:
    with open_database(layout(tmp_path / "d")) as db:
        conn = db.connection
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA trusted_schema").fetchone()[0] == 0
        assert db.applied_migrations == [m.version for m in migrate.bundled_migrations()]


def test_backup_is_taken_before_migrating_an_existing_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = layout(tmp_path / "d")
    with open_database(data) as db:
        assert db.backup_path is None  # fresh database: nothing to back up
    original = migrate.bundled_migrations
    shipped = [m.version for m in original()]
    nxt = shipped[-1] + 1
    extra = migrate.Migration(nxt, f"{nxt:03d}_extra.sql", "CREATE TABLE extra(x);\n")
    monkeypatch.setattr(migrate, "bundled_migrations", lambda: [*original(), extra])
    with open_database(data) as db:
        assert db.applied_migrations == [nxt]
        assert db.backup_path is not None and db.backup_path.is_file()
        backup = sqlite3.connect(db.backup_path)
        try:
            assert [r[0] for r in backup.execute("SELECT version FROM schema_migrations ORDER BY version")] == shipped
        finally:
            backup.close()


def test_corrupt_database_refuses_startup(tmp_path: Path) -> None:
    data = layout(tmp_path / "d").ensure()
    data.db_path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
    with pytest.raises((DatabaseCorrupt, sqlite3.DatabaseError)):
        open_database(data)
    # the lock is released after the failure
    with pytest.raises((DatabaseCorrupt, sqlite3.DatabaseError)):
        open_database(data)


def test_canvas_scope_migration_preserves_but_does_not_attribute_005_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = layout(tmp_path / "canvas")
    bundled = migrate.bundled_migrations
    old = bundled()[:5]
    monkeypatch.setattr(migrate, "bundled_migrations", lambda: old)
    with open_database(data) as db:
        conn = db.connection
        conn.execute("INSERT INTO courses(id, course_key, name, semester, created_at) VALUES (1,'NET','Network','s','t')")
        conn.execute(
            "INSERT INTO canvas_profile(id,profile_id,origin,user_id,display_name,token_state,token_set_at,created_at) "
            "VALUES (1,?,'https://canvas.example.edu','42','Example','SET','t','t')",
            ("c" + "0" * 32,),
        )
        conn.execute(
            "INSERT INTO canvas_courses(canvas_course_id,course_id,name,code,term_name,linked_at) "
            "VALUES ('1234',1,'Network','NET','s','t')",
        )
        conn.execute(
            "INSERT INTO canvas_items(id,canvas_course_id,kind,resource_id,title,first_seen_at,last_seen_at) "
            "VALUES (7,'1234','ASSIGNMENT','101','Legacy item','t','t')",
        )
        conn.execute(
            "INSERT INTO activities(id,course_id,activity_id,title,origin,canvas_assignment_id,created_at) "
            "VALUES (8,1,'NET-A01','Legacy work','CANVAS','101','t')",
        )
        conn.execute(
            "INSERT INTO human_gate_log(id,action,target_kind,target_id,request_hash,nonce_id,confirmed_at,shell_version) "
            "VALUES (9,'SET_SUBMISSION_STATUS','activity','NET-A01',?,'old-gate','t','test')", ("a" * 64,),
        )
        conn.execute("UPDATE activities SET submission_status='SUBMITTED',submission_gate_id=9 WHERE id=8")
        conn.execute(
            "INSERT INTO canvas_collections(id,canvas_course_id,started_at,finished_at,status,items) "
            "VALUES (10,'1234','t','t','COMPLETE',1)",
        )
    monkeypatch.setattr(migrate, "bundled_migrations", bundled)
    with open_database(data) as db:
        assert db.applied_migrations == [m.version for m in bundled()[5:]] and db.backup_path is not None
        conn = db.connection
        assert tuple(conn.execute("SELECT id,canvas_profile_id,title FROM canvas_items").fetchone()) == (
            7, "", "Legacy item",
        )
        assert tuple(conn.execute(
            "SELECT id,canvas_profile_id,canvas_course_id,submission_status,submission_gate_id FROM activities"
        ).fetchone()) == (8, None, None, "SUBMITTED", 9)
        assert tuple(conn.execute("SELECT gate_id,used_by FROM human_gate_uses").fetchone()) == (
            9, "activities:NET-A01",
        )
        assert tuple(conn.execute("SELECT id,profile_generation,link_generation,briefing_json FROM canvas_collections").fetchone()) == (
            10, None, None, None,
        )
        assert len(conn.execute("SELECT generation FROM canvas_profile").fetchone()[0]) == 32
        assert len(conn.execute("SELECT generation FROM canvas_courses").fetchone()[0]) == 32


def test_old_draft_006_briefing_database_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = layout(tmp_path / "old-draft")
    bundled = migrate.bundled_migrations
    # Exact historic Draft schema. Never reuse its version or relabel its checksum.
    old_sql = """-- A bounded metadata summary, written atomically with a COMPLETE collection.
-- NULL means no briefing (including collections from before this migration).
-- Identifies the active Canvas profile and course mapping at attempt creation.
ALTER TABLE canvas_collections ADD COLUMN briefing_scope TEXT;
ALTER TABLE canvas_collections ADD COLUMN briefing_json TEXT
  CHECK (briefing_json IS NULL OR
    (status = 'COMPLETE' AND briefing_scope IS NOT NULL AND json_valid(briefing_json)
     AND json_type(briefing_json) = 'object'));
"""
    old = migrate.Migration(6, "006_canvas_return_briefing.sql", old_sql)
    assert old.checksum == "6061c27c80eb39f0b3b8f3f135298945d094c599f60883a5f929ae4c68c39439"
    monkeypatch.setattr(migrate, "bundled_migrations", lambda: [*bundled()[:5], old])
    with open_database(data) as db:
        assert db.applied_migrations == [1, 2, 3, 4, 5, 6]
        db.connection.execute(
            "INSERT INTO canvas_collections(id,canvas_course_id,started_at,finished_at,status,items,briefing_scope,briefing_json) "
            "VALUES (9,'1234','t','t','COMPLETE',0,'old','{}')",
        )
    monkeypatch.setattr(migrate, "bundled_migrations", bundled)
    with pytest.raises(migrate.MigrationChecksumMismatch, match="006_canvas_collection_scope"):
        open_database(data)
    with sqlite3.connect(data.db_path) as conn:
        assert conn.execute("SELECT version,checksum FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone() == (
            6, old.checksum,
        )
        assert conn.execute("SELECT briefing_scope,briefing_json FROM canvas_collections WHERE id=9").fetchone() == ("old", "{}")
        assert "profile_generation" not in {r[1] for r in conn.execute("PRAGMA table_info(canvas_collections)")}
