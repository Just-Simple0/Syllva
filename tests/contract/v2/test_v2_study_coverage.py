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


def test_selected_preview_never_expands_scope_or_uses_an_old_revision(study, v2_db):
    from starlette.testclient import TestClient

    from syllva.ui.http import create_app
    from syllva.ui.library import LibraryApi
    from syllva.ui.sessions import SessionStore

    intake, writer, _, m, other = study
    link = writer.record("NET-S01", m, 1, "PAGE", 1, 2)
    writer.record("NET-S02", m, 1, "PAGE", 3, 3)
    writer.record("NET-S02", other, 1, "PAGE", 1, 1)

    port, origin = 49154, "syllva://localhost"
    sessions = SessionStore()
    library = LibraryApi(v2_db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
    app = create_app(sessions, port=port, allowed_origins=(origin,), library=library)
    base = "/api/study/sessions/NET-S01"
    url = f"http://127.0.0.1:{port}"

    def login(label):
        client = TestClient(app, base_url=url, headers={"Origin": origin})
        csrf = client.post("/api/session", json={"bootstrap": sessions.issue_bootstrap(label)}).json()["csrf"]
        client.headers["X-Syllva-CSRF"] = csrf
        return client

    main = login("main")
    picked = main.get(base + "/context").json()
    path = base + "/evidence-preview"
    choice = {"locator": f"{m}:p2", "part": 1}
    body = {"context_id": picked["context_id"], "selections": [choice]}
    assert TestClient(app, base_url=url, headers={"Origin": origin}).post(path, json=body).status_code == 401
    assert main.post(path, json=body, headers={"X-Syllva-CSRF": "wrong"}).status_code == 403
    assert main.post(path, json=body, headers={"Origin": "https://foreign.invalid"}).status_code == 403
    clean = main.post(path, json=body)
    assert clean.status_code == 200 and clean.headers["cache-control"] == "no-store"
    assert clean.json() == {"evidence": [{**choice, "parts": 1, "source_version": 1, "text": "Chapter 2 opening"}]}
    assert "Chapter 1" not in clean.text and "Chapter 3" not in clean.text
    assert login("notes").post(path, json=body).status_code == 403
    assert main.post("/api/study/sessions/NET-S02/evidence-preview", json=body).status_code == 403
    wide = main.get(f"/api/library/{m}/context").json()
    assert main.post(path, json={**body, "context_id": wide["context_id"]}).status_code == 403
    assert main.post(path, json={**body, "selections": [choice, {"locator": f"{m}:p3", "part": 1}]}).status_code == 403
    assert main.post(path, json={**body, "selections": [choice, choice]}).status_code == 400
    assert main.post(path, json={**body, "selections": [{**choice, "part": True}]}).status_code == 400
    assert main.post(path, json={**body, "selections": []}).status_code == 400
    assert writer.revoke("NET-S01", link)
    assert main.post(path, json=body).status_code == 403
    writer.record("NET-S01", m, 1, "PAGE", 2, 2)
    old_context = main.get(base + "/context").json()["context_id"]
    revision = intake.replace(m, io.BytesIO(make_pdf_bytes(["New page 1", "New page 2"])),
                              display_name="Lec.1 fixture.pdf", mime_type="application/pdf")
    assert intake.process(revision.candidate_id).state == "READY"
    writer.record("NET-S01", m, 2, "PAGE", 2, 2)
    assert main.post(path, json={**body, "context_id": old_context}).status_code == 403
    current = main.get(base + "/context").json()
    valid = main.post(path, json={**body, "context_id": current["context_id"]})
    assert valid.json()["evidence"] == [{**choice, "parts": 1, "source_version": 2, "text": "New page 2"}]


def test_preview_rechecks_coverage_after_its_last_read(study, monkeypatch):
    _, writer, retrieval, m, _ = study
    link = writer.record("NET-S01", m, 1, "PAGE", 1, 2)
    original = retrieval.get_study_context("NET-S01", caller_scope="ui")
    pick = ((f"{m}:p1", 1), (f"{m}:p2", 1))
    read = retrieval.get_source_chunk

    def invalidate_after_read(context, locator, *, caller_scope, part=1):
        piece = read(context, locator, caller_scope=caller_scope, part=part)
        if locator == pick[-1][0]:
            assert writer.revoke("NET-S01", link)
        return piece

    monkeypatch.setattr(retrieval, "get_source_chunk", invalidate_after_read)
    with pytest.raises(LocatorNotAuthorized, match="no longer current"):
        retrieval.selected_study_evidence("NET-S01", original.context_id, pick, caller_scope="ui")


def test_exam_draft_revision_is_explicit_and_never_confirms_scope(study, v2_db):
    from starlette.testclient import TestClient

    from syllva.ui.http import create_app
    from syllva.ui.library import LibraryApi
    from syllva.ui.sessions import SessionStore

    intake, coverage, _, chapter, chapter3 = study
    coverage.record("NET-S01", chapter, 1, "PAGE", 1, 2)
    coverage.record("NET-S02", chapter, 1, "PAGE", 3, 3)
    coverage.record("NET-S02", chapter3, 1, "PAGE", 1, 1)

    port, origin = 49154, "syllva://localhost"
    sessions = SessionStore()
    library = LibraryApi(v2_db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
    app = create_app(sessions, port=port, allowed_origins=(origin,), library=library)
    # Repo supports distinct course keys and uppercase codes used for entity ids.
    v2_db.connection.execute("UPDATE courses SET course_key='net-2026' WHERE course_key='NET'")
    base = "/api/study/exams"
    client = TestClient(app, base_url=f"http://127.0.0.1:{port}", headers={"Origin": origin})
    pick = {"material_id": chapter, "source_version": 1, "unit": "PAGE", "start": 2, "end": 3}
    proposal = {"exam_id": None, "expected_revision": 0, "course_key": "net-2026", "title": "중간고사",
                "notice_revision": "공지 1차", "ranges": [pick]}
    assert client.get(base).status_code == 401
    assert client.post(base, json=proposal).status_code == 401
    csrf = client.post("/api/session", json={"bootstrap": sessions.issue_bootstrap("main")}).json()["csrf"]
    assert client.post(base, json=proposal).status_code == 403
    client.headers["X-Syllva-CSRF"] = csrf
    assert client.get(base).json()["exams"] == []  # confirmed lectures are not exams
    assert [x["material_id"] for x in client.get(base + "/materials", params={"course": "net-2026"}).json()["materials"]] == [chapter, chapter3]
    assert client.post(base, json={**proposal, "scope_confirmed": True}).status_code == 409
    assert client.post(base, json={**proposal, "course_key": "ALG"}).status_code == 409
    assert client.post(base, json={**proposal, "ranges": [{**pick, "source_version": 2}]}).status_code == 409
    assert client.post(base, json={**proposal, "ranges": [pick, pick]}).status_code == 409
    assert client.post(base, json={**proposal, "ranges": [{**pick, "end": 900000}]}).status_code == 409
    saved = client.post(base, json=proposal)
    assert saved.status_code == 201
    exam = saved.json()["exam_id"]
    assert exam == "NET-E01"
    [first] = client.get(base).json()["exams"]
    assert first["state"] == "PROVISIONAL" and first["ranges"] == [pick]
    assert "source_hash" not in saved.text and "source_row_id" not in client.get(base).text

    change = {**proposal, "exam_id": exam, "expected_revision": 1, "notice_revision": "공지 2차"}
    assert client.post(base, json=change).json()["revision"] == 2  # same material, changed notice
    assert client.post(base, json=change).status_code == 409  # stale edit
    [second] = client.get(base).json()["exams"]
    assert second["notice_revision"] == "공지 2차" and second["revision"] == 2 and second["ranges"] == [pick]
    revised_range = {**pick, "start": 3}
    assert client.post(base, json={**change, "expected_revision": 2, "ranges": [revised_range]}).json()["revision"] == 3
    [third] = client.get(base).json()["exams"]
    assert third["ranges"] == [revised_range]  # only the explicit exam range
    snapshots = list(v2_db.connection.execute("SELECT basis_hash, ranges_json FROM exam_scope_drafts ORDER BY revision"))
    assert len({s["basis_hash"] for s in snapshots}) == 3
    assert snapshots[0]["ranges_json"] == snapshots[1]["ranges_json"] != snapshots[2]["ranges_json"]
    assert v2_db.connection.execute("SELECT scope_confirmed, scope_gate_id FROM exams").fetchone()[:] == (0, None)
    assert v2_db.connection.execute("SELECT count(*) FROM human_gate_log").fetchone()[0] == 0

    newer = intake.replace(chapter, io.BytesIO(make_pdf_bytes(["Replacement chapter"])), display_name="Lec.1 fixture.pdf",
                           mime_type="application/pdf")
    assert intake.process(newer.candidate_id).state == "READY"
    [old] = client.get(base).json()["exams"]
    assert old["state"] == "STALE" and old["ranges"] == [revised_range]


def test_exam_gate_binds_exact_draft_even_with_unchanged_material(study, v2_db):
    import base64

    from syllva.core.secret import Secret
    from syllva.gate import mac
    from syllva.gate.service import GateError, GateService
    from syllva.study.exam_drafts import ExamDrafts

    intake, _, _, material, other = study
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    secret = bytes(range(32))  # synthetic fake Shell only
    live = {"one"}
    clock = [1000.0]
    service = GateService(v2_db.writer(), live.__contains__, secret=Secret(secret), shell_version="test", clock=lambda: clock[0],
                          exam_target=lambda writer, key: ExamDrafts(writer, intake.blobs).confirmation_target(key))
    pick = {"material_id": material, "source_version": 1, "unit": "PAGE", "start": 1, "end": 2}
    body = {"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "시험",
            "notice_revision": "공지 1차", "ranges": [pick]}
    exam, _ = drafts.save(body)
    params = {"exam_id": exam, "material_ids": [material]}

    def begin():
        nonce = service.begin("one", "main", "CONFIRM_EXAM_SCOPE", exam, params)
        view = service.view(nonce, "main")
        token = base64.urlsafe_b64encode(mac.compute(secret, nonce, str(view["request_hash"]))).decode().rstrip("=")
        return nonce, view, token

    with pytest.raises(GateError):
        service.begin("one", "main", "CONFIRM_EXAM_SCOPE", exam, {**params, "material_ids": [material, other]})
    old, shown, sig = begin()
    assert "공지 1차" in shown["summary"] and "1–2쪽" in shown["summary"]
    assert service.confirm(old, "notes", sig)["reason"] == "WRONG_WINDOW"
    drafts.save({**body, "exam_id": exam, "expected_revision": 1, "notice_revision": "공지 2차"})
    assert service.confirm(old, "main", sig)["reason"] == "TARGET_CHANGED"
    assert v2_db.connection.execute("SELECT COUNT(*) FROM human_gate_log").fetchone()[0] == 0

    clock[0] += 3
    nonce, view, sig = begin()
    assert "공지 2차" in view["summary"]
    assert service.confirm(nonce, "main", sig)["status"] == "COMMITTED"
    assert service.confirm(nonce, "main", sig)["status"] == "COMMITTED"
    assert [(x["state"], x["revision"]) for x in drafts.list()] == [("CONFIRMED", 2)]
    practice = drafts.practice_scope(exam)
    assert practice is not None and practice.proof.revision == 2
    assert {(cut.start, cut.end, cut.part) for cut in practice.indexed_locators} == {(1, 1, 1), (2, 2, 1)}
    assert all(cut.source.source_hash.startswith("sha256:") for cut in practice.indexed_locators)
    assert v2_db.connection.execute("SELECT COUNT(*) FROM exam_scope_confirmations").fetchone()[0] == 1

    drafts.save({**body, "exam_id": exam, "expected_revision": 2, "notice_revision": "공지 3차",
                 "ranges": [{**pick, "start": 2, "end": 3}]})
    assert [(x["state"], x["revision"]) for x in drafts.list()] == [("PROVISIONAL", 3)]
    assert drafts.practice_scope(exam) is None
    assert v2_db.connection.execute("SELECT COUNT(*) FROM exam_scope_confirmations").fetchone()[0] == 1
    new_nonce, view, new_sig = begin()
    assert "2–3쪽" in view["summary"]
    newer = intake.replace(material, io.BytesIO(make_pdf_bytes(["new"])), display_name="Lec.1 fixture.pdf",
                           mime_type="application/pdf")
    assert intake.process(newer.candidate_id).state == "READY"
    assert service.confirm(new_nonce, "main", new_sig)["reason"] == "TARGET_CHANGED"
    assert drafts.list()[0]["state"] == "STALE"
    assert v2_db.connection.execute("SELECT COUNT(*) FROM human_gate_log").fetchone()[0] == 1


def test_exam_native_gate_rolls_back_if_receipt_cannot_be_written(study, v2_db):
    import base64
    import sqlite3
    from contextlib import closing

    from syllva.core.secret import Secret
    from syllva.gate import mac
    from syllva.gate.service import GateService
    from syllva.study.exam_drafts import ExamDrafts

    intake, _, _, material, _ = study
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    exam, _ = drafts.save({"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "Test",
                          "notice_revision": "notice", "ranges": [
                              {"material_id": material, "source_version": 1, "unit": "PAGE", "start": 1, "end": 1}
                          ]})
    secret = bytes(range(32))
    gate = GateService(v2_db.writer(), lambda _: True, secret=Secret(secret), shell_version="test",
                       exam_target=lambda writer, key: ExamDrafts(writer, intake.blobs).confirmation_target(key))
    nonce = gate.begin("one", "main", "CONFIRM_EXAM_SCOPE", exam, {"exam_id": exam, "material_ids": [material]})
    sig = base64.urlsafe_b64encode(mac.compute(secret, nonce, str(gate.view(nonce, "main")["request_hash"]))).decode().rstrip("=")
    with closing(sqlite3.connect(v2_db.layout.db_path)) as test_fixture:
        test_fixture.execute("CREATE TRIGGER fail_exam_receipt BEFORE INSERT ON exam_scope_confirmations "
                             "BEGIN SELECT RAISE(ABORT, 'SYNTHETIC_WRITE_FAILURE'); END")
        test_fixture.commit()
    assert gate.confirm(nonce, "main", sig)["reason"] == "COMMIT_FAILED"
    assert v2_db.connection.execute("SELECT scope_confirmed, scope_gate_id FROM exams").fetchone()[:] == (0, None)
    for table in ("human_gate_log", "human_gate_uses", "exam_scope_confirmations"):
        assert v2_db.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert drafts.list()[0]["state"] == "PROVISIONAL"


def test_native_exam_summary_includes_every_selected_range(study, v2_db):
    from syllva.core.secret import Secret
    from syllva.gate.service import GateService
    from syllva.study.exam_drafts import ExamDrafts

    intake, _, _, material, _ = study
    new = intake.replace(material, io.BytesIO(make_pdf_bytes([f"Material page {p}" for p in range(1, 13)])),
                         display_name="Lec.1 fixture.pdf", mime_type="application/pdf")
    assert intake.process(new.candidate_id).state == "READY"
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    exam, _ = drafts.save({"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "Test",
                          "notice_revision": "notice", "ranges": [
                              {"material_id": material, "source_version": 2, "unit": "PAGE", "start": p, "end": p}
                              for p in range(1, 13)
                          ]})
    service = GateService(v2_db.writer(), lambda _: True, secret=Secret(b"k" * 32), shell_version="test",
                          exam_target=lambda writer, key: ExamDrafts(writer, intake.blobs).confirmation_target(key))
    n = service.begin("one", "main", "CONFIRM_EXAM_SCOPE", exam, {"exam_id": exam, "material_ids": [material]})
    summary = service.view(n, "main")["summary"].splitlines()
    assert all(f"{material} v2: {p}–{p}쪽" in summary for p in range(1, 13))
