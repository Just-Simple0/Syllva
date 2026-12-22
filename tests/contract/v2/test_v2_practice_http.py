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
    draft_context = path + "/draft-context"
    request = {"revision": revision, "locator": selected}
    before_draft = v2_db.connection.total_changes
    assert main.post(draft_context, json=request, headers={"X-Syllva-CSRF": "wrong"}).status_code == 403
    assert main.post(draft_context, json={**request, "revision": revision + 1}).status_code == 409
    assert main.post(draft_context, json={**request, "locator": {**selected, "part": 2}}).status_code == 409
    assert main.post(draft_context, json={**request, "locator": {**selected, "material_id": other}}).status_code == 409
    packet = main.post(draft_context, json=request)
    assert packet.headers["cache-control"] == "no-store"
    packet_body = packet.json()
    basis = packet_body.pop("basis")
    assert packet_body == {"revision": revision, "locator": selected, "source_version": 1,
                           "excerpt": "Chapter 2 opening"}
    ai = {"question": "Draft question?", "choices": ["A", "B"], "correct_choice": 1, "explanation": "Review me"}
    preview_request = {**request, "draft": json.dumps(ai), "basis": basis}
    assert main.post(draft_context, json={**preview_request, "basis": "incorrect"}).status_code == 409
    assert main.post(draft_context, json={**preview_request, "draft": '{"question":0,"question":1}'}).status_code == 409
    assert main.post(draft_context, json=preview_request).json()["draft"] == {**ai, "locator": selected}
    for bad in (["A", "\ufeff", "B"], ["A", "\ufeffA", "B"]):
        invalid = {**ai, "choices": bad}
        assert main.post(draft_context, json={**preview_request, "draft": json.dumps(invalid)}).status_code == 409
    normalized = {**ai, "choices": [" \ufeffA ", "B"]}
    verified = main.post(draft_context, json={**preview_request, "draft": json.dumps(normalized)}).json()["draft"]
    assert verified == {**ai, "locator": selected}

    def compact(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    large = {**ai, "question": "Q" + "\t" * 1998 + "Q", "explanation": "E" + "\t" * 2998 + "E",
             "choices": ["A" + "x" * 498 + "A", "B" + "x" * 498 + "B", "C" + "x" * 498 + "C"]}
    to_limit = 12_000 - len(compact({**large, "locator": selected}))
    assert 0 < to_limit < 498
    for extra, expected in ((0, 200), (1, 409)):
        tabs = to_limit + extra
        last_choice = "C" + "\t" * tabs + "x" * (498 - tabs) + "C"
        sized = {**large, "choices": [*large["choices"][:2], last_choice]}
        raw = compact(sized)
        assert len(raw.encode("utf-8")) <= 12_000  # The paste itself is admissible in both cases.
        assert len(compact({**sized, "locator": selected})) == 12_000 + extra
        result = main.post(draft_context, json={**preview_request, "draft": raw})
        assert result.status_code == expected
        if expected == 200:
            assert result.json()["draft"] == {**sized, "locator": selected}
        else:
            assert result.json() == {"error": "PRACTICE_REFUSED"}
            assert main.post(path + "/author", json={**sized, **request, "draft_basis": basis}).status_code == 409
    assert main.post(path + "/author", json={**ai, **request, "draft_basis": "incorrect"}).status_code == 409
    assert v2_db.connection.total_changes == before_draft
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
    assert login(app, "notes").post(draft_context, json=preview_request).status_code == 409
    assert main.post(path + "/author", json={**question, "draft_basis": basis}).status_code == 201
    assert main.post(draft_context, json=request).status_code == 409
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


@pytest.mark.parametrize("scenario", ["acknowledged", "lose-draft-response", "revision-change", "mock", "mixed", "reviewed"])
def test_practice_desktop_flow_omits_answers_and_fences_delayed_feedback(scenario: str) -> None:
    import os
    import shutil
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    node = shutil.which("node")
    mock = scenario in {"mock", "mixed", "reviewed"}
    harness = root / "tests/ui" / ("mock_exam_harness.cjs" if mock else "practice_harness.cjs")
    if node is None or not (harness.parent / "node_modules/jsdom").is_dir():
        if os.environ.get("CI"):
            pytest.fail("practice desktop regression requires node and jsdom")
        pytest.skip("node and jsdom not installed")
    subprocess.run([node, str(harness), str(root / "src/syllva/ui/static"), scenario], check=True, timeout=10)


@pytest.fixture
def confirmed_mock(study, v2_db):  # noqa: F811 - fixture injection
    intake, coverage, _, chapter, other = study
    coverage.record("NET-S01", chapter, 1, "PAGE", 1, 2)
    coverage.record("NET-S02", chapter, 1, "PAGE", 3, 3)
    coverage.record("NET-S02", other, 1, "PAGE", 1, 1)
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    draft = {"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "Synthetic mock",
             "notice_revision": "First notice", "ranges": [
                 {"material_id": chapter, "source_version": 1, "unit": "PAGE", "start": 1, "end": 3},
             ]}
    exam, revision = drafts.save(draft)
    secret = bytes(range(32))
    gate = GateService(v2_db.writer(), lambda _: True, secret=Secret(secret), shell_version="test",
                       exam_target=lambda writer, key: ExamDrafts(writer, intake.blobs).confirmation_target(key))

    def confirm():
        nonce = gate.begin("synthetic", "main", "CONFIRM_EXAM_SCOPE", exam, {"exam_id": exam, "material_ids": [chapter]})
        signature = base64.urlsafe_b64encode(mac.compute(
            secret, nonce, str(gate.view(nonce, "main")["request_hash"]))).decode().rstrip("=")
        assert gate.confirm(nonce, "main", signature)["status"] == "COMMITTED"

    def fresh(label="main"):
        sessions = SessionStore()
        library = LibraryApi(v2_db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
        app = create_app(sessions, port=49154, allowed_origins=(ORIGIN,), library=library)
        client = TestClient(app, base_url=URL, headers={"Origin": ORIGIN})
        client.headers["X-Syllva-CSRF"] = client.post(
            "/api/session", json={"bootstrap": sessions.issue_bootstrap(label)}).json()["csrf"]
        return client

    confirm()
    return exam, revision, drafts, draft, confirm, fresh, other


@pytest.mark.parametrize("two_reviewed", [False, True], ids=["manual-and-reviewed", "two-reviewed"])
def test_mock_seal_checks_each_reviewed_basis_before_writing(confirmed_mock, v2_db, two_reviewed):
    exam, revision, drafts, draft, confirm, fresh, _ = confirmed_mock
    client = fresh()
    path = "/api/study/practice/" + exam
    first, second, _ = sorted(client.get(path).json()["locators"], key=lambda loc: loc["start"])
    author = path + "/author"

    def reviewed(loc):
        context = {"revision": revision, "locator": loc}
        basis = client.post(path + "/draft-context", json=context).json()["basis"]
        text = {"question": f"Page {loc['start']}?", "choices": ["A", "B"], "correct_choice": 1,
                "explanation": "Private explanation"}
        result = client.post(path + "/draft-context", json={**context, "basis": basis, "draft": json.dumps(text)})
        return {**result.json()["draft"], "draft_basis": basis}

    # Same session and locator, but the earlier revision's native confirmation is obsolete.
    old_second = reviewed(second)
    _, revision = drafts.save({**draft, "exam_id": exam, "expected_revision": revision, "notice_revision": "Revised"})
    confirm()
    before = v2_db.connection.total_changes
    q1 = reviewed(first) if two_reviewed else {
        "question": "Manual?", "choices": ["No", "Yes"], "correct_choice": 0,
        "explanation": "Private explanation", "locator": first,
    }
    q2 = {**reviewed(second), "question": "Human edit?"}
    assert old_second["draft_basis"] != q2["draft_basis"]
    body = {"revision": revision, "questions": [q1, q2]}
    for invalid in (
        {**body, "questions": [q1, old_second]},
        {**body, "questions": [q1, {**q2, "locator": first}]},
        {**body, "questions": [q1, {**q2, "basis": q2["draft_basis"]}]},
        {**body, "draft_basis": q2["draft_basis"]},
        {**body, "questions": [q2]},
        {**body, "questions": [q2] * 11},
        {**body, "questions": [q1, None]},
    ):
        assert client.post(author, json=invalid).status_code == 409
    for malformed in (None, False, [], {}, "", 1):
        bad = {**body, "questions": [q1, {**q2, "draft_basis": malformed}]}
        assert client.post(author, json=bad).status_code == 409
    duplicate = json.dumps(body).replace('"draft_basis":', '"draft_basis": null, "draft_basis":')
    assert client.post(author, content=duplicate, headers={"Content-Type": "application/json"}).status_code == 400
    assert fresh("secondary").post(author, json=body).status_code == 409
    assert v2_db.connection.total_changes == before
    assert v2_db.connection.execute("SELECT count(*) FROM practice_sets").fetchone()[0] == 0
    assert client.post(author, json=body).status_code == 201
    assert client.post(author, json=body).status_code == 409
    stored = v2_db.connection.execute("SELECT question_json FROM practice_sets").fetchone()[0]
    assert json.loads(stored) == [{k: v for k, v in q.items() if k != "draft_basis"} for q in (q1, q2)]
    start = client.post(path + "/start", json={"revision": revision, "retry_of": None}).json()
    assert set(start) == {"attempt_id", "prompts"}
    assert start["prompts"] == [
        {"question_id": f"Q{i}", "text": q["question"], "choices": q["choices"]}
        for i, q in enumerate((q1, q2), 1)
    ]
    assert client.get(path).json()["pending"] == start


def test_mock_exam_grades_three_questions_and_fences_stale_feedback(confirmed_mock, v2_db, monkeypatch):
    exam, revision, drafts, draft, confirm, fresh, other = confirmed_mock
    main = fresh()
    path = "/api/study/practice/" + exam
    locators = sorted(main.get(path).json()["locators"], key=lambda loc: loc["start"])
    questions = [{"question": f"Prompt {i}", "choices": ["A", "B"], "correct_choice": 1,
                  "explanation": f"Private explanation {i}", "locator": loc}
                 for i, loc in enumerate(locators, 1)]
    assert len(questions) == 3
    denied = {**questions[-1], "locator": {**questions[-1]["locator"], "material_id": other}}
    assert main.post(path + "/author", json={"revision": revision, "questions": [*questions[:-1], denied]}).status_code == 409
    assert main.post(path + "/author", json={"revision": revision, "questions": questions}).status_code == 201
    payload = {"revision": revision, "retry_of": None}
    started = main.post(path + "/start", json=payload)
    assert started.status_code == 201
    warm = started.json()
    assert set(warm) == {"attempt_id", "prompts"}
    assert [q["question_id"] for q in warm["prompts"]] == ["Q1", "Q2", "Q3"]
    assert all(set(q) == {"question_id", "text", "choices"} for q in warm["prompts"])
    assert "Private explanation" not in started.text and "Chapter 2 opening" not in started.text
    assert main.get(path).json()["pending"] == warm
    row = path + "/attempts/" + warm["attempt_id"]
    assert main.get(row).status_code == 409
    choices = {"Q1": 1, "Q2": 0, "Q3": None}
    for invalid in ({"Q1": True}, {"Q5": 1}, {"Q2": 2}):
        assert main.post(row + "/submit", json={"choices": invalid}).status_code == 409
    assert fresh("secondary").post(row + "/submit", json={"choices": choices}).status_code == 409
    assert v2_db.connection.execute("SELECT count(*) FROM practice_question_results").fetchone()[0] == 0
    # A failure after writing the header must not leave a submitted mock
    # without its per-question results or make the retry slot disappear.
    writer = v2_db.writer()
    insert = writer.insert

    def fail_result_insert(owner, actor, table, values):
        if table == "practice_question_results":
            raise sqlite3.IntegrityError("SYNTHETIC_RESULT_FAILURE")
        return insert(owner, actor, table, values)

    with monkeypatch.context() as patch:
        patch.setattr(writer, "insert", fail_result_insert)
        with pytest.raises(sqlite3.IntegrityError, match="SYNTHETIC_RESULT_FAILURE"):
            main.post(row + "/submit", json={"choices": choices})
    assert main.get(row).status_code == 409
    assert main.get(path).json()["pending"] == warm

    sent = main.post(row + "/submit", json={"choices": choices})
    assert sent.status_code == 200, sent.text
    result = sent.json()
    assert result["score"] == {"correct": 1, "total": 3}
    assert [answer["outcome"] for answer in result["results"]] == ["CORRECT", "WRONG", "UNANSWERED"]
    assert [note["evidence"] for note in result["feedback"]] == [None, "Chapter 2 opening", None]
    assert result["feedback"][1]["question"] == "Prompt 2"
    assert main.post(row + "/submit", json={"choices": {}}).status_code == 409
    with pytest.raises(sqlite3.IntegrityError, match="PRACTICE_ATTEMPT_IMMUTABLE"):
        v2_db.connection.execute("UPDATE practice_question_results SET results_json='[]'")
    reread = fresh()
    assert reread.get(row).json() == result
    assert reread.get(path).json()["attempts"][0]["score"] == result["score"]
    retry = reread.post(path + "/start", json={**payload, "retry_of": warm["attempt_id"]}).json()
    assert retry["attempt_id"] != warm["attempt_id"] and retry["prompts"] == warm["prompts"]
    drafts.save({**draft, "exam_id": exam, "expected_revision": revision, "notice_revision": "New notice"})
    assert reread.post(path + "/attempts/" + retry["attempt_id"] + "/submit", json={"choices": choices}).status_code == 409
    stale = reread.get(row).json()
    assert stale["feedback"] is None and stale["results"] == result["results"] and stale["score"] == result["score"]
    confirm()  # The new, synthetically confirmed scope must not promote an old result's explanations.
    changed = reread.get(path).json()
    assert changed["current"] and changed["revision"] == revision + 1
    assert reread.get(row).json() == stale
