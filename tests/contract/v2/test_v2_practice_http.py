"""Synthetic split-lecture exam practice through real local HTTP and native proof."""

from __future__ import annotations

import base64
import json
import sqlite3

import pytest
from starlette.testclient import TestClient
from test_v2_study_coverage import study  # noqa: F401 - pytest fixture import

from syllva.core.secret import Secret
from syllva.gate import mac
from syllva.gate.service import GateService
from syllva.study import practice_store
from syllva.study.exam_drafts import ExamDrafts
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract
ORIGIN, URL = "syllva://localhost", "http://127.0.0.1:49154"


def test_local_attempt_has_no_spoilers_and_survives_stale_scope(study, v2_db, monkeypatch):  # noqa: F811 - fixture injection
    intake, coverage, _, chapter, other = study
    coverage.record("NET-S01", chapter, 1, "PAGE", 1, 2)
    coverage.record("NET-S02", chapter, 1, "PAGE", 3, 3)
    coverage.record("NET-S02", other, 1, "PAGE", 1, 1)
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    body = {"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "중간고사",
            "notice_revision": "공지 1차", "ranges": [
                {"material_id": chapter, "source_version": 1, "unit": "PAGE", "start": 2, "end": 3}
            ]}
    exam, revision = drafts.save(body)
    sessions = SessionStore()

    def make_app():
        library = LibraryApi(v2_db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
        return create_app(sessions, port=49154, allowed_origins=(ORIGIN,), library=library)

    def login(app, label):
        client = TestClient(app, base_url=URL, headers={"Origin": ORIGIN})
        client.headers["X-Syllva-CSRF"] = client.post("/api/session", json={
            "bootstrap": sessions.issue_bootstrap(label)
        }).json()["csrf"]
        return client

    app = make_app()
    main = login(app, "main")
    path = "/api/study/practice/" + exam
    assert TestClient(app, base_url=URL).get(path).status_code == 401
    assert main.get(path).json()["current"] is False  # a lecture or saved exam draft does not authorize practice
    proof_key = bytes(range(32))
    gate = GateService(v2_db.writer(), lambda _: True, secret=Secret(proof_key), shell_version="test",
                       exam_target=lambda writer, key: ExamDrafts(writer, intake.blobs).confirmation_target(key))
    n = gate.begin("synthetic", "main", "CONFIRM_EXAM_SCOPE", exam, {"exam_id": exam, "material_ids": [chapter]})
    sig = base64.urlsafe_b64encode(mac.compute(proof_key, n, str(gate.view(n, "main")["request_hash"]))).decode().rstrip("=")
    assert gate.confirm(n, "main", sig)["status"] == "COMMITTED"
    overview = main.get(path).json()
    assert overview["current"] is True and not overview["authored"]
    assert {(x["material_id"], x["start"], x["part"]) for x in overview["locators"]} == {(chapter, 2, 1), (chapter, 3, 1)}
    assert "Chapter 2 opening" not in main.get(path).text
    selected = overview["locators"][0]
    question = {"revision": revision, "question": "Where does the explanation begin?", "choices": ["A", "B"],
                "correct_choice": 1, "explanation": "Private authored explanation", "locator": selected}
    assert main.post(path + "/author", json=question, headers={"X-Syllva-CSRF": "wrong"}).status_code == 403
    assert main.post(path + "/author", json={**question, "locator": {**selected, "part": 2}}).status_code == 409
    assert main.post(path + "/author", json={**question, "locator": {**selected, "material_id": other}}).status_code == 409
    for field, value in (("question", "\ud800"), ("choices", ["\ud800", "B"]), ("explanation", "\ud800")):
        malformed = json.dumps({**question, field: value}, ensure_ascii=True)
        rejected = main.post(path + "/author", content=malformed, headers={"Content-Type": "application/json"})
        assert rejected.status_code == 409 and rejected.json() == {"error": "PRACTICE_REFUSED"}
        assert not main.get(path).json()["authored"]
    assert main.post(path + "/author", json=question).status_code == 201
    assert main.post(path + "/author", json=question).status_code == 409  # sealed set
    # A deterministic wall clock suffices to prove the store disambiguates event order.
    monkeypatch.setattr(practice_store, "_stamp", lambda: "2026-12-10T10:00:00.000000+00:00")
    assert main.get(path).json()["pending"] is None
    attempt = main.post(path + "/start", json={"revision": revision, "retry_of": None})
    assert attempt.status_code == 201 and attempt.headers["cache-control"] == "no-store"
    data = attempt.json()
    assert set(data) == {"attempt_id", "prompt"}
    assert data["prompt"] == {"question_id": "Q1", "text": question["question"], "choices": question["choices"]}
    assert "Private authored" not in attempt.text and "Chapter 2 opening" not in attempt.text
    path1 = path + "/attempts/" + data["attempt_id"]
    assert main.get(path1).status_code == 409
    db = v2_db.connection
    before = db.total_changes
    assert main.get(path).json()["pending"] == data
    assert db.total_changes == before
    assert main.post(path + "/start", json={"revision": revision, "retry_of": None}).json() == data
    assert db.total_changes == before
    other_window = login(app, "notes")
    assert other_window.get(path).json()["pending"] is None
    assert other_window.get(path1).status_code == 409
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        db.execute("INSERT INTO practice_attempts (attempt_id,set_id,session_digest,window_digest,started_at) "
                   "SELECT NULL,set_id,session_digest,window_digest,started_at FROM practice_attempts")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
        db.execute("UPDATE practice_attempts SET selected_choice=0.25, submitted_at='synthetic', outcome='WRONG'")
    with pytest.raises(sqlite3.IntegrityError, match="PRACTICE_ATTEMPT_IMMUTABLE"):
        db.execute("DELETE FROM practice_attempts")
    assert other_window.post(path1 + "/submit", json={"selected_choice": 0}).status_code == 409
    assert main.post(path1 + "/submit", json={"selected_choice": True}).status_code == 409
    first = main.post(path1 + "/submit", json={"selected_choice": 0})
    assert first.status_code == 200
    assert first.json()["outcome"] == "WRONG"
    assert first.json()["feedback"] == {"correct_choice": 1, "explanation": "Private authored explanation",
                                         "locator": selected, "evidence": "Chapter 2 opening"}
    assert main.post(path1 + "/submit", json={"selected_choice": 1}).status_code == 409
    assert main.get(path).json()["pending"] is None
    assert other_window.get(path).json()["attempts"] == []
    assert other_window.get(path1).status_code == 409
    assert other_window.post(path + "/start", json={"revision": revision, "retry_of": data["attempt_id"]}).status_code == 409

    lost = main.post(path + "/start", json={"revision": revision, "retry_of": None}).json()
    lost_path = path + "/attempts/" + lost["attempt_id"]
    count = db.execute("SELECT count(*) FROM practice_attempts").fetchone()[0]
    reloaded = login(make_app(), "main")
    assert reloaded.get(path).json()["pending"] is None
    assert reloaded.post(lost_path + "/submit", json={"selected_choice": 0}).status_code == 409
    assert reloaded.get(path1).json() == first.json()  # application session rotation preserves submitted effort
    retry = reloaded.post(path + "/start", json={"revision": revision, "retry_of": data["attempt_id"]}).json()
    assert retry["attempt_id"] not in {data["attempt_id"], lost["attempt_id"]} and retry["prompt"] == data["prompt"]
    assert db.execute("SELECT count(*) FROM practice_attempts").fetchone()[0] == count
    assert db.execute("SELECT count(*) FROM practice_attempts WHERE attempt_id=?", (lost["attempt_id"],)).fetchone()[0] == 0
    assert reloaded.get(path).json()["pending"] == retry
    assert reloaded.post(path + "/start", json={"revision": revision, "retry_of": None}).status_code == 409
    path2 = path + "/attempts/" + retry["attempt_id"]
    silence = reloaded.post(path2 + "/submit", json={"selected_choice": None}).json()
    assert silence["outcome"] == "UNANSWERED" and silence["retry_of"] == data["attempt_id"]
    assert silence["feedback"]["evidence"] is None
    assert reloaded.get(path1).json()["outcome"] == "WRONG"
    # ISO UTC timestamps remain monotonic despite a tied clock.
    assert [x["outcome"] for x in reloaded.get(path).json()["attempts"]] == ["UNANSWERED", "WRONG"]
    assert db.execute("SELECT COUNT(DISTINCT submitted_at) FROM practice_attempts").fetchone()[0] == 2

    # Direct synthetic fixture intentionally dissociates insertion order from
    # submission order (simulates a legacy/raced enrollment). It must follow the latter.
    db.execute("INSERT INTO practice_attempts "
               "(attempt_id,set_id,session_digest,window_digest,started_at,submitted_at,selected_choice,outcome) "
               "SELECT ?,set_id,session_digest,window_digest,?, ?,0,'WRONG' FROM practice_attempts WHERE attempt_id=?",
               ("1" * 32, "2026-12-01T10:00:00.000000+00:00", "2026-12-02T10:00:00.000000+00:00", data["attempt_id"]))
    assert [x["attempt_id"] for x in reloaded.get(path).json()["attempts"]] == [
        retry["attempt_id"], data["attempt_id"], "1" * 32,
    ]
    # An old request already passed HTTP admission. Rotate to a new authenticated
    # session and create a newer pending attempt just before the old worker starts.
    original_start = practice_store.PracticeStore.start
    newest = {}
    with monkeypatch.context() as patch:
        def late_start(store, exam_id, old_session, window, attempt_body, *, session_alive, session_lease):
            new_session = sessions.exchange(sessions.issue_bootstrap(window))
            assert new_session is not None
            newest.update(original_start(store, exam_id, new_session.session_id, window, attempt_body,
                                         session_alive=session_alive, session_lease=session_lease))
            return original_start(store, exam_id, old_session, window, attempt_body, session_alive=session_alive,
                                  session_lease=session_lease)

        patch.setattr(practice_store.PracticeStore, "start", late_start)
        late = reloaded.post(path + "/start", json={"revision": revision, "retry_of": None})
        assert late.status_code == 409 and late.json() == {"error": "PRACTICE_REFUSED"}
    assert db.execute("SELECT count(*) FROM practice_attempts WHERE attempt_id=? AND submitted_at IS NULL",
                      (newest["attempt_id"],)).fetchone()[0] == 1
    reloaded = login(make_app(), "main")
    stale_pending = reloaded.post(path + "/start", json={"revision": revision, "retry_of": None}).json()
    assert stale_pending["attempt_id"]

    # Revoke during expensive proof validation, after the entry liveness check.
    # The final write lease must prevent a grade or feedback from this request.
    original_current = practice_store.PracticeStore._current
    with monkeypatch.context() as patch:
        def revoke_during_proof(store, exam_id, chosen_revision):
            scope = original_current(store, exam_id, chosen_revision)
            assert sessions.end_window("main")
            return scope

        patch.setattr(practice_store.PracticeStore, "_current", revoke_during_proof)
        stopped = reloaded.post(path + "/attempts/" + stale_pending["attempt_id"] + "/submit",
                                 json={"selected_choice": 0})
        assert stopped.status_code == 409 and stopped.json() == {"error": "PRACTICE_REFUSED"}
    assert db.execute("SELECT submitted_at, outcome FROM practice_attempts WHERE attempt_id=?",
                      (stale_pending["attempt_id"],)).fetchone()[:] == (None, None)
    reloaded = login(make_app(), "main")

    drafts.save({**body, "exam_id": exam, "expected_revision": revision, "notice_revision": "공지 2차"})
    assert reloaded.post(path + "/start", json={"revision": revision, "retry_of": data["attempt_id"]}).status_code == 409
    old = reloaded.get(path1).json()
    assert old["outcome"] == "WRONG" and old["feedback"] is None
    latest = reloaded.get(path).json()
    assert not latest["current"] and not latest["authored"] and not latest["locators"]
    assert latest["pending"] is None
    assert reloaded.post(path + "/attempts/" + stale_pending["attempt_id"] + "/submit",
                         json={"selected_choice": 0}).status_code == 409
    assert {x["outcome"] for x in latest["attempts"]} == {"WRONG", "UNANSWERED"}


@pytest.mark.parametrize("scenario", ["acknowledged", "lose-draft-response"])
def test_practice_desktop_flow_omits_answers_and_fences_delayed_feedback(scenario: str) -> None:
    import os
    import shutil
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    node = shutil.which("node")
    harness = root / "tests/ui/practice_harness.cjs"
    if node is None or not (harness.parent / "node_modules/jsdom").is_dir():
        if os.environ.get("CI"):
            pytest.fail("practice desktop regression requires node and jsdom")
        pytest.skip("node and jsdom not installed")
    subprocess.run([node, str(harness), str(root / "src/syllva/ui/static"), scenario], check=True, timeout=10)
