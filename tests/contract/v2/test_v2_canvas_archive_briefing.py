"""Offline return briefing distinguishes PDF content changes from course metadata."""

import pytest
from test_v2_canvas_attachments import Reader, listing, setup
from test_v2_canvas_collect import CID, linked, rows  # noqa: F401 - fixture import

pytestmark = pytest.mark.contract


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
