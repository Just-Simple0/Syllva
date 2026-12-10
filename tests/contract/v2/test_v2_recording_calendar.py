"""A transcript auto-links only against the current complete recording calendar."""

from __future__ import annotations

import io

import pytest

from syllva.canvas.calendar import load
from syllva.canvas.credential import CredentialError
from syllva.canvas.sync import CanvasSync
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore

from test_v2_canvas_collect import A, M, NOW, CID, Canvas, FakeCredentials, _settings, item, link, linked, make_sync, module, rows

pytestmark = pytest.mark.contract


def calendar(*, duplicate=False, with_week=True):
    return Canvas({M: ([
        module(11, "1주차" if with_week else "Intro", [item(1, "2026-09-01", "ExternalTool"),
                                                       item(3, "2026-09-02", "File")]),
        module(12, "2주차", [item(2, "2026-09-01" if duplicate else "2026-09-08", "ExternalTool")]),
    ], None)})


def configure(db):
    _settings(db).link_course(CID, "NET", {"name": "Networks", "term_starts_on": "2026-09-01",
                                           "term_ends_on": "2026-12-31"})


def transcript(db, *, day="08", week=2, suffix="first"):
    intake = LocalIntake(db.writer(), BlobStore(db.layout.blobs_dir, db.layout.tmp_dir))
    candidate = intake.receive(io.BytesIO(f"[00:00:01] Speech sample {suffix}\n".encode()),
                               display_name=f"2026.09.{day}_NET_{week}주차.md", mime_type="text/markdown")
    return intake, candidate


def test_complete_calendar_matches_two_local_transcripts_to_one_session(linked):
    configure(linked)
    sync = make_sync(linked, calendar())
    assert sync.run()[0]["status"] == "COMPLETE"
    assert rows(linked, "SELECT held_on, week FROM recording_calendar ORDER BY week") == [
        ("2026-09-01", 1), ("2026-09-08", 2),
    ]
    for suffix in ("one", "two"):
        intake, c = transcript(linked, suffix=suffix)
        classified = intake.classify(c.candidate_id)
        assert classified.state == "AUTO_CONFIRMED", classified.suggestion
    assert rows(linked, "SELECT session_id, held_on FROM sessions") == [("NET-S01", "2026-09-08")]
    assert rows(linked, "SELECT session_id, kind FROM materials ORDER BY id") == [(1, "TRANSCRIPT"), (1, "TRANSCRIPT")]


@pytest.mark.parametrize("mode", ["unbounded", "wrong-week", "duplicate", "no-week", "bad-day"])
def test_ambiguous_calendar_does_not_write_a_session_or_material(linked, mode):
    if mode != "unbounded":
        configure(linked)
    make_sync(linked, calendar(duplicate=mode == "duplicate", with_week=mode != "no-week")).run()
    intake, c = transcript(linked, week=3 if mode == "wrong-week" else 2, day="09" if mode == "bad-day" else "08")
    result = intake.classify(c.candidate_id)
    assert result.state == "NEEDS_REVIEW"
    assert "CALENDAR_UNMATCHED" in result.suggestion["blockers"]
    assert not rows(linked, "SELECT id FROM sessions")
    assert not rows(linked, "SELECT id FROM materials")


def test_failure_including_token_lookup_closes_latest_calendar(linked):
    configure(linked)
    assert make_sync(linked, calendar()).run()[0]["status"] == "COMPLETE"
    assert load(linked.writer(), "NET") is not None

    class OfflineToken(FakeCredentials):
        def token(self):
            assert load(linked.writer(), "NET") is None
            raise CredentialError("KEYCHAIN_READ_FAILED")

    failed = CanvasSync(linked.writer(), OfflineToken(), verify=lambda *_: pytest.fail("must not reach Canvas"))
    assert failed.run()[0]["status"] == "FAILED"
    assert load(linked.writer(), "NET") is None
    assert make_sync(linked, calendar()).run()[0]["status"] == "COMPLETE"
    assert load(linked.writer(), "NET") is not None
    incomplete = make_sync(linked, Canvas({A: ([], link(A, 3))}))
    assert incomplete.run()[0]["status"] == "INCOMPLETE"
    assert load(linked.writer(), "NET") is None


def test_calendar_reread_in_same_transaction_prevents_auto_confirmation_after_relink(linked, monkeypatch):
    import syllva.intake.v2.pipeline as pipeline
    configure(linked)
    make_sync(linked, calendar()).run()
    intake, c = transcript(linked)
    original = pipeline.load_recording_calendar

    def stale(writer, course_key):
        basis = original(writer, course_key)
        if not writer.in_transaction:
            configure(linked)  # same timestamp, different link generation
        return basis

    monkeypatch.setattr(pipeline, "load_recording_calendar", stale)
    result = intake.classify(c.candidate_id)
    assert result.state == "NEEDS_REVIEW" and result.suggestion["blockers"] == ["CALENDAR_CHANGED"]
    assert not rows(linked, "SELECT id FROM sessions")
    assert not rows(linked, "SELECT id FROM materials")


def test_all_linked_calendars_close_before_first_outbound_verification(linked):
    configure(linked)
    linked.connection.execute(
        "INSERT INTO courses(id,course_key,name,code,semester,created_at) VALUES (2,'ALT','Alt','ALT','2026-2',?)",
        (NOW,),
    )
    _settings(linked).link_course("9999", "ALT", {"name": "Alt", "term_starts_on": "2026-09-01",
                                                 "term_ends_on": "2026-12-31"})
    fake = calendar()
    path = "/api/v1/courses/9999/modules?include[]=items&per_page=50"
    fake.routes[path] = fake.routes[M]
    make_sync(linked, fake).run()
    assert load(linked.writer(), "NET") is not None
    assert load(linked.writer(), "ALT") is not None

    def verify(*_):
        assert load(linked.writer(), "NET") is None
        assert load(linked.writer(), "ALT") is None
        return {"user_id": "42"}

    sync = CanvasSync(linked.writer(), FakeCredentials(), verify=verify, open_fetch=make_sync(linked, fake)._open_fetch)
    assert [x["status"] for x in sync.run()] == ["COMPLETE", "COMPLETE"]
