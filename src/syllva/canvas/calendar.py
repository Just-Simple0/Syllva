"""Scoped recording-date proof for classifying an existing transcript."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from syllva.intake.classification.calendar import CourseCalendar, RecordingEntry, SemesterRange, build_calendar
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter

_DATE_ONLY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")


def term_range(start: object, end: object) -> tuple[str, str] | None:
    """Keep real calendar bounds only. Convert timezone-aware Canvas instants to local dates."""
    def local(value: object) -> date:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError
        if _DATE_ONLY.fullmatch(value):
            return date.fromisoformat(value)
        stamped = datetime.fromisoformat(value)
        if stamped.tzinfo is None:
            raise ValueError
        return stamped.astimezone().date()

    try:
        first, last = local(start), local(end)
    except (ValueError, OSError, OverflowError):
        return None
    if not 1 <= (last - first).days <= 366:
        return None
    return first.isoformat(), last.isoformat()


def project(writer: StateWriter, collection_id: int, module_rows: Sequence[Mapping[str, Any]]) -> bool:
    """Project only date-labelled recordings, never guess from timestamps or materials."""
    entries: list[tuple[str, str, int]] = []
    for row in module_rows:
        title = str(row["title"])
        if row["item_type"] != "ExternalTool" or not _DATE_ONLY.fullmatch(title):
            continue
        try:
            date.fromisoformat(title)
        except ValueError:
            return False
        week = row["week"]
        if type(week) is not int or not 1 <= week <= 53:
            return False
        entries.append((str(row["resource_id"]), title, week))
    for resource_id, day, week in entries:
        writer.insert(Owner.SYSTEM, Actor.CANVAS_COLLECTOR, "recording_calendar",
                      {"collection_id": collection_id, "canvas_resource_id": resource_id,
                       "held_on": day, "week": week})
    return True


def load(writer: StateWriter, course_key: str) -> tuple[int, CourseCalendar] | None:
    rows = writer.query(
        "SELECT x.id AS revision, k.canvas_course_id, k.term_starts_on, k.term_ends_on, "
        "r.canvas_resource_id, r.held_on, r.week FROM courses c "
        "JOIN canvas_courses k ON k.course_id = c.id "
        "JOIN canvas_profile p ON p.id = 1 AND p.token_state = 'SET' "
        "JOIN canvas_collections x ON x.id = (SELECT max(id) FROM canvas_collections "
        "WHERE canvas_course_id = k.canvas_course_id AND profile_generation = p.generation "
        "AND link_generation = k.generation) LEFT JOIN recording_calendar r ON r.collection_id = x.id "
        "WHERE c.course_key = ? AND x.status = 'COMPLETE' AND x.calendar_ready = 1 ORDER BY r.id", (course_key,),
    )
    if not rows:
        return None
    row = rows[0]
    revision = int(row["revision"])
    bounds = term_range(row["term_starts_on"], row["term_ends_on"])
    semester = SemesterRange(date.fromisoformat(bounds[0]), date.fromisoformat(bounds[1]), "canvas_term") if bounds else None
    entries = [RecordingEntry(int(r["canvas_course_id"]), str(r["canvas_resource_id"]), revision,
                              int(r["week"]), date.fromisoformat(r["held_on"]))
               for r in rows if r["canvas_resource_id"] is not None]
    try:
        return revision, build_calendar(course_key, entries, semester=semester, collection_complete=True)
    except OverflowError:
        return None
