"""Local HTTP acceptance: edit only one section and never relabel stale evidence."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from test_v2_intake_local import make_pdf_bytes
from test_v2_study_coverage import study  # noqa: F401 - fixture import

from syllva.core.secret import Secret
from syllva.domain.errors import PolicyViolation
from syllva.gate import mac
from syllva.gate.service import GateService
from syllva.state.v2.ownership import Actor, Owner
from syllva.study.exam_drafts import ExamDrafts
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract
ORIGIN, URL = "syllva://localhost", "http://127.0.0.1:49154"


def test_notes_preview_conflicts_stale_and_persistence(study, v2_db):  # noqa: F811 - fixture injection
    intake, _, _, chapter, lab = study
    db = v2_db.connection
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    transcript = intake.receive(io.BytesIO(b"[00:01:00] Synthetic lab explanation.\n"), display_name="notes-fixture.txt")
    intake.classify(transcript.candidate_id)
    transcript = intake.confirm(transcript.candidate_id, course_key="NET", kind="TRANSCRIPT")
    assert intake.process(transcript.candidate_id).state == "READY"
    ranges = [{"material_id": material, "source_version": 1, "unit": "PAGE", "start": first, "end": last}
              for material, first, last in ((chapter, 2, 3), (lab, 1, 1))]
    ranges.append({"material_id": transcript.material_id, "source_version": 1,
                   "unit": "SECOND", "start": 60, "end": 60})
    exam, rev = drafts.save({"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "Synthetic",
                             "notice_revision": "Notice 1", "ranges": ranges})
    key = bytes(range(32))
    gate = GateService(v2_db.writer(), lambda _: True, secret=Secret(key), shell_version="test",
                       exam_target=lambda w, exam_id: ExamDrafts(w, intake.blobs).confirmation_target(exam_id))

    def confirm():
        nonce = gate.begin("synthetic", "main", "CONFIRM_EXAM_SCOPE", exam, {
            "exam_id": exam, "material_ids": [chapter, lab, transcript.material_id],
        })
        sig = base64.urlsafe_b64encode(mac.compute(key, nonce, str(gate.view(nonce, "main")["request_hash"])))
        assert gate.confirm(nonce, "main", sig.decode().rstrip("="))["status"] == "COMMITTED"

    def make_app(sessions):
        return create_app(sessions, port=49154, allowed_origins=(ORIGIN,),
                          library=LibraryApi(v2_db, intake.blobs, intake, kick=lambda: None,
                                             upload_limit=intake.config.max_bytes))

    def login(app, sessions, label):
        client = TestClient(app, base_url=URL, headers={"Origin": ORIGIN})
        result = client.post("/api/session", json={"bootstrap": sessions.issue_bootstrap(label)})
        client.headers["X-Syllva-CSRF"] = result.json()["csrf"]
        return client

    sessions = SessionStore()
    app = make_app(sessions)
    main, second = login(app, sessions, "main"), login(app, sessions, "notes")
    path = "/api/study/notes/" + exam
    assert TestClient(app, base_url=URL).get(path).status_code == 401
    assert main.get(path).json() == {"scope_revision": None, "sections": [], "locators": [], "locators_truncated": False,
                                      "locator_offset": 0}
    confirm()
    locators = main.get(path).json()["locators"]
    a = next(x for x in locators if x["material_id"] == chapter and x["start"] == 2)
    b = next(x for x in locators if x["material_id"] == lab)
    first = {"scope_revision": rev, "section": 1, "expected_revision": 0, "title": "Chapter 2",
             "body": "Original note", "change_reason": "Initial note", "citation": a}
    seconds = next(x for x in locators if x["unit"] == "SECOND")
    assert seconds["material_id"] == transcript.material_id and seconds["start"] == 60
    second_section = {**first, "section": 2, "title": "Unrelated section", "body": "Keep exactly", "citation": seconds}
    assert main.post(path + "/preview", json={**first, "citation": {**a, "start": 1, "end": 1}}).status_code == 409
    for invalid in ({**first, "body": "\ud800"}, {**first, "expected_revision": False}):
        assert main.post(path + "/preview", content=json.dumps(invalid),
                         headers={"Content-Type": "application/json"}).status_code == 409
    assert main.post(path + "/preview", json=first, headers={"X-Syllva-CSRF": "wrong"}).status_code == 403

    def preview(client, change):
        count = db.total_changes
        response = client.post(path + "/preview", json=change)
        assert response.status_code == 200 and db.total_changes == count
        return response.json()

    def save(client, change):
        return client.post(path + "/save", json={**change, "preview_token": preview(client, change)["preview_token"]})

    assert save(main, first).status_code == 201
    assert save(main, second_section).status_code == 201
    old = main.get(path).json()["sections"]
    changed = {**first, "expected_revision": 1, "body": "Add the missing lab in Chapter 2",
               "change_reason": "Missing lab received", "citation": b}
    p = preview(main, changed)
    assert p["before"] == {"revision": 1, "title": "Chapter 2", "body": "Original note"}
    assert p["after"] == changed
    submitted = {**changed, "preview_token": p["preview_token"]}
    stale_race = {**changed, "body": "Unrelated replacement from another window"}
    stale_token = preview(second, stale_race)["preview_token"]
    assert second.post(path + "/save", json=submitted).status_code == 409
    assert main.post(path + "/save", json={**submitted, "title": "Unpreviewed"}).status_code == 409
    assert main.post(path + "/save", json=submitted).status_code == 201
    assert main.post(path + "/save", json=submitted).status_code == 409
    assert second.post(path + "/save", json={**stale_race, "preview_token": stale_token}).status_code == 409
    after = main.get(path).json()["sections"]
    assert len(after) == 2 and after[1] == old[1]
    assert after[0] == {"section": 1, "revision": 2, "title": changed["title"], "body": changed["body"],
                        "change_reason": changed["change_reason"], "citation": b, "evidence_status": "CURRENT"}
    assert db.execute("SELECT body FROM consolidated_note_sections WHERE section=1 AND revision=1").fetchone()[0] == first["body"]
    with pytest.raises(sqlite3.IntegrityError, match="NOTE_REVISION_IMMUTABLE"):
        db.execute("UPDATE consolidated_note_sections SET body='modified'")
    with pytest.raises(PolicyViolation):
        v2_db.writer().insert(Owner.USER, Actor.CORE_AGENT_OUTPUT, "consolidated_note_sections", {})

    next_edit = {**changed, "expected_revision": 2, "body": "Preview against the old lab"}
    token = preview(main, next_edit)["preview_token"]
    restart_sessions = SessionStore()
    fresh = login(make_app(restart_sessions), restart_sessions, "main")
    assert fresh.get(path).json()["sections"] == after
    assert fresh.post(path + "/save", json={**next_edit, "preview_token": token}).status_code == 409
    replacement = intake.replace(lab, io.BytesIO(make_pdf_bytes(["Replacement synthetic lab"])),
                                 display_name="Lec.2 fixture.pdf", mime_type="application/pdf")
    assert intake.process(replacement.candidate_id).state == "READY"
    assert main.post(path + "/save", json={**next_edit, "preview_token": token}).status_code == 409
    stale = fresh.get(path).json()
    assert stale["scope_revision"] is None and stale["locators"] == []
    assert all(row["citation"] is None and row["evidence_status"] == "STALE" for row in stale["sections"])
    assert [row["body"] for row in stale["sections"]] == [row["body"] for row in after]
    ranges[1]["source_version"] = 2
    _, new_rev = drafts.save({"exam_id": exam, "expected_revision": rev, "course_key": "NET", "title": "Synthetic",
                              "notice_revision": "Notice 2", "ranges": ranges})
    confirm()
    rebound = fresh.get(path).json()
    assert rebound["scope_revision"] == new_rev and rebound["sections"] == stale["sections"]
    assert save(fresh, {**next_edit, "scope_revision": new_rev}).status_code == 201
    now = fresh.get(path).json()["sections"]
    assert now[0]["evidence_status"] == "CURRENT" and now[1] == stale["sections"][1]


def test_notes_show_old_exam_and_cite_a_later_source_page(study, v2_db):  # noqa: F811 - fixture injection
    intake, _, _, _, _ = study
    candidate = intake.receive(io.BytesIO(make_pdf_bytes([f"Synthetic page {n}" for n in range(1, 122)])),
                               display_name="Lec.3 fixture.pdf", mime_type="application/pdf", course_hint="NET")
    assert intake.classify(candidate.candidate_id).state == "AUTO_CONFIRMED"
    material = intake.process(candidate.candidate_id).material_id
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    request = {"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "Older",
               "notice_revision": "synthetic", "ranges": [
                   {"material_id": material, "source_version": 1, "unit": "PAGE", "start": 1, "end": 121},
               ]}
    exam, rev = drafts.save(request)
    for n in range(51):
        drafts.save({**request, "title": f"Later {n}"})
    key = bytes(range(32))
    gate = GateService(v2_db.writer(), lambda _: True, secret=Secret(key), shell_version="test",
                       exam_target=lambda writer, e: ExamDrafts(writer, intake.blobs).confirmation_target(e))
    nonce = gate.begin("synthetic", "main", "CONFIRM_EXAM_SCOPE", exam, {"exam_id": exam, "material_ids": [material]})
    sig = base64.urlsafe_b64encode(mac.compute(key, nonce, str(gate.view(nonce, "main")["request_hash"])))
    assert gate.confirm(nonce, "main", sig.decode().rstrip("="))["status"] == "COMMITTED"
    sessions = SessionStore()
    app = create_app(sessions, port=49154, allowed_origins=(ORIGIN,), library=LibraryApi(
        v2_db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes,
    ))
    c = TestClient(app, base_url=URL, headers={"Origin": ORIGIN})
    c.headers["X-Syllva-CSRF"] = c.post("/api/session", json={"bootstrap": sessions.issue_bootstrap("main")}).json()["csrf"]
    index = "/api/study/notes-index"
    first = c.get(index).json()
    assert len(first["exams"]) == 50 and not any(e["exam_id"] == exam for e in first["exams"])
    older = c.get(index, params={"before": first["next_before"]}).json()
    assert len(older["exams"]) == 2 and older["exams"][-1]["exam_id"] == exam and older["next_before"] is None
    assert c.get(index, params={"before": "NaN"}).status_code == 400
    path = "/api/study/notes/" + exam
    assert c.get(path, params={"offset": -1}).status_code == 400
    top = c.get(path).json()
    assert len(top["locators"]) == 120 and top["locators_truncated"]
    later = c.get(path, params={"offset": 120}).json()
    assert later["locator_offset"] == 120 and not later["locators_truncated"]
    [citation] = later["locators"]
    assert citation["start"] == citation["end"] == 121
    edit = {"scope_revision": rev, "section": 1, "expected_revision": 0, "title": "Final page",
            "body": "This is sourced from the last page.", "change_reason": "Initial note", "citation": citation}
    preview = c.post(path + "/preview", json=edit)
    assert preview.status_code == 200
    assert c.post(path + "/save", json={**edit, "preview_token": preview.json()["preview_token"]}).status_code == 201
    assert c.get(path).json()["sections"][0]["citation"] == citation


def test_notes_webview_preview_save() -> None:
    root = Path(__file__).resolve().parents[3]
    node = shutil.which("node")
    harness = root / "tests/ui/consolidated_notes.cjs"
    if node is None or not (harness.parent / "node_modules/jsdom").is_dir():
        if os.environ.get("CI"):
            pytest.fail("notes WebView test requires Node and npm ci")
        pytest.skip("node + jsdom not installed")
    subprocess.run([node, str(harness), str(root / "src/syllva/ui/static")], check=True, timeout=10)
