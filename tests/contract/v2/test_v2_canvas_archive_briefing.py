"""Offline return briefing distinguishes PDF content changes from course metadata."""

import json

import pytest
from test_v2_canvas_attachments import DATA, Reader, listing, setup
from test_v2_canvas_collect import (
    CID,
    A,
    Canvas,
    M,
    _settings,
    item,
    link,
    linked,  # noqa: F401 - fixture import
    make_sync,
    module,
    rows,
)

pytestmark = pytest.mark.contract


def test_external_tools_are_current_listing_entries_not_archived_files(linked):  # noqa: F811 - fixture injection
    entries = [item(1), item(2, "Tool", "ExternalTool"), item(3, "Tool", "ExternalTool"),
               item(4, "Link", "ExternalUrl")]
    canvas = Canvas({M: ([module(7, "1주차", entries)], None)})
    reader = Reader()
    sync, _, blobs = setup(linked, canvas, reader)
    assert sync.status()["courses"][0]["external_tool_count"] is None
    for first in (True, False):
        assert sync.run()[0]["status"] == "COMPLETE"
        restarted, _, _ = setup(linked, canvas, reader)
        course = restarted.status()["courses"][0]
        assert (course["briefing"]["since"] is None) is first
        assert course["briefing"]["count"] == 0
        assert course["archive"] == {"total": 1, "checked": 1, "saved": 1, "skipped": 0, "failed": 0}
        assert course["external_tool_count"] == 2
        assert "SECRETVERIFIER" not in json.dumps(course)
    assert {file_id for _, _, file_id in reader.calls} == {"901"}
    [(digest,)] = rows(linked, "SELECT blob_sha256 FROM source_versions")
    with blobs.open(digest) as f:
        assert f.read() == DATA

    for failure, status in ((make_sync(linked, Canvas({A: ([], link(A, 3))})), "INCOMPLETE"),
                            (make_sync(linked, Canvas(), verify_error="INVALID_CREDENTIAL"), "FAILED")):
        assert failure.run()[0]["status"] == status
        course = sync.status()["courses"][0]
        assert course["archive"]["saved"] == 1  # last complete, not the current attempt
        assert course["external_tool_count"] is None

    canvas.routes[M] = ([module(7, "1주차", entries[:2])], None)
    assert sync.run()[0]["status"] == "COMPLETE"
    assert sync.status()["courses"][0]["external_tool_count"] == 1
    assert rows(linked, "SELECT active FROM canvas_items WHERE item_type='ExternalTool' ORDER BY resource_id") == [(1,), (0,)]

    # Same account, course IDs and timestamp; the active mirror row outlives the old binding.
    settings = _settings(linked)
    settings.link_course(CID, None, {})
    assert sync.status()["courses"] == []
    settings.link_course(CID, "NET", {"name": "Networks"})
    assert sync.status()["courses"][0]["external_tool_count"] is None
    assert sync.run()[0]["status"] == "COMPLETE"
    assert sync.status()["courses"][0]["external_tool_count"] == 1
    linked.connection.execute("UPDATE canvas_profile SET token_set_at = token_set_at")
    assert sync.status()["courses"][0]["external_tool_count"] is None


def test_pdf_archive_briefing_detects_changed_bytes_not_metadata_or_repair(linked):  # noqa: F811 - fixture injection
    first = b"%PDF-1.4\nsynthetic original"
    changed = b"%PDF-1.4\nsynthetic revision"
    title = "Lec.3 TCP.pdf"
    sync, _, blobs = setup(linked, listing(), Reader(first, display_name=title))
    assert sync.run()[0]["status"] == "COMPLETE"
    before = sync.status()["courses"][0]
    assert before["archive_changes"]["changes"] == [{"title": title, "change": "NEW_LOCAL_PDF"}]
    assert not before["archive_changes"]["previous"]
    assert before["briefing"]["since"] is None

    # The very same module item and title do not report a listing change.
    revision, _, _ = setup(linked, listing(), Reader(changed, display_name=title, updated_at="2026-11-02T00:00:00Z"))
    assert revision.run()[0]["status"] == "COMPLETE"
    second = revision.status()["courses"][0]
    assert second["briefing"]["count"] == 0
    assert second["archive_changes"]["changes"] == [{"title": title, "change": "REVISED_PDF"}]
    assert not second["archive_changes"]["previous"]
    [(_, checksum, revision_collection)] = rows(
        linked, "SELECT cf.candidate_id,v.blob_sha256,cf.collection_id FROM canvas_files cf "
        "JOIN source_versions v ON v.id=cf.source_version_id WHERE cf.change_kind='REVISED_PDF'",
    )

    # Restoring the missing bytes is storage maintenance, not another revision.
    blobs.delete(checksum)
    assert revision.run()[0]["status"] == "COMPLETE"
    restored = revision.status()["courses"][0]
    assert restored["archive_changes"]["previous"]
    assert restored["archive_changes"]["changes"] == second["archive_changes"]["changes"]
    assert rows(linked, "SELECT status,change_kind FROM canvas_files ORDER BY id DESC LIMIT 1") == [("STORED", None)]
    assert rows(linked, "SELECT collection_id FROM canvas_files WHERE change_kind='REVISED_PDF'") == [(revision_collection,)]

    # A locked item cannot create a new file claim or erase a previous result.
    locked, _, _ = setup(linked, listing(), Reader(locked_for_user=True, display_name=title))
    assert locked.run()[0]["status"] == "COMPLETE"
    assert locked.status()["courses"][0]["archive_changes"] == restored["archive_changes"]
    assert rows(linked, "SELECT status,change_kind FROM canvas_files ORDER BY id DESC LIMIT 1") == [("SKIPPED", None)]

    # The old period may remain on disk, but it must not show under a new link generation.
    linked.connection.execute("UPDATE canvas_courses SET generation='new-fixture-generation' WHERE canvas_course_id=?", (CID,))
    assert locked.status()["courses"][0]["archive_changes"] is None



def test_first_pdf_is_not_a_revision_of_a_text_attachment(linked):  # noqa: F811 - fixture injection
    def collect(payload, name, mime, date):
        fixture = Reader(payload, display_name=name, updated_at=date, **{"content-type": mime})
        sync, _, _ = setup(linked, listing(), fixture)
        assert sync.run()[0]["status"] == "COMPLETE"
        return sync.status()["courses"][0]

    text = b"previous text attachment"
    pdf = b"%PDF-1.4\nsynthetic PDF"
    assert collect(text, "first.txt", "text/plain", "2026-11-01T00:00:00Z")["archive_changes"] is None
    added = collect(pdf, "first.pdf", "application/pdf", "2026-11-02T00:00:00Z")
    assert added["archive_changes"]["changes"] == [{"title": "first.pdf", "change": "NEW_LOCAL_PDF"}]
    collect(text, "first.txt", "text/plain", "2026-11-03T00:00:00Z")
    same_pdf = collect(pdf, "first.pdf", "application/pdf", "2026-11-04T00:00:00Z")
    assert same_pdf["archive_changes"]["previous"]
    assert same_pdf["archive_changes"]["changes"] == added["archive_changes"]["changes"]
    newer = collect(pdf + b" changed", "first.pdf", "application/pdf", "2026-11-05T00:00:00Z")
    assert newer["archive_changes"]["changes"] == [{"title": "first.pdf", "change": "REVISED_PDF"}]



def test_relabeling_the_same_text_bytes_as_pdf_is_not_a_content_change(linked):  # noqa: F811 - fixture injection
    raw = b"%PDF-1.4\nASCII fixture that Canvas first describes as text"
    as_text, _, _ = setup(linked, listing(), Reader(raw, display_name="fixture.txt", **{"content-type": "text/plain"}))
    assert as_text.run()[0]["status"] == "COMPLETE"
    as_pdf, _, _ = setup(linked, listing(), Reader(raw, display_name="fixture.pdf", updated_at="2026-11-02T00:00:00Z"))
    assert as_pdf.run()[0]["status"] == "COMPLETE"
    assert as_pdf.status()["courses"][0]["archive_changes"] is None
    assert rows(linked, "SELECT status,change_kind FROM canvas_files ORDER BY id DESC LIMIT 1") == [("UNCHANGED", None)]
