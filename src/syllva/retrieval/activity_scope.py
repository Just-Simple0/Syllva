"""Read-only activity scope. No due-date or publication-time inference."""

from __future__ import annotations

from datetime import date
from typing import Any

from syllva.domain.recording_calendar import EntryStatus, RecordingEntry, SemesterRange, build_calendar
from syllva.state.v2.reader import StateReader


def activity_basis(reader: StateReader, key: str) -> tuple[dict[str, Any], int | None, tuple[str, ...]] | None:
    row = reader.fetch_one(
        "SELECT a.*, c.course_key, k.term_starts_on, k.term_ends_on, x.id AS collection_id, x.calendar_ready "
        "FROM activities a JOIN courses c ON c.id=a.course_id "
        "LEFT JOIN canvas_courses k ON k.course_id=a.course_id AND k.canvas_course_id=a.canvas_course_id "
        "LEFT JOIN canvas_profile p ON p.id=1 AND p.token_state='SET' AND p.profile_id=a.canvas_profile_id "
        "LEFT JOIN canvas_collections x ON x.id=(SELECT max(y.id) FROM canvas_collections y "
        "WHERE y.canvas_course_id=k.canvas_course_id AND y.link_generation=k.generation AND y.profile_generation=p.generation) "
        "AND x.status='COMPLETE' WHERE a.activity_id=?", (key,),
    )
    if row is None:
        return None
    entity = {"type": "activity", "id": key, "course_key": row["course_key"], "title": row["title"],
              "due_at": row["due_at"], "submission_status": row["submission_status"],
              "official_constraints_usage": "NO_ANSWER_GENERATION", "week": None}
    if row["collection_id"] is None or row["canvas_assignment_id"] is None:
        return entity, None, ()
    revision = int(row["collection_id"])
    active = reader.fetch_one(
        "SELECT 1 FROM canvas_items WHERE canvas_profile_id=? AND canvas_course_id=? AND kind='ASSIGNMENT' "
        "AND resource_id=? AND active=1",
        (row["canvas_profile_id"], row["canvas_course_id"], row["canvas_assignment_id"]),
    )
    if active is None:
        return entity, revision, ()
    declared = reader.fetch_all(
        "SELECT DISTINCT week FROM canvas_items WHERE canvas_profile_id=? AND canvas_course_id=? AND active=1 "
        "AND kind='MODULE_ITEM' AND item_type='Assignment' AND linked_assignment_id=?",
        (row["canvas_profile_id"], row["canvas_course_id"], row["canvas_assignment_id"]),
    )
    if len(declared) != 1 or declared[0]["week"] is None or not 1 <= declared[0]["week"] <= 53:
        return entity, revision, ()
    entity["week"] = week = int(declared[0]["week"])
    if not row["calendar_ready"] or not row["term_starts_on"] or not row["term_ends_on"]:
        return entity, revision, ()
    try:
        semester = SemesterRange(date.fromisoformat(row["term_starts_on"]), date.fromisoformat(row["term_ends_on"]), "canvas_term")
        entries = [RecordingEntry(int(row["canvas_course_id"]), r["canvas_resource_id"], revision, int(r["week"]),
                                  date.fromisoformat(r["held_on"]))
                   for r in reader.fetch_all("SELECT * FROM recording_calendar WHERE collection_id=?", (revision,))]
        basis = build_calendar(row["course_key"], entries, semester=semester, collection_complete=True)
    except (ValueError, OverflowError):
        return entity, revision, ()
    days = [e.entry.recorded_on.isoformat() for e in basis.entries
            if e.status is EntryStatus.CALENDAR and e.entry.week == week]
    if basis.ambiguous or not days:
        return entity, revision, ()
    marks = ",".join("?" for _ in days)
    ids = reader.fetch_all(
        "SELECT m.material_id FROM materials m JOIN sessions s ON s.id=m.session_id AND s.course_id=m.course_id "
        "JOIN material_usage u ON u.material_id=m.id AND u.verified=1 "
        "WHERE m.course_id=? AND m.processing_status='READY' "
        "AND m.kind IN ('TRANSCRIPT','LECTURE_SLIDES','SUPPLEMENT','COURSE_INFO') "
        f"AND s.held_on IN ({marks}) ORDER BY m.material_id", (row["course_id"], *days),
    )
    return entity, revision, tuple(str(r["material_id"]) for r in ids)
