"""Synthetic split-lecture exam practice through real local HTTP and native proof."""

from __future__ import annotations

import base64
import json

import pytest
from starlette.testclient import TestClient
from test_v2_study_coverage import study  # noqa: F401 - pytest fixture import

from syllva.core.secret import Secret
from syllva.gate import mac
from syllva.gate.service import GateService
from syllva.study.exam_drafts import ExamDrafts
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract
ORIGIN, URL = "syllva://localhost", "http://127.0.0.1:49154"


def test_local_attempt_has_no_spoilers_and_survives_stale_scope(study, v2_db):  # noqa: F811 - fixture injection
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
    attempt = main.post(path + "/start", json={"revision": revision, "retry_of": None})
    assert attempt.status_code == 201 and attempt.headers["cache-control"] == "no-store"
    data = attempt.json()
    assert set(data) == {"attempt_id", "prompt"}
    assert data["prompt"] == {"question_id": "Q1", "text": question["question"], "choices": question["choices"]}
    assert "Private authored" not in attempt.text and "Chapter 2 opening" not in attempt.text
    path1 = path + "/attempts/" + data["attempt_id"]
    assert main.get(path1).status_code == 409
    other_window = login(app, "notes")
    assert other_window.post(path1 + "/submit", json={"selected_choice": 0}).status_code == 409
    assert main.post(path1 + "/submit", json={"selected_choice": True}).status_code == 409
    first = main.post(path1 + "/submit", json={"selected_choice": 0})
    assert first.status_code == 200
    assert first.json()["outcome"] == "WRONG"
    assert first.json()["feedback"] == {"correct_choice": 1, "explanation": "Private authored explanation",
                                         "locator": selected, "evidence": "Chapter 2 opening"}
    assert main.post(path1 + "/submit", json={"selected_choice": 1}).status_code == 409

    reloaded = login(make_app(), "main")
    assert reloaded.get(path1).json() == first.json()  # application session rotation preserves submitted effort
    retry = reloaded.post(path + "/start", json={"revision": revision, "retry_of": data["attempt_id"]}).json()
    assert retry["attempt_id"] != data["attempt_id"] and retry["prompt"] == data["prompt"]
    path2 = path + "/attempts/" + retry["attempt_id"]
    silence = reloaded.post(path2 + "/submit", json={"selected_choice": None}).json()
    assert silence["outcome"] == "UNANSWERED" and silence["retry_of"] == data["attempt_id"]
    assert silence["feedback"]["evidence"] is None
    assert reloaded.get(path1).json()["outcome"] == "WRONG"

    drafts.save({**body, "exam_id": exam, "expected_revision": revision, "notice_revision": "공지 2차"})
    assert reloaded.post(path + "/start", json={"revision": revision, "retry_of": data["attempt_id"]}).status_code == 409
    old = reloaded.get(path1).json()
    assert old["outcome"] == "WRONG" and old["feedback"] is None
    latest = reloaded.get(path).json()
    assert not latest["current"] and not latest["authored"] and not latest["locators"]
    assert {x["outcome"] for x in latest["attempts"]} == {"WRONG", "UNANSWERED"}


def test_practice_desktop_flow_omits_answers_and_fences_delayed_feedback() -> None:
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
    subprocess.run([node, str(harness), str(root / "src/syllva/ui/static")], check=True, timeout=10)
