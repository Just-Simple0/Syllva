"""Local synthetic A2 evidence helper: no GUI or owner-profile paths."""

from __future__ import annotations

import hashlib
import sys

import pytest
from scripts import macos_library_a2_fixture as tool

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Mac-only local acceptance fixture helper")


@pytest.fixture
def fixture_case(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "PARENT", tmp_path)
    case = tmp_path / (tool.PREFIX + "fixture")
    case.mkdir(mode=0o700)
    marker = case / tool.MARKER
    marker.write_bytes(tool.MARKER_BYTES)
    marker.chmod(0o600)
    for name in ("ordinary", "reference", "restores", "exports"):
        (case / name).mkdir(mode=0o700)
    return case


def test_ordinary_snapshot_has_evidence_but_no_runtime_artifacts(fixture_case):
    root = fixture_case / "ordinary"
    (root / "logs").mkdir()
    (root / "logs" / "fixture.log").write_bytes(b"excluded volatile log")
    (root / "state.sqlite3").write_bytes(b"synthetic bytes")
    recorded = tool._snapshot(fixture_case, "ordinary", None)
    assert [entry["name"] for entry in recorded["entries"]] == ["ordinary", "ordinary/state.sqlite3"]
    saved = recorded["entries"][1]
    assert saved["sha256"] == hashlib.sha256(b"synthetic bytes").hexdigest()
    assert saved["size"] == 15 and saved["mtime_ns"] and saved["ctime_ns"]
    assert str(fixture_case) not in str(recorded)
    assert tool._snapshot(fixture_case, "ordinary", None) == recorded


def test_snapshot_refuses_an_unrecognized_root_role_traversal_or_link(fixture_case):
    outside = fixture_case.parent / "another-fixture"
    outside.mkdir(mode=0o700)
    (outside / "fixture.txt").write_bytes(b"not part of the case")
    with pytest.raises(tool.FixtureError):
        tool._snapshot(outside, "ordinary", None)
    with pytest.raises(tool.FixtureError):
        tool._snapshot(fixture_case, "restored", "../another-fixture")
    with pytest.raises(tool.FixtureError):
        tool._snapshot(fixture_case, "../another-fixture", None)
    (fixture_case / "reference" / "fixture.txt").symlink_to(outside / "fixture.txt")
    with pytest.raises(tool.FixtureError, match="link"):
        tool._snapshot(fixture_case, "reference", None)
    assert (outside / "fixture.txt").read_bytes() == b"not part of the case"


def test_busy_fixture_uses_the_actual_empty_inode_without_changing_bytes_or_mode(fixture_case, monkeypatch):
    import fcntl

    name = "Syllva-복원-1a2b3c4d5e6f7081"
    recovered = fixture_case / "restores" / name
    recovered.mkdir(mode=0o700)
    lock = recovered / "db.lock"
    lock.touch(mode=0o600, exist_ok=False)
    before = tool._snapshot(fixture_case, "restored", name)

    class Contender:
        def readline(self):
            with lock.open("rb") as owner, pytest.raises(BlockingIOError):
                fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "\n"

    monkeypatch.setattr(tool.sys, "stdin", Contender())
    tool._hold_lock(fixture_case, name)
    assert tool._snapshot(fixture_case, "restored", name) == before
    with lock.open("rb") as owner:
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
