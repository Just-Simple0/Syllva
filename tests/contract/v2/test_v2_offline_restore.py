"""Restore a paired SQLite/blob backup without access to its original library."""

from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import shutil
import socket
import sqlite3
from contextlib import ExitStack, closing

import pytest
from starlette.testclient import TestClient
from test_v2_canvas_attachments import Reader, listing, setup
from test_v2_canvas_collect import CID, NOW
from test_v2_canvas_collect import ORIGIN as CANVAS_ORIGIN
from test_v2_intake_local import make_pdf_bytes
from test_v2_study_coverage import study  # noqa: F401 - pytest fixture import

from syllva.core.secret import Secret
from syllva.ephemeral.memory import MemoryEphemeralStore
from syllva.gate import mac
from syllva.gate.service import GateService
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobNotFound, BlobStore
from syllva.library.paths import layout
from syllva.retrieval.service import RetrievalService
from syllva.state.v2.database import open_database
from syllva.study.exam_drafts import ExamDrafts
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract
ORIGIN, URL = "syllva://localhost", "http://127.0.0.1:49154"


@pytest.fixture
def handles():
    with ExitStack() as stack:
        yield stack


def client_for(db, intake, stack):
    library = LibraryApi(db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
    # LibraryApi owns two independent, read-only SQLite connections. Windows
    # will not move a directory if either remains open after closing the writer.
    stack.callback(library.archive_export.reader.close)
    stack.callback(library._service.reader.close)
    sessions = SessionStore()
    app = create_app(sessions, port=49154, allowed_origins=(ORIGIN,), library=library)
    client = stack.enter_context(TestClient(app, base_url=URL, headers={"Origin": ORIGIN}))
    token = client.post("/api/session", json={"bootstrap": sessions.issue_bootstrap("main")})
    assert token.status_code == 200
    client.headers["X-Syllva-CSRF"] = token.json()["csrf"]
    return client


def test_offline_restore(study, v2_db, monkeypatch, tmp_path, handles):  # noqa: F811 - fixture injection
    # TestClient runs in-process, but Windows asyncio can use a numeric
    # loopback TCP connection for its internal socketpair.
    def require_loopback(host):
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise AssertionError("restore attempted to contact an external address")

    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def resolve(host, *args, **kwargs):
        require_loopback(host)
        return getaddrinfo(host, *args, **kwargs)

    def local_only(operation):
        def guarded(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                require_loopback(address[0])
            return operation(sock, address)
        return guarded

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", local_only(connect))
    monkeypatch.setattr(socket.socket, "connect_ex", local_only(connect_ex))
    with pytest.raises(AssertionError, match="external address"):
        socket.getaddrinfo("example.invalid", 443)
    intake, coverage, original_retrieval, chapter, _ = study
    original_retrieval.reader.close()
    coverage.record("NET-S01", chapter, 1, "PAGE", 1, 2)
    drafts = ExamDrafts(v2_db.writer(), intake.blobs)
    body = {"exam_id": None, "expected_revision": 0, "course_key": "NET", "title": "중간고사",
            "notice_revision": "공지 1차", "ranges": [
                {"material_id": chapter, "source_version": 1, "unit": "PAGE", "start": 2, "end": 3}
            ]}
    exam, revision = drafts.save(body)
    main = client_for(v2_db, intake, handles)
    path = "/api/study/practice/" + exam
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
    selected = next(locator for locator in overview["locators"] if locator["start"] == 2)
    question = {"revision": revision, "question": "Where does the explanation begin?", "choices": ["A", "B"],
                "correct_choice": 1, "explanation": "Synthetic explanation", "locator": selected}
    assert main.post(path + "/author", json=question).status_code == 201
    attempt = main.post(path + "/start", json={"revision": revision, "retry_of": None})
    assert attempt.status_code == 201
    path1 = path + "/attempts/" + attempt.json()["attempt_id"]
    first = main.post(path1 + "/submit", json={"selected_choice": 0})
    assert first.status_code == 200
    assert first.json()["outcome"] == "WRONG"
    assert first.json()["feedback"]["evidence"] == "Chapter 2 opening"

    db = v2_db.connection
    payload = make_pdf_bytes(["Independent synthetic Canvas archive"])
    pdf_hash = hashlib.sha256(payload).hexdigest()
    db.execute("INSERT INTO canvas_profile(id,profile_id,origin,user_id,display_name,token_state,token_set_at,created_at) "
               "VALUES (1, ?, ?, '42', 'Synthetic', 'SET', ?, ?)", ("c" + "0" * 32, CANVAS_ORIGIN, NOW, NOW))
    db.execute("INSERT INTO canvas_courses(canvas_course_id,course_id,name,code,term_name,linked_at) "
               "VALUES (?, 1, 'Networks', 'CS101', '2026-2', ?)", (CID, NOW))
    sync, _, _ = setup(v2_db, listing(), Reader(payload))
    assert sync.run()[0]["status"] == "COMPLETE"
    assert sync.status()["courses"][0]["archive"]["saved"] == 1
    assert db.execute("SELECT count(*) FROM source_versions WHERE blob_sha256=?", (pdf_hash,)).fetchone()[0] == 1
    candidate = intake.receive(io.BytesIO(b"[00:00:00] Outside-before.\n[00:01:00] Restored transcript marker.\n[00:02:00] Outside-after.\n"),
                               display_name="synthetic-notes.txt")
    intake.classify(candidate.candidate_id)
    picked = intake.confirm(candidate.candidate_id, course_key="NET", kind="TRANSCRIPT")
    assert intake.process(candidate.candidate_id).state == "READY"
    coverage.record("NET-S01", picked.material_id, 1, "SECOND", 60, 119)

    original = v2_db.layout
    backup = layout(tmp_path / "backup").ensure()
    handles.close()
    v2_db.close()
    with (
        closing(sqlite3.connect(original.db_path.as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(backup.db_path)) as dest,
    ):
        source.backup(dest)
        assert dest.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    shutil.copytree(original.blobs_dir, backup.blobs_dir, dirs_exist_ok=True)
    good = layout(tmp_path / "restored").ensure()
    bad = layout(tmp_path / "database-only").ensure()
    shutil.copy2(backup.db_path, good.db_path)
    shutil.copy2(backup.db_path, bad.db_path)
    shutil.copytree(backup.blobs_dir, good.blobs_dir, dirs_exist_ok=True)
    original.root.rename(tmp_path / "source-detached")
    backup.root.rename(tmp_path / "backup-detached")
    assert not original.root.exists() and not backup.root.exists()

    def reopen(restored, complete):
        with open_database(restored) as connection:
            blobs = BlobStore(restored.blobs_dir, restored.tmp_dir)
            restored_intake = LocalIntake(connection.writer(), blobs)
            with ExitStack() as restored_handles:
                client = client_for(connection, restored_intake, restored_handles)
                history = client.get(path1)
                assert history.status_code == 200, history.text
                assert history.json()["outcome"] == "WRONG"
                with connection.reader() as reader:
                    ctx = RetrievalService(reader, blobs, MemoryEphemeralStore()).get_study_context("NET-S01", caller_scope="ui")
                    excerpts = [s.content for s in ctx.sources]
                if complete:
                    with blobs.open(pdf_hash) as original_pdf:
                        assert original_pdf.read() == payload
                    assert history.json() == first.json()
                    assert any("Restored transcript marker." in s for s in excerpts)
                    assert all("Outside-before." not in s and "Outside-after." not in s for s in excerpts)
                else:
                    with pytest.raises(BlobNotFound):
                        blobs.open(pdf_hash)
                    assert history.json()["feedback"] is None
                    assert not any("Restored transcript marker." in s for s in excerpts)
    reopen(good, True)
    reopen(bad, False)
