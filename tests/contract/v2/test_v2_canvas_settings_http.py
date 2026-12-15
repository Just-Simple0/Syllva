"""R3-1: Canvas settings over the real HTTP boundary (spec §10.3; R3 plan §6.1, I9).

The token goes in once and never comes back out: not in any response body or
header, not in the log, not in the database. Errors are fixed codes. The token
body is bounded to 4 KiB by the boundary itself.
"""

from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import NOW
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from support.keychain import MemoryKeychain
from syllva.canvas.credential import CanvasCredentials
from syllva.canvas.http import CanvasCheckError, CanvasResponse
from syllva.canvas.sync import CanvasSync
from syllva.core import logging as core_logging
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.state.v2.database import Database
from syllva.ui.canvas import CanvasApi
from syllva.ui.http import create_app
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract

PORT, APP = 49152, "syllva://localhost"
ORIGIN = "https://canvas.example.edu"
TOKEN = "7~SECRETtokenVALUE0123456789abcdefABCDEF"
COURSES = [{"course_id": "1234", "name": "Networks", "code": "CS101", "term_id": "9", "term_name": "2026-2"},
           {"course_id": "5678", "name": "Algorithms", "code": "CS202", "term_id": "9", "term_name": "2026-2"}]


class FakeClient:
    def __init__(self) -> None:
        self.seen_tokens: list[str] = []

    def verify(self, origin: str, token: str) -> dict[str, str]:
        if token != TOKEN:
            raise CanvasCheckError("INVALID_CREDENTIAL")
        return {"user_id": "42", "display_name": "Kim"}

    def discover(self, origin: str, token: str, profile_id: str) -> dict[str, object]:
        self.seen_tokens.append(token)
        return {"terms": [], "courses": COURSES}

    def reread(self, origin: str, token: str, course_ids) -> list[dict[str, str]]:  # type: ignore[no-untyped-def]
        found = [c for c in COURSES if c["course_id"] in list(course_ids)]
        if not found:
            raise CanvasCheckError("NOT_FOUND")
        return found


@pytest.fixture
def ui(v2_db: Database, tmp_path: Path):  # type: ignore[no-untyped-def]
    v2_db.connection.execute(
        "INSERT INTO courses(course_key, name, code, semester, created_at) VALUES ('NET', '네트워크', 'NET', '2026-2', ?)", (NOW,))
    keychain, client = MemoryKeychain(), FakeClient()
    credentials = CanvasCredentials(v2_db.writer(), keychain=lambda: keychain, verify=client.verify)
    @contextmanager
    def open_fetch(origin, token):
        def fetch(url, deadline):
            items = [{"id": 91, "name": "Synthetic assignment", "due_at": "2026-12-20T09:00:00Z",
                      "updated_at": "2026-12-17T09:00:00Z"}] if "/courses/1234/assignments?" in url else []
            return CanvasResponse(200, {}, json.dumps(items).encode())
        yield fetch
    sync = CanvasSync(v2_db.writer(), credentials, verify=client.verify, open_fetch=open_fetch)
    store = SessionStore()
    app = create_app(store, port=PORT, allowed_origins=(APP,), canvas=CanvasApi(credentials, client, sync))
    http = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    csrf = http.post("/api/session", json={"bootstrap": store.issue_bootstrap("main")}, headers={"Origin": APP}).json()["csrf"]
    http.headers.update({"Origin": APP, "X-Syllva-CSRF": csrf})
    core_logging.configure(tmp_path / "logs")
    yield http, keychain, client, v2_db, tmp_path / "logs"
    core_logging.configure(None)


def _no_token_anywhere(responses, db: Database, logs: Path) -> None:  # type: ignore[no-untyped-def]
    for response in responses:
        assert TOKEN not in response.text and all(TOKEN not in v for v in response.headers.values())
    assert TOKEN not in "\n".join(db.connection.iterdump())
    assert all(TOKEN not in p.read_text() for p in logs.glob("*"))


def test_connect_show_link_and_forget_without_the_token_ever_coming_back(ui) -> None:  # type: ignore[no-untyped-def]
    http, keychain, client, db, logs = ui
    seen = [http.get("/api/settings/canvas")]
    assert seen[0].json() == {"connected": False}
    seen.append(http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN}))
    assert seen[-1].status_code == 200 and seen[-1].json()["connected"] is True
    assert list(keychain.entries.values()) == [TOKEN]
    seen.append(http.get("/api/settings/canvas"))
    assert set(seen[-1].json()) == {"connected", "needs_token", "profile_id", "origin", "display_name", "token_set_at",
                                     "file_hosts", "courses"}
    seen.append(http.get("/api/canvas/courses"))
    assert [c["canvas_course_id"] for c in seen[-1].json()["courses"]] == ["1234", "5678"] and client.seen_tokens == [TOKEN]
    seen.append(http.put("/api/canvas/courses/1234", json={"course_key": "NET"}))
    assert seen[-1].json()["courses"] == [{"canvas_course_id": "1234", "name": "Networks", "code": "CS101",
                                           "term_name": "2026-2", "course_key": "NET"}]
    seen.append(http.get("/api/canvas/courses"))
    assert seen[-1].json()["courses"][0]["linked_course_key"] == "NET"
    seen.append(http.put("/api/settings/canvas/file-hosts", json={"hosts": ["files.example-cdn.com"]}))
    assert seen[-1].json() == {"file_hosts": ["files.example-cdn.com"]}
    seen.append(http.delete("/api/settings/canvas"))
    assert seen[-1].json() == {"ok": True} and keychain.entries == {}
    _no_token_anywhere(seen, db, logs)


def test_errors_are_fixed_codes_without_the_token(ui) -> None:  # type: ignore[no-untyped-def]
    http, keychain, _, db, logs = ui
    seen = [http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN + "x"})]
    assert (seen[0].status_code, seen[0].json()) == (409, {"error": "INVALID_CREDENTIAL"})
    seen.append(http.put("/api/settings/canvas/token", json={"origin": "http://canvas.example.edu", "token": TOKEN}))
    assert seen[-1].json() == {"error": "DESTINATION_NOT_ALLOWED"}
    seen.append(http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN + " \n"}))
    assert (seen[-1].status_code, seen[-1].json()) == (400, {"error": "TOKEN_INVALID"})
    keychain.fail_set = True
    seen.append(http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN}))
    assert seen[-1].json() == {"error": "KEYCHAIN_WRITE_FAILED"}
    seen.append(http.get("/api/canvas/courses"))
    assert seen[-1].json() == {"error": "TOKEN_NOT_SET"}
    _no_token_anywhere(seen, db, logs)


def test_the_token_body_is_bounded_by_the_boundary(ui) -> None:  # type: ignore[no-untyped-def]
    http, keychain, *_ = ui
    big = http.put("/api/settings/canvas/token", content=b'{"origin":"' + b"a" * 5000 + b'","token":"x"}',
                   headers={"Content-Type": "application/json"})
    assert big.status_code == 413 and keychain.entries == {}


@pytest.mark.parametrize("body", [{"origin": ORIGIN}, {"origin": ORIGIN, "token": TOKEN, "extra": 1},
                                  {"origin": 1, "token": TOKEN}, ["x"]])
def test_the_token_body_has_exactly_two_strings(ui, body) -> None:  # type: ignore[no-untyped-def]
    http, keychain, *_ = ui
    response = http.put("/api/settings/canvas/token", json=body)
    assert (response.status_code, response.json()) == (400, {"error": "BAD_REQUEST"}) and keychain.entries == {}


def test_changes_need_csrf_and_reads_need_a_session(ui) -> None:  # type: ignore[no-untyped-def]
    http, keychain, *_ = ui
    assert http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN},
                    headers={"X-Syllva-CSRF": "wrong"}).status_code == 403
    assert keychain.entries == {}
    anonymous = TestClient(http.app, base_url=http.base_url)
    for path in ("/api/settings/canvas", "/api/canvas/courses"):
        assert anonymous.get(path).status_code == 401


def test_linking_needs_a_course_canvas_really_has(ui) -> None:  # type: ignore[no-untyped-def]
    http, *_ = ui
    http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN})
    assert http.put("/api/canvas/courses/9999", json={"course_key": "NET"}).json() == {"error": "NOT_FOUND"}
    assert http.put("/api/canvas/courses/12a", json={"course_key": "NET"}).status_code in (400, 404)
    assert http.put("/api/canvas/courses/1234", json={"course_key": "NOPE"}).json() == {"error": "COURSE_UNKNOWN"}
    assert http.put("/api/canvas/courses/1234", json={"course_key": "NET"}).status_code == 200
    assert http.put("/api/canvas/courses/1234", json={"course_key": None}).json()["courses"] == []


def test_no_route_returns_or_writes_secrets_or_human_only_state(ui) -> None:  # type: ignore[no-untyped-def]
    http, *_ = ui
    paths = {getattr(r, "path", "") for r in http.app.app.routes}
    canvas = {p for p in paths if "canvas" in p}
    assert canvas == {"/api/settings/canvas", "/api/settings/canvas/token", "/api/settings/canvas/file-hosts",
                      "/api/canvas/courses", "/api/canvas/courses/{canvas_course_id}", "/api/canvas/sync",
                      "/api/canvas/status"}
    token_route = next(r for r in http.app.app.routes if getattr(r, "path", "") == "/api/settings/canvas/token")
    assert token_route.methods == {"PUT"}  # never readable



def _sync_and_wait(http, *, automatic=False):
    path = "/api/canvas/sync?automatic=1" if automatic else "/api/canvas/sync"
    assert http.post(path).status_code == 202
    for _ in range(100):
        status = http.get("/api/canvas/status").json()
        if not status["running"]:
            return status
        time.sleep(.01)
    pytest.fail("Canvas sync did not finish")

def test_create_selected_canvas_course_on_fresh_database_is_atomic_and_idempotent(ui, monkeypatch) -> None:
    http, _, _, db, logs = ui
    db.connection.execute("DELETE FROM courses")
    seen = [http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN})]
    courses = http.get("/api/canvas/courses").json()["courses"]
    request = {"basis": courses[0]["create_basis"]}
    route = "/api/canvas/courses/1234"

    assert http.post(route, json=request, headers={"X-Syllva-CSRF": "wrong"}).status_code == 403
    assert http.post(route, json={**request, "name": "caller-supplied"}).status_code == 400
    assert http.post("/api/canvas/courses/5678", json=request).json() == {"error": "COURSE_SELECTION_CHANGED"}
    assert db.connection.execute("SELECT count(*) FROM courses").fetchone()[0] == 0

    def link_failure(*args):
        raise CanvasCheckError("PROVIDER_UNAVAILABLE")

    with monkeypatch.context() as patch:
        patch.setattr(CanvasCredentials, "_insert_link", link_failure)
        assert http.post(route, json=request).json() == {"error": "PROVIDER_UNAVAILABLE"}
    assert db.connection.execute("SELECT count(*) FROM courses").fetchone()[0] == 0

    seen.append(http.post(route, json=request))
    assert seen[-1].status_code == 200
    key = seen[-1].json()["course_key"]
    assert db.connection.execute("SELECT course_key, name, semester FROM courses").fetchone()[:] == (key, "Networks", "2026-2")
    assert db.connection.execute("SELECT canvas_course_id, code FROM canvas_courses").fetchone()[:] == ("1234", "CS101")
    seen.append(http.post(route, json=request))
    assert seen[-1].json() == {"course_key": key}
    assert db.connection.execute("SELECT count(*) FROM courses").fetchone()[0] == 1
    assert db.connection.execute("SELECT count(*) FROM canvas_collections").fetchone()[0] == 0
    assert http.post("/api/canvas/sync?automatic=2").status_code == 400
    fresh = _sync_and_wait(http, automatic=True)["courses"][0]
    assert fresh["last"] is None and fresh["auto_eligible"] is False
    assert db.connection.execute("SELECT count(*) FROM canvas_collections").fetchone()[0] == 0
    status = _sync_and_wait(http)
    assert [(c["canvas_course_id"], c["last"]["status"]) for c in status["courses"]] == [("1234", "COMPLETE")]
    assert [(a["activity_id"], a["canvas_linked"]) for a in http.get("/api/activities").json()["activities"]] == [
        (f"{key}-A01", True),
    ]

    # Catch-up can see established courses but cannot include another uncollected link.
    other = "/api/canvas/courses/5678"
    assert http.post(other, json={"basis": courses[1]["create_basis"]}).status_code == 200
    catchup = _sync_and_wait(http, automatic=True)
    assert [(c["canvas_course_id"], c["auto_eligible"], (c["last"] or {}).get("status"))
            for c in catchup["courses"]] == [
        ("1234", True, "COMPLETE"), ("5678", False, None),
    ]
    assert db.connection.execute("SELECT count(*) FROM canvas_collections").fetchone()[0] == 2

    assert http.put(route, json={"course_key": None}).status_code == 200
    assert http.post(route, json=request).json() == {"error": "LOCAL_COURSE_EXISTS"}
    assert http.put(route, json={"course_key": key}).status_code == 200
    assert db.connection.execute("SELECT count(*) FROM courses").fetchone()[0] == 2
    # Reusing a local course under a new binding does not inherit an old baseline.
    assert all(c["last"] is None for c in _sync_and_wait(http, automatic=True)["courses"])
    assert db.connection.execute("SELECT count(*) FROM canvas_collections").fetchone()[0] == 2
    _no_token_anywhere(seen, db, logs)


def test_create_canvas_course_refuses_stale_selection(ui, monkeypatch) -> None:
    http, _, client, db, _ = ui
    assert http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN}).status_code == 200
    request = {"basis": http.get("/api/canvas/courses").json()["courses"][0]["create_basis"]}
    path = "/api/canvas/courses/1234"
    with monkeypatch.context() as patch:
        patch.setattr(client, "reread", lambda *args: [{**COURSES[0], "name": "Changed"}])
        assert http.post(path, json=request).json() == {"error": "COURSE_SELECTION_CHANGED"}

    # A replaced connection during the provider read must not commit the old choice.
    original = client.reread

    def reread_then_reconnect(*args):
        found = original(*args)
        assert http.delete("/api/settings/canvas").status_code == 200
        assert http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN}).status_code == 200
        return found

    with monkeypatch.context() as patch:
        patch.setattr(client, "reread", reread_then_reconnect)
        assert http.post(path, json=request).json() == {"error": "CONNECTION_CHANGED"}
    assert http.post(path, json=request).json() == {"error": "COURSE_SELECTION_CHANGED"}
    assert db.connection.execute("SELECT count(*) FROM courses").fetchone()[0] == 1
    assert db.connection.execute("SELECT count(*) FROM canvas_courses").fetchone()[0] == 0


def test_canvas_course_clicks_in_real_script() -> None:
    import shutil
    import subprocess

    root = Path(__file__).resolve().parents[3]
    harness = root / "tests/ui/canvas_course_harness.cjs"
    if not shutil.which("node") or not (harness.parent / "node_modules/jsdom").is_dir():
        pytest.skip("Node.js and the UI test dependencies are required")
    subprocess.run(["node", str(harness), str(root / "src/syllva/ui/static")], check=True, timeout=10)



def test_canvas_display_name_does_not_become_an_implicit_upload_alias(ui) -> None:
    http, _, _, db, _ = ui
    db.connection.execute("UPDATE courses SET name='Networks' WHERE course_key='NET'")
    intake = LocalIntake(db.writer(), BlobStore(db.layout.blobs_dir, db.layout.tmp_dir))
    resolver = intake._alias_index
    assert resolver().resolve("Networks") == "NET"

    assert http.put("/api/settings/canvas/token", json={"origin": ORIGIN, "token": TOKEN}).status_code == 200
    selected = http.get("/api/canvas/courses").json()["courses"]
    names = ["Networks", "Algorithms"]
    keys = []
    for choice, name in zip(selected, names, strict=True):
        path = "/api/canvas/courses/" + choice["canvas_course_id"]
        created = http.post(path, json={"basis": choice["create_basis"]})
        assert created.status_code == 200
        key = created.json()["course_key"]
        keys.append(key)
        assert db.connection.execute("SELECT name, infer_display_name FROM courses WHERE course_key=?", (key,)).fetchone()[:] == (name, 0)
        assert resolver().resolve(key) == key

    assert resolver().resolve("Networks") == "NET"  # duplicate display name must not disable existing route
    assert resolver().resolve("Algorithms") is None  # unique display name is not a new route either
    assert http.delete("/api/settings/canvas").status_code == 200
    assert resolver().resolve("Networks") == "NET"
    assert resolver().resolve("Algorithms") is None
    assert all(resolver().resolve(key) == key for key in keys)
