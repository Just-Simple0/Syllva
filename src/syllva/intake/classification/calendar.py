"""Compatibility imports for the shared pure recording-calendar rules."""

from syllva.domain.recording_calendar import (
    CADENCE_TOLERANCE_DAYS,
    CalendarEntry,
    CalendarMatch,
    CourseCalendar,
    EntryStatus,
    MatchStatus,
    RecordingEntry,
    SemesterRange,
    build_calendar,
    match_transcript,
)

__all__ = [
    "CADENCE_TOLERANCE_DAYS", "CalendarEntry", "CalendarMatch", "CourseCalendar", "EntryStatus",
    "MatchStatus", "RecordingEntry", "SemesterRange", "build_calendar", "match_transcript",
]
