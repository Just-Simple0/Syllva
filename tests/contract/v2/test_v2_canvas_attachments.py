"""Canvas archives verified metadata/bytes only after a complete listing."""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from syllva.canvas.archive import CanvasArchive
from syllva.canvas.attachments import AttachmentError, FileReference, read_file
from syllva.canvas.sync import CanvasSync
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore

from test_v2_canvas_collect import A, CID, KST, M, N, NOW, ORIGIN, Canvas, FakeCredentials, item, link, linked, module, rows

pytestmark = pytest.mark.contract
DATA = b"%PDF-1.4\nfixture"
CHANGE = b"%PDF-1.5\nrevised"


class Reader:
    def __init__(self, data=DATA, **overrides):
        self.data = data
        self.meta = {
            "id": 901, "display_name": "week-01-lecture.pdf", "size": len(data), "content-type": "application/pdf",
            "updated_at": "2026-11-01T00:00:00Z", "url": f"{ORIGIN}/files/901/download?verifier=FIXTURE",
            **overrides,
        }
        self.calls = []

    def file_metadata(self, course_id, file_id, token, *, deadline=None):
        self.calls.append(("meta", course_id, file_id))
        return dict(self.meta)

    def download(self, url, token, *, course_id, file_id, expected_size, deadline, file_hosts):
        self.calls.append(("bytes", course_id, file_id))
        assert url == self.meta["url"] and expected_size == self.meta["size"]
        return self.data


def setup(linked, canvas, reader):
    @contextmanager
    def fetch(origin, token):
        yield canvas.fetch

    @contextmanager
    def files(origin):
        assert origin == ORIGIN
        yield reader

    blobs = BlobStore(linked.layout.blobs_dir, linked.layout.tmp_dir)
    intake = LocalIntake(linked.writer(), blobs)
    archive = CanvasArchive(linked.writer(), intake, open_reader=files)
    sync = CanvasSync(linked.writer(), FakeCredentials(), verify=lambda *_: {"user_id": "42"},
                      open_fetch=fetch, now=lambda: NOW, tz=KST, archive=archive)
    return sync, intake, blobs


def listing():
    return Canvas({M: ([module(7, "1주차", [item(1)])], None)})


def test_only_proven_metadata_bytes_accepted_and_original_retained(linked):
    reader = Reader()
    sync, _, blobs = setup(linked, listing(), reader)
    assert sync.run()[0]["status"] == "COMPLETE"
    assert reader.calls == [("meta", 1234, "901"), ("bytes", 1234, "901"), ("meta", 1234, "901")]
    assert rows(linked, "SELECT channel FROM intake_candidates") == [("CANVAS",)]
    assert rows(linked, "SELECT provider FROM source_files") == [("canvas",)]
    [(digest,)] = rows(linked, "SELECT blob_sha256 FROM source_versions")
    with blobs.open(digest) as f:
        assert f.read() == DATA
    assert "FIXTURE" not in json.dumps(sync.status())
    assert sync.status()["courses"][0]["archive"] == dict(total=1, checked=1, saved=1, skipped=0, failed=0)
    sync.run()
    assert rows(linked, "SELECT status FROM canvas_files ORDER BY id") == [("STORED",), ("UNCHANGED",)]
    assert len(rows(linked, "SELECT id FROM intake_candidates")) == 1
    lost, _, _ = setup(linked, Canvas(), reader)
    lost.run()
    assert lost.status()["courses"][0]["archive"]["total"] == 0
    with blobs.open(digest) as f:
        assert f.read() == DATA


def test_changed_file_is_preserved_and_does_not_silently_replace_prior_material(linked):
    first, _, blobs = setup(linked, listing(), Reader())
    first.run()
    second, intake, _ = setup(linked, listing(), Reader(CHANGE, updated_at="2026-11-02T00:00:00Z"))
    second.run()
    [(old,), (new,)] = rows(linked, "SELECT blob_sha256 FROM source_versions ORDER BY id")
    with blobs.open(old) as f:
        assert f.read() == DATA
    with blobs.open(new) as f:
        assert f.read() == CHANGE
    [(candidate_id,)] = rows(linked, "SELECT candidate_id FROM canvas_files ORDER BY id DESC LIMIT 1")
    result = intake.classify(candidate_id)
    assert result.state == "NEEDS_REVIEW"
    assert "CANVAS_REVISION_REVIEW" in result.suggestion["blockers"]


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"id": 997}, "FILE_METADATA_MISMATCH"),
    ({"display_name": "../private.pdf"}, "FILE_BAD_NAME"),
    ({"display_name": "slides\u202e.pdf"}, "FILE_BAD_NAME"),
    ({"locked_for_user": True}, "FILE_LOCKED"),
    ({"content-type": "application/octet-stream"}, "FILE_TYPE_UNSUPPORTED"),
    ({"size": 9999}, "FILE_SIZE_UNSUPPORTED"),
])
def test_invalid_metadata_never_requests_bytes(overrides, reason):
    reader = Reader(**overrides)
    with pytest.raises(AttachmentError, match=reason):
        read_file(reader, CID, (FileReference("901"),), "7~fixture", max_bytes=128)
    assert reader.calls == [("meta", 1234, "901")]


def test_reread_mismatch_and_short_body_never_admitted():
    class Changed(Reader):
        def file_metadata(self, *args, **kwargs):
            result = super().file_metadata(*args, **kwargs)
            if len(self.calls) == 3:
                result["updated_at"] = "2026-11-02T00:00:00Z"
            return result

    with pytest.raises(AttachmentError, match="FILE_METADATA_MISMATCH"):
        read_file(Changed(), CID, (FileReference("901"),), "7~fixture", max_bytes=128)
    with pytest.raises(AttachmentError, match="SIZE_MISMATCH"):
        read_file(Reader(size=len(DATA) + 1), CID, (FileReference("901"),), "7~fixture", max_bytes=128)


def test_incomplete_metadata_collection_never_calls_file_reader(linked):
    reader = Reader()
    canvas = listing()
    canvas.routes[A] = ([], link(A, 3))
    sync, _, _ = setup(linked, canvas, reader)
    assert sync.run()[0]["status"] == "INCOMPLETE"
    assert not reader.calls and not rows(linked, "SELECT id FROM canvas_files")


def test_connection_replaced_inside_download_cannot_write_an_archive(linked):
    class Changed(Reader):
        def download(self, *args, **kwargs):
            linked.connection.execute("UPDATE canvas_profile SET token_set_at = token_set_at")
            return super().download(*args, **kwargs)

    reader = Changed()
    sync, _, _ = setup(linked, listing(), reader)
    assert sync.run()[0]["status"] == "COMPLETE"  # prior metadata completed *before* transfer
    assert reader.calls == [("meta", 1234, "901"), ("bytes", 1234, "901")]
    assert not rows(linked, "SELECT id FROM canvas_files")
    assert not rows(linked, "SELECT id FROM intake_candidates")
    assert sync.status()["courses"][0]["archive"] is None


def test_attachment_with_conflicting_announcement_metadata_does_not_download(linked):
    reader = Reader()
    canvas = listing()
    canvas.routes[N] = ([{"id": 22, "title": "Notice", "attachments": [
        {"id": 901, "display_name": "Different.pdf", "size": len(DATA)}
    ]}], None)
    sync, _, _ = setup(linked, canvas, reader)
    sync.run()
    assert reader.calls == [("meta", 1234, "901")]
    assert rows(linked, "SELECT status, reason FROM canvas_files") == [("FAILED", "FILE_METADATA_MISMATCH")]


@pytest.mark.parametrize("verified", [False, True])
def test_only_unverified_material_is_revised_in_place(linked, verified):
    pytest.importorskip("pypdf")
    from conftest import gate
    from test_v2_intake_local import make_pdf_bytes

    original = make_pdf_bytes(["This is the lecture original"])
    new = make_pdf_bytes(["This is the lecture revision"])
    first, intake, _ = setup(linked, listing(), Reader(original, display_name="Lec.3 TCP.pdf"))
    first.run()
    [(first_id,)] = rows(linked, "SELECT candidate_id FROM intake_candidates")
    assert intake.classify(first_id).state == "AUTO_CONFIRMED"
    assert intake.process(first_id).state == "READY"
    if verified:
        gate_id = gate(linked.connection, "VERIFY_MATERIAL", "material", "NET-M01", "archive-verify")
        linked.connection.execute(
            "INSERT INTO material_usage(material_id,verified,verified_gate_id) "
            "SELECT id,1,? FROM materials WHERE material_id='NET-M01'", (gate_id,))
    later, intake, _ = setup(linked, listing(), Reader(new, updated_at="2026-11-02T00:00:00Z",
                                                      display_name="Lec.3 TCP.pdf"))
    later.run()
    [(old_source, _, _), (new_source, parent, _)] = rows(
        linked, "SELECT source_file_id, supersedes_id, id FROM source_versions ORDER BY id")
    [(replacement_id,)] = rows(linked, "SELECT candidate_id FROM canvas_files ORDER BY id DESC LIMIT 1")
    if verified:
        assert old_source != new_source and parent is None
        assert intake.classify(replacement_id).suggestion["blockers"] == ["REPLACES_VERIFIED"]
        assert rows(linked, "SELECT verified, verified_gate_id FROM material_usage") == [(1, gate_id)]
        assert rows(linked, "SELECT processing_status FROM materials") == [("READY",)]
        from syllva.intake.v2.pipeline import IntakeError
        with pytest.raises(IntakeError, match="not a replacement"):
            intake.confirm_canvas_replacement(replacement_id, "NET-M99")
        accepted = intake.confirm_canvas_replacement(replacement_id, "NET-M01")
        assert accepted.state == "CONFIRMED" and accepted.material_id == "NET-M01"
        assert intake.get(replacement_id).state == "DISMISSED"
        assert rows(linked, "SELECT material_id FROM materials") == [("NET-M01",)]
        assert [row[0] for row in linked.connection.execute(
            "SELECT source_version FROM source_versions WHERE source_file_id=? ORDER BY id", (old_source,))] == [1, 2]
        assert intake.process(accepted.candidate_id).state == "READY"
        third, intake, _ = setup(linked, listing(), Reader(make_pdf_bytes(["Third version"]),
                                 updated_at="2026-11-03T00:00:00Z", display_name="Lec.3 TCP.pdf"))
        third.run()
        [(third_id,)] = rows(linked, "SELECT candidate_id FROM canvas_files ORDER BY id DESC LIMIT 1")
        third_review = intake.classify(third_id)
        assert third_review.suggestion["blockers"] == ["REPLACES_VERIFIED"]
        assert third_review.suggestion["canvas_replacement"]["material_id"] == "NET-M01"
        from starlette.testclient import TestClient
        from syllva.ui.http import create_app
        from syllva.ui.library import LibraryApi
        from syllva.ui.sessions import SessionStore
        store = SessionStore()
        origin, port = "syllva://localhost", 49153
        library = LibraryApi(linked, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
        app = create_app(store, port=port, allowed_origins=(origin,), library=library)
        with TestClient(app, base_url=f"http://127.0.0.1:{port}", headers={"Origin": origin}) as client:
            route = f"/api/library/{third_id}/canvas-replacement"
            request = {"material_id": "NET-M01"}
            assert client.post(route, json=request).status_code == 401
            token = store.issue_bootstrap("main")
            csrf = client.post("/api/session", json={"bootstrap": token}).json()["csrf"]
            assert client.post(route, json=request).status_code == 403
            result = client.post(route, json=request, headers={"X-Syllva-CSRF": csrf})
            assert result.status_code == 200 and result.json()["material_id"] == "NET-M01"
            assert intake.process(result.json()["candidate_id"]).state == "READY"
        assert [row[0] for row in linked.connection.execute(
            "SELECT source_version FROM source_versions WHERE source_file_id=? ORDER BY id", (old_source,))] == [1, 2, 3]
        assert rows(linked, "SELECT material_id FROM materials") == [("NET-M01",)]
        assert len(rows(linked, "SELECT archived_candidate_id FROM canvas_revision_acceptances")) == 2
    else:
        assert old_source == new_source and parent is not None
        revised = intake.get(replacement_id)
        assert revised.state == "AUTO_CONFIRMED" and revised.material_id == "NET-M01"
        assert rows(linked, "SELECT processing_status FROM materials") == [("PENDING",)]
        assert intake.process(replacement_id).state == "READY"
