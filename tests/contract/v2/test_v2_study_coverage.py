"""User-confirmed, current-version ranges; no publish-date/full-document fallback."""

from __future__ import annotations

import io

import pytest
from conftest import NOW

from syllva.ephemeral.memory import MemoryEphemeralStore
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.retrieval.service import LocatorNotAuthorized, RetrievalService
from syllva.study.coverage import CoverageRefused, SessionCoverage

from test_v2_intake_local import make_pdf_bytes

pytestmark = pytest.mark.contract


@pytest.fixture
def study(v2_db):
    pytest.importorskip("pypdf")
    c = v2_db.connection
    for row_id, code in [(1, "NET"), (2, "ALG")]:
        c.execute("INSERT INTO courses(id,course_key,name,code,semester,created_at) VALUES (?,?,?,?,?,?)",
                  (row_id, code, code, code, "2026-2", NOW))
    c.execute("INSERT INTO sessions(session_id,course_id,number,held_on,created_at) VALUES ('NET-S01',1,1,'2026-09-01',?)", (NOW,))
    c.execute("INSERT INTO sessions(session_id,course_id,number,held_on,created_at) VALUES ('NET-S02',1,2,'2026-09-08',?)", (NOW,))
    c.execute("INSERT INTO sessions(session_id,course_id,number,held_on,created_at) VALUES ('ALG-S01',2,1,'2026-09-01',?)", (NOW,))
    blobs = BlobStore(v2_db.layout.blobs_dir, v2_db.layout.tmp_dir)
    intake = LocalIntake(v2_db.writer(), blobs)

    def material(number, texts):
        c = intake.receive(io.BytesIO(make_pdf_bytes(texts)), display_name=f"Lec.{number} fixture.pdf",
                           mime_type="application/pdf", course_hint="NET")
        assert intake.classify(c.candidate_id).state == "AUTO_CONFIRMED"
        return intake.process(c.candidate_id).material_id

    return (
        intake, SessionCoverage(v2_db.writer()), RetrievalService(v2_db.reader(), blobs, MemoryEphemeralStore()),
        material(1, ["Chapter 1 example", "Chapter 2 opening", "Chapter 2 continued"]), material(2, ["Chapter 3"]),
    )


def test_two_sessions_split_one_material_and_add_another(study):
    _, writer, retrieval, chapter1_2, chapter3 = study
    assert retrieval.get_study_context("NET-S01", caller_scope="ui").context_id is None
    first = writer.record("NET-S01", chapter1_2, 1, "PAGE", 1, 2)
    assert writer.record("NET-S01", chapter1_2, 1, "PAGE", 1, 2) == first
    writer.record("NET-S02", chapter1_2, 1, "PAGE", 3, 3)
    writer.record("NET-S02", chapter3, 1, "PAGE", 1, 1)
    a = retrieval.get_study_context("NET-S01", caller_scope="ui")
    b = retrieval.get_study_context("NET-S02", caller_scope="ui")
    assert [str(i.locator) for i in a.sources] == [f"{chapter1_2}:p1", f"{chapter1_2}:p2"]
    assert [str(i.locator) for i in b.sources] == [f"{chapter1_2}:p3", f"{chapter3}:p1"]
    with pytest.raises(LocatorNotAuthorized):
        retrieval.get_source_chunk(a.context_id, f"{chapter1_2}:p3", caller_scope="ui")
    assert writer.revoke("NET-S01", first)
    assert retrieval.get_study_context("NET-S01", caller_scope="ui").context_id is None
    with pytest.raises(LocatorNotAuthorized):
        retrieval.get_source_chunk(a.context_id, f"{chapter1_2}:p1", caller_scope="ui")


def test_stale_and_cross_course_coverage_are_not_reinterpreted(study):
    intake, writer, retrieval, material, _ = study
    with pytest.raises(CoverageRefused):
        writer.record("ALG-S01", material, 1, "PAGE", 1, 1)
    with pytest.raises(CoverageRefused):
        writer.record("NET-S01", material, 1, "SECOND", 1, 1)
    writer.record("NET-S01", material, 1, "PAGE", 1, 1)
    original = retrieval.get_study_context("NET-S01", caller_scope="ui")
    revised = intake.replace(material, io.BytesIO(make_pdf_bytes(["New independent contents"])),
                              display_name="Lec.1 fixture.pdf", mime_type="application/pdf")
    assert intake.process(revised.candidate_id).state == "READY"
    assert writer.ranges("NET-S01")[0]["current"] == 0
    assert retrieval.get_study_context("NET-S01", caller_scope="ui").context_id is None
    with pytest.raises(CoverageRefused):
        writer.record("NET-S01", material, 1, "PAGE", 1, 1)
    with pytest.raises(LocatorNotAuthorized):
        retrieval.get_source_chunk(original.context_id, f"{material}:p1", caller_scope="ui")
    writer.record("NET-S01", material, 2, "PAGE", 1, 1)
    refreshed = retrieval.get_study_context("NET-S01", caller_scope="ui")
    assert "New independent contents" in refreshed.sources[0].content


def test_coverage_route_requires_current_local_session_and_csrf(study, v2_db):
    from starlette.testclient import TestClient
    from syllva.ui.http import create_app
    from syllva.ui.library import LibraryApi
    from syllva.ui.sessions import SessionStore

    intake, _, _, material, _ = study
    origin, port = "syllva://localhost", 49154
    sessions = SessionStore()
    library = LibraryApi(v2_db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
    app = create_app(sessions, port=port, allowed_origins=(origin,), library=library)
    route = "/api/study/sessions/NET-S01/coverage"
    body = {"material_id": material, "source_version": 1, "unit": "PAGE", "start": 2, "end": 2}
    with TestClient(app, base_url=f"http://127.0.0.1:{port}", headers={"Origin": origin}) as client:
        assert client.post(route, json=body).status_code == 401
        csrf = client.post("/api/session", json={"bootstrap": sessions.issue_bootstrap("main")}).json()["csrf"]
        assert client.post(route, json=body).status_code == 403
        assert client.post(route, json=body, headers={"X-Syllva-CSRF": csrf}).status_code == 201
        output = client.get("/api/study/sessions/NET-S01/context").json()
        assert [e["locator"] for e in output["evidence"]] == [f"{material}:p2"]


def test_transcript_coverage_selects_only_wholly_contained_time_chunks(study):
    intake, writer, retrieval, _, _ = study
    candidate = intake.receive(io.BytesIO(
        b"[00:00:00] Uncovered first minute.\n[00:01:00] Covered explanation.\n[00:02:00] Uncovered last minute.\n"),
        display_name="notes.txt")
    intake.classify(candidate.candidate_id)
    picked = intake.confirm(candidate.candidate_id, course_key="NET", kind="TRANSCRIPT")
    assert intake.process(candidate.candidate_id).state == "READY"
    writer.record("NET-S01", picked.material_id, 1, "SECOND", 60, 119)
    writer.record("NET-S01", picked.material_id, 1, "SECOND", 15, 30)  # strictly inside a bigger chunk, not permission to show it
    evidence = retrieval.get_study_context("NET-S01", caller_scope="ui").sources
    assert len(evidence) == 1 and "Covered explanation." in evidence[0].content
    assert str(evidence[0].locator) == f"{picked.material_id}:t00:01:00-00:01:59"
