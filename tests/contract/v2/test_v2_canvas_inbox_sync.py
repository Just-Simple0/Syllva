"""Account-wide reconnect inbox: durable completion, scopes and authenticated DTO."""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from support.keychain import MemoryKeychain
from syllva.canvas import sync as sync_module
from syllva.canvas.credential import CanvasCredentials, CanvasToken
from syllva.canvas.http import CanvasCheckError, CanvasResponse
from syllva.canvas.sync import CanvasSync
from syllva.state.v2.database import Database
from syllva.ui.canvas import CanvasApi
from syllva.ui.http import create_app
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract
ORIGIN = "https://canvas.example.edu"
APP = "syllva://localhost"
BASE = "http://127.0.0.1:49152"
STAMP = "2026-11-01T20:00:00Z"


def item(i: int, count: int, *, state: str = "read", stamp: str = STAMP) -> dict:
    return {"id": i, "workflow_state": state, "message_count": count, "last_message_at": stamp,
            "last_message": "DO_NOT_RETAIN_PREVIEW", "subject": "DO_NOT_RETAIN_SUBJECT",
            "participants": [{"name": "DO_NOT_RETAIN_PARTICIPANT"}]}


class InboxStub:
    def __init__(self):
        self.pages = {1: [item(10, 1)], 2: [item(20, 2)]}
        self.calls = []
        self.fail = False
        self.on_second = None

    @contextmanager
    def open(self, origin, token):
        assert origin == ORIGIN and token in {"7~fixture_a", "7~fixture_b"}
        yield self.fetch

    def fetch(self, url, deadline):
        p = urlsplit(url)
        assert p.path == "/api/v1/conversations"
        query = parse_qs(p.query)
        assert query.keys() <= {"per_page", "page"}
        page = int(query.get("page", ["1"])[0])
        self.calls.append(page)
        if page == 2 and self.fail:
            raise CanvasCheckError("PROVIDER_UNAVAILABLE")
        if page == 2 and self.on_second:
            self.on_second()
        if page == 1:
            headers = {"Link": f'<{ORIGIN}{p.path}?per_page={query["per_page"][0]}&page=2>; rel="next"'}
        else:
            headers = {}
        return CanvasResponse(200, headers, json.dumps(self.pages[page]).encode())


@pytest.fixture
def env(v2_db: Database):
    keychain = MemoryKeychain()
    credentials = CanvasCredentials(v2_db.writer(), keychain=lambda: keychain,
                                    verify=lambda *_: {"user_id": "42", "display_name": "Fixture"})
    credentials.connect(ORIGIN, CanvasToken("7~fixture_a"))
    provider = InboxStub()
    moments = iter(f"2026-12-10T00:{i:02d}:00+00:00" for i in range(1, 12))
    sync = CanvasSync(v2_db.writer(), credentials, verify=lambda *_: {"user_id": "42"},
                      open_inbox=provider.open, now=lambda: next(moments))
    return sync, provider, credentials


def test_account_inbox_without_linked_courses_preserves_baseline_on_partial_and_retries(env, v2_db):
    sync, stub, credentials = env
    assert sync.due_for_auto()
    assert sync.status()["inbox"]["state"] == "NOT_CHECKED"

    # Use the real local session boundary; no external transport is involved.
    store = SessionStore()
    app = create_app(store, port=49152, allowed_origins=(APP,), canvas=CanvasApi(credentials, None, sync))
    http = TestClient(app, base_url=BASE)
    assert http.get("/api/canvas/status").status_code == 401
    csrf = http.post("/api/session", json={"bootstrap": store.issue_bootstrap("main")},
                     headers={"Origin": APP}).json()["csrf"]
    assert http.post("/api/canvas/sync", headers={"Origin": APP, "X-Syllva-CSRF": csrf}).status_code == 202
    sync.wait(5)
    first = http.get("/api/canvas/status").json()["inbox"]
    assert first["state"] == "COMPLETE" and first["last_complete"]["since"] is None
    assert first["last_complete"]["changed_threads"] == 0

    # A phone-read new thread and a muted page-2 thread with an unchanged clock
    # both matter; changing only a row's read state is not new activity.
    stub.pages[1] = [item(10, 1, state="unread"), item(30, 1, state="read")]
    stub.pages[2] = [{**item(20, 3), "subscribed": False}]
    stub.fail = True
    old = v2_db.writer().query_one("SELECT snapshot_json FROM canvas_inbox_baselines")[0]
    sync.run()
    partial = sync.status()["inbox"]
    assert partial["state"] == "INCOMPLETE" and partial["last_complete"] == first["last_complete"]
    assert v2_db.writer().query_one("SELECT snapshot_json FROM canvas_inbox_baselines")[0] == old

    stub.fail = False
    assert sync.run() == []
    changed = sync.status()["inbox"]
    assert changed["last_complete"]["changed_threads"] == 2
    assert changed["last_complete"]["since"] == first["last_complete"]["through"]

    sync.run()
    quiet = sync.status()["inbox"]
    assert quiet["last_complete"]["changed_threads"] == 0
    assert quiet["previous_changes"] == changed["last_complete"]
    assert stub.calls == [1, 2] * 4
    material = repr(sync.status()) + str(v2_db.writer().query_one("SELECT snapshot_json FROM canvas_inbox_baselines")[0])
    assert "DO_NOT_RETAIN" not in material and "7~fixture" not in material


def test_inflight_rotation_never_publishes_old_generation_then_forget_purges(env, v2_db):
    sync, stub, credentials = env
    sync.run()
    assert sync.status()["inbox"]["state"] == "COMPLETE"
    stub.on_second = lambda: credentials.connect(ORIGIN, CanvasToken("7~fixture_b"))
    sync.run()
    assert sync.status()["inbox"]["state"] == "NOT_CHECKED"
    assert v2_db.writer().query("SELECT * FROM canvas_inbox_baselines") == []

    stub.on_second = None
    sync.run()
    assert sync.status()["inbox"]["last_complete"]["since"] is None
    credentials.forget()
    assert "inbox" not in sync.status() and not sync.due_for_auto()
    assert v2_db.writer().query("SELECT * FROM canvas_inbox_baselines") == []


def test_principal_mismatch_does_not_reach_inbox(env):
    sync, stub, _ = env
    sync._verify = lambda *_: {"user_id": "43"}
    sync.run()
    assert not stub.calls
    assert sync.status()["inbox"] == {"state": "INCOMPLETE", "last_complete": None, "previous_changes": None}


def test_restart_recovers_interrupted_scan_without_advancing(env, v2_db):
    sync, _, _ = env
    sync.run()
    first = sync.status()["inbox"]["last_complete"]
    profile = v2_db.writer().query_one(
        "SELECT profile_id, generation AS profile_generation, origin, user_id FROM canvas_profile")
    assert sync._inbox.starting(profile)
    assert sync.status()["inbox"]["state"] == "CHECKING"
    sync.recover()
    assert sync.status()["inbox"] == {"state": "INCOMPLETE", "last_complete": first, "previous_changes": None}


def _link_empty_course(sync, credentials, v2_db):
    v2_db.connection.execute(
        "INSERT INTO courses(course_key, name, code, semester, created_at) "
        "VALUES ('NET','Networks','NET','2026-2',?)", (STAMP,))
    credentials.link_course("1234", "NET", {"name": "Networks", "code": "NET", "term_name": "2026-2"})

    @contextmanager
    def open_course(origin, token):
        assert (origin, token) == (ORIGIN, "7~fixture_a")

        def empty(url, deadline):
            parsed = urlsplit(url)
            if parsed.path == "/api/v1/announcements":
                assert parse_qs(parsed.query)["context_codes[]"] == ["course_1234"]
            else:
                assert parsed.path in {"/api/v1/courses/1234/assignments", "/api/v1/courses/1234/modules"}
            # Confirm a second connection can see the barrier before provider I/O.
            with v2_db.reader() as reader:
                assert reader.fetch_one(
                    "SELECT status FROM canvas_collections ORDER BY id DESC LIMIT 1")[0] == "RUNNING"
            return CanvasResponse(200, {}, b"[]")

        yield empty

    sync._open_fetch = open_course


def test_inbox_storage_start_rolls_back_only_its_write(env, v2_db, monkeypatch):
    sync, stub, credentials = env
    _link_empty_course(sync, credentials, v2_db)
    writer = v2_db.writer()
    insert = writer.insert

    def fail_after_insert(owner, actor, table, values):
        row_id = insert(owner, actor, table, values)
        if table == "canvas_inbox_baselines":
            raise OSError("LOCAL_STORAGE_FAILURE_DETAIL")
        return row_id

    def fail_start_log(event, **fields):
        if event == "CANVAS_INBOX_START_FAILED":
            raise OSError("LOG_UNAVAILABLE")

    monkeypatch.setattr(writer, "insert", fail_after_insert)
    monkeypatch.setattr(sync_module, "log_event", fail_start_log)
    assert sync.start()
    sync.wait(5)
    status = sync.status()
    assert not status["running"] and status["courses"][0]["last"]["status"] == "COMPLETE", status
    assert not stub.calls
    assert writer.query("SELECT * FROM canvas_inbox_baselines") == []
    assert "LOCAL_STORAGE_FAILURE_DETAIL" not in repr(status)


def test_course_finalization_failure_closes_open_inbox_attempt(env, v2_db, monkeypatch):
    sync, stub, credentials = env
    sync.run()
    first = sync.status()["inbox"]["last_complete"]
    snapshot = v2_db.writer().query_one("SELECT snapshot_json FROM canvas_inbox_baselines")[0]
    _link_empty_course(sync, credentials, v2_db)
    writer = v2_db.writer()
    update = writer.update
    attempts = []

    def fail_course_finish(owner, actor, table, key, values):
        if table == "canvas_collections":
            attempts.append(values["status"])
            raise OSError("LOCAL_STORAGE_FAILURE_DETAIL")
        return update(owner, actor, table, key, values)

    monkeypatch.setattr(writer, "update", fail_course_finish)
    assert sync.start()
    sync.wait(5)
    status = sync.status()
    assert not status["running"] and attempts == ["COMPLETE", "FAILED"]
    assert status["inbox"] == {"state": "INCOMPLETE", "last_complete": first, "previous_changes": None}
    assert writer.query_one("SELECT snapshot_json FROM canvas_inbox_baselines")[0] == snapshot
    assert stub.calls == [1, 2]
    assert "LOCAL_STORAGE_FAILURE_DETAIL" not in repr(status)


@pytest.mark.parametrize("operation", ["scan", "close"])
def test_optional_inbox_log_failure_does_not_change_course_result(operation, env, v2_db, monkeypatch):
    sync, stub, credentials = env
    sync.run()
    first = sync.status()["inbox"]["last_complete"]
    _link_empty_course(sync, credentials, v2_db)
    attempts = []

    def fail_log(event, **fields):
        if event == f"CANVAS_INBOX_{operation.upper()}_FAILED":
            attempts.append(event)
            raise OSError("LOG_UNAVAILABLE")

    monkeypatch.setattr(sync_module, "log_event", fail_log)
    if operation == "scan":
        stub.fail = True
    else:
        def fail_close(_profile):
            raise OSError("LOCAL_STORAGE_FAILURE_DETAIL")

        monkeypatch.setattr(sync._inbox, "incomplete", fail_close)

    [course] = sync.run()
    assert course["status"] == "COMPLETE"
    assert attempts == [f"CANVAS_INBOX_{operation.upper()}_FAILED"]
    inbox = sync.status()["inbox"]
    if operation == "scan":
        assert inbox["state"] == "INCOMPLETE" and inbox["last_complete"] == first
    else:
        assert inbox["state"] == "COMPLETE" and inbox["last_complete"]["since"] == first["through"]


def test_busy_reconnect_retry_cannot_read_a_replacement_connection(env, v2_db, monkeypatch):
    sync, provider, credentials = env
    store = SessionStore()
    app = create_app(store, port=49152, allowed_origins=(APP,), canvas=CanvasApi(credentials, None, sync))
    with TestClient(app, base_url=BASE, headers={"Origin": APP}) as http:
        http.headers["X-Syllva-CSRF"] = http.post(
            "/api/session", json={"bootstrap": store.issue_bootstrap("main")},
        ).json()["csrf"]
        provider.fail = True
        sync.run(automatic=True)
        observed = http.get("/api/canvas/status").json()
        assert observed["inbox"]["state"] == "INCOMPLETE"
        auto = "/api/canvas/sync?automatic=1"
        with monkeypatch.context() as patch:
            patch.setattr(sync, "start", lambda **options: False)
            busy = http.post(auto)
            assert busy.status_code == 409 and busy.json() == {
                "error": "SYNC_RUNNING", "connection_generation": observed["connection_generation"],
            }
        stale = {"expected_generation": busy.json()["connection_generation"]}
        credentials.forget()
        credentials.connect(ORIGIN, CanvasToken("7~fixture_b"))
        successor = http.get("/api/canvas/status").json()["connection_generation"]
        assert successor != stale["expected_generation"]
        provider.calls.clear()
        provider.fail = False

        assert http.post("/api/canvas/sync", json=stale).status_code == 400
        assert http.post(auto, json={"expected_generation": "invalid"}).status_code == 400
        assert http.post(auto, json=stale).status_code == 202
        sync.wait(5)
        assert provider.calls == []
        assert not v2_db.writer().query("SELECT * FROM canvas_inbox_baselines")
        assert http.get("/api/canvas/status").json()["inbox"]["state"] == "NOT_CHECKED"

        assert http.post(auto, json={"expected_generation": successor}).status_code == 202
        sync.wait(5)
        assert provider.calls == [1, 2]
        assert http.get("/api/canvas/status").json()["inbox"]["state"] == "COMPLETE"


def test_inbox_only_retry_stays_scoped_after_manual_baseline(env, v2_db, monkeypatch):
    sync, provider, credentials = env
    _link_empty_course(sync, credentials, v2_db)
    provider.fail = True
    assert sync.run(automatic=True) == []  # no baseline, only Inbox attempted
    observed = sync.status()
    assert observed["inbox"]["state"] == "INCOMPLETE"
    assert observed["courses"][0]["auto_eligible"] is False
    generation = observed["connection_generation"]

    [manual] = sync.run()  # course finishes while Inbox is still incomplete
    assert manual["status"] == "COMPLETE"
    assert sync.status()["courses"][0]["auto_eligible"] is True
    assert sync.status()["inbox"]["state"] == "INCOMPLETE"
    provider.fail = False
    collections = len(v2_db.writer().query("SELECT id FROM canvas_collections"))
    provider.calls.clear()

    def unexpected_course_read(*args):
        pytest.fail("Inbox-only work must not open a course transport")

    monkeypatch.setattr(sync, "_open_fetch", unexpected_course_read)
    store = SessionStore()
    app = create_app(store, port=49152, allowed_origins=(APP,), canvas=CanvasApi(credentials, None, sync))
    with TestClient(app, base_url=BASE, headers={"Origin": APP}) as http:
        http.headers["X-Syllva-CSRF"] = http.post(
            "/api/session", json={"bootstrap": store.issue_bootstrap("main")},
        ).json()["csrf"]
        assert http.post("/api/canvas/sync?automatic=1", json={
            "expected_generation": generation, "inbox_only": True,
        }).status_code == 202
        sync.wait(5)
        assert provider.calls == [1, 2]
        assert http.get("/api/canvas/status").json()["inbox"]["state"] == "COMPLETE"
        # A replay after success must not touch even the Inbox.
        assert http.post("/api/canvas/sync?automatic=1", json={
            "expected_generation": generation, "inbox_only": True,
        }).status_code == 202
        sync.wait(5)
    assert provider.calls == [1, 2]
    assert len(v2_db.writer().query("SELECT id FROM canvas_collections")) == collections


def test_optional_inbox_retry_admission_does_not_abort_scoped_course_retry(env, v2_db, monkeypatch):
    sync, provider, credentials = env
    _link_empty_course(sync, credentials, v2_db)
    assert sync.run()[0]["status"] == "COMPLETE"
    normal_course = sync._open_fetch

    @contextmanager
    def bad_course(_origin, _token):
        yield lambda *args: CanvasResponse(200, {}, b"invalid")

    monkeypatch.setattr(sync, "_open_fetch", bad_course)
    provider.fail = True
    assert sync.run(automatic=True)[0]["status"] == "INCOMPLETE"
    observed = sync.status()
    assert observed["inbox"]["state"] == "INCOMPLETE"
    failed = observed["courses"][0]["last"]["attempt_id"]
    monkeypatch.setattr(sync, "_open_fetch", normal_course)

    def unreadable_inbox_admission(_profile, *, only_if_incomplete):
        assert only_if_incomplete
        raise OSError("OPTIONAL_INBOX_STORAGE_FAILURE")

    monkeypatch.setattr(sync._inbox, "starting", unreadable_inbox_admission)
    [result] = sync.run(automatic=True, expected_generation=observed["connection_generation"],
                        retry_attempt_ids=(failed,), retry_inbox=True)
    assert result["status"] == "COMPLETE"
    assert sync.status()["inbox"]["state"] == "INCOMPLETE"
