"""Read-only original export, using an actual archived Canvas fixture."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from test_v2_canvas_attachments import Reader, listing, setup
from test_v2_canvas_collect import linked, rows  # noqa: F401 - fixture import
from test_v2_intake_local import make_pdf_bytes

from support.shell_sim import relay_headers
from syllva.core.secret import Secret
from syllva.ui.http import create_app
from syllva.ui.library import LibraryApi
from syllva.ui.relay import RelayVerifier
from syllva.ui.sessions import SessionStore

pytestmark = pytest.mark.contract
URL = "http://127.0.0.1:49154"
KEY = bytes(range(32))
NATIVE = {"x-syllva-native-archive": "1"}
ENDPOINT = "/api/desktop/archived-pdf"


def archived(db):
    data = make_pdf_bytes(["Synthetic lecture original"])
    sync, intake, _ = setup(db, listing(), Reader(data, display_name="Lec.3 TCP.pdf"))
    sync.run()
    [(candidate,)] = rows(db, "SELECT candidate_id FROM intake_candidates")
    assert intake.classify(candidate).state == "AUTO_CONFIRMED"
    assert intake.process(candidate).state == "READY"
    [(material,)] = rows(db, "SELECT material_id FROM materials")
    return intake, data, material


def login(db, intake, label="main", *, relay=True):
    store = SessionStore()
    library = LibraryApi(db, intake.blobs, intake, kick=lambda: None, upload_limit=intake.config.max_bytes)
    origin = "syllva://localhost"
    app = create_app(store, port=49154, allowed_origins=(origin,), library=library,
                     relay=RelayVerifier(Secret(KEY)) if relay else None)
    client = TestClient(app, base_url=URL, headers=relay_headers(KEY, label) if relay else {"Origin": origin})
    exchange = client.post("/api/session", json={"bootstrap": store.issue_bootstrap(label)})
    client.headers["x-syllva-csrf"] = exchange.json()["csrf"]
    return client


def test_export_is_current_desktop_only_and_session_bound(linked):  # noqa: F811
    intake, content, material = archived(linked)
    path = f"/api/library/{material}/archived-pdf"
    client = login(linked, intake)
    assert client.get(path).json() == {"archive": {"title": "Lec.3 TCP.pdf", "version": 1}}
    assert client.get(ENDPOINT, headers=NATIVE).status_code == 409
    assert client.post(path, json={"version": 1}, headers={"x-syllva-csrf": "wrong"}).status_code == 403
    assert client.post(path, json={"version": True}).status_code == 400
    assert client.post(path, json={"version": 1, "path": "not-authorized"}).status_code == 400
    assert client.post(path, json={"version": 99}).status_code == 409
    assert client.post(path, json={"version": 1}).status_code == 200
    assert client.get(ENDPOINT).status_code == 404  # ordinary WebView relay
    assert client.get(ENDPOINT, headers=[*NATIVE.items(), *NATIVE.items()]).status_code == 404
    assert client.head(ENDPOINT, headers=NATIVE).status_code == 404
    assert client.get(ENDPOINT, headers={**NATIVE, "X-Syllva-Relay": "wrong"}).status_code == 403
    assert login(linked, intake, "side").get(ENDPOINT, headers=NATIVE).status_code == 404
    restarted = login(linked, intake)
    assert restarted.get(ENDPOINT, headers=NATIVE).status_code == 409
    assert restarted.get(path).json()["archive"]["version"] == 1
    assert login(linked, intake, relay=False).get(path).status_code == 404

    picked = client.get(ENDPOINT, headers=NATIVE)
    assert picked.headers["cache-control"] == "no-store"
    selection = picked.json()
    assert selection["size"] == len(content)
    assert selection["sha256"] == hashlib.sha256(content).hexdigest()
    assert client.get(ENDPOINT, params={"ticket": "wrong"}, headers=NATIVE).status_code == 409
    response = client.get(ENDPOINT, params={"ticket": selection["ticket"]}, headers=NATIVE)
    assert response.headers["content-type"] == "application/pdf" and response.content == content
    # A new preparation invalidates even a ticket for the very same bytes.
    assert client.post(path, json={"version": 1}).status_code == 200
    assert client.get(ENDPOINT, params={"ticket": selection["ticket"]}, headers=NATIVE).status_code == 409


def test_replaced_missing_and_locked_archive_never_returns_old_or_remote_bytes(linked):  # noqa: F811
    intake, content, material = archived(linked)
    path = f"/api/library/{material}/archived-pdf"
    client = login(linked, intake)
    assert client.post(path, json={"version": 1}).status_code == 200
    selection = client.get(ENDPOINT, headers=NATIVE).json()
    params = {"ticket": selection["ticket"]}
    revision = make_pdf_bytes(["Replacement lecture"])
    replacement, _, _ = setup(linked, listing(), Reader(revision, display_name="Lec.3 TCP.pdf",
                                                       updated_at="2026-11-02T00:00:00Z"))
    replacement.run()
    assert client.get(ENDPOINT, params=params, headers=NATIVE).status_code == 409
    assert client.post(path, json={"version": 1}).status_code == 409
    assert client.get(path).json()["archive"]["version"] == 2
    # Losing upstream permission does not remove a previously saved original.
    locked, _, _ = setup(linked, listing(), Reader(locked_for_user=True, id=901))
    locked.run()
    assert rows(linked, "SELECT status FROM canvas_files ORDER BY id DESC LIMIT 1") == [("SKIPPED",)]
    assert client.post(path, json={"version": 2}).status_code == 200
    selection = client.get(ENDPOINT, headers=NATIVE).json()
    params = {"ticket": selection["ticket"]}
    assert client.get(ENDPOINT, params=params, headers=NATIVE).content == revision
    assert intake.blobs.read_bytes(hashlib.sha256(content).hexdigest()) == content
    intake.blobs.delete(selection["sha256"])
    assert client.get(ENDPOINT, params=params, headers=NATIVE).status_code == 409
    assert client.get(path).json() == {"archive": None}
    assert client.post(path, json={"version": 2}).status_code == 409
    assert client.get("/api/library/NOT_ARCHIVED/archived-pdf").json() == {"archive": None}


def test_reviewed_canvas_replacement_remains_exportable(linked):  # noqa: F811
    from conftest import gate

    intake, _, material = archived(linked)
    gid = gate(linked.connection, "VERIFY_MATERIAL", "material", material, "verified-archive")
    linked.connection.execute(
        "INSERT INTO material_usage(material_id,verified,verified_gate_id) "
        "SELECT id,1,? FROM materials WHERE material_id=?", (gid, material),
    )
    newest = make_pdf_bytes(["Reviewed replacement"])
    changed, _, _ = setup(linked, listing(), Reader(newest, display_name="Lec.3 TCP.pdf",
                                                   updated_at="2026-11-02T00:00:00Z"))
    changed.run()
    [(candidate,)] = rows(linked, "SELECT candidate_id FROM canvas_files ORDER BY id DESC LIMIT 1")
    assert intake.classify(candidate).state == "NEEDS_REVIEW"
    client = login(linked, intake)
    path = f"/api/library/{material}/archived-pdf"
    assert client.get(path).json()["archive"]["version"] == 1
    intake.confirm_canvas_replacement(candidate, material)
    assert client.get(path).json()["archive"]["version"] == 2
    assert client.post(path, json={"version": 2}).status_code == 200
    ticket = client.get(ENDPOINT, headers=NATIVE).json()["ticket"]
    assert client.get(ENDPOINT, params={"ticket": ticket}, headers=NATIVE).content == newest


def test_locked_attachment_without_a_receipt_is_not_exportable(linked):  # noqa: F811
    locked, intake, _ = setup(linked, listing(), Reader(locked_for_user=True))
    locked.run()
    assert rows(linked, "SELECT status,source_version_id FROM canvas_files") == [("SKIPPED", None)]
    assert not rows(linked, "SELECT material_id FROM materials")
    client = login(linked, intake)
    assert client.get("/api/library/NET-M01/archived-pdf").json() == {"archive": None}
    assert client.post("/api/library/NET-M01/archived-pdf", json={"version": 1}).status_code == 409


def test_failed_descriptor_wrapping_releases_open_file(linked, monkeypatch):  # noqa: F811
    import errno
    import os

    from syllva.ui.archive_export import ArchiveExport

    intake, _, material = archived(linked)
    export = ArchiveExport(linked.reader(), intake.blobs)
    original = export.lookup(material)
    assert original is not None
    seen = []

    def fail(fd, mode):
        assert mode == "rb"
        seen.append(fd)
        raise OSError(errno.EIO, "synthetic wrapping failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", fail)
        assert export.open(original) is None
    assert len(seen) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(seen[0])
    assert closed.value.errno == errno.EBADF
