"""Deterministic transcript normalization.

Normalization is intentionally boring: CRLF/CR become LF and every other
character stays in the body.  Timestamp markers are parsed into a sidecar
index; they are never removed, rewritten, or used to rewrite the transcript.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from syllva.domain.source_ref import SourceRef

from .schemas import (
    TRANSCRIPT_SCHEMA,
    NormalizedTranscript,
    TimestampMark,
    TranscriptFrontMatter,
)

# Square brackets are the Alt export form.  The paired Unicode/round forms
# are accepted as harmless provider variants while preserving their spelling
# in the body.  A marker's offset is always the opening-bracket index.
_MARKER_RE = re.compile(
    r"(?P<open>\[|【|\()(?P<stamp>[^\]\】\)]*)(?P<close>\]|】|\))"
)
_TIMESTAMP_TEXT_RE = re.compile(r"(?:\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})\Z")
_TIMESTAMP_LIKE_RE = re.compile(
    r"(?:\d[^\]\】\)]*:[^\]\】\)]*:[^\]\】\)]*|\d{1,2}:[^\s:\]\】\)]*)"
)


def normalize_newlines(raw: str | bytes) -> str:
    """Return ``raw`` with only CRLF/CR newline normalization applied."""

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if not isinstance(raw, str):
        raise TypeError("raw transcript must be str or UTF-8 bytes")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def timestamp_to_seconds(value: str) -> int:
    """Parse raw ``M:SS``/``MM:SS`` or ``H:MM:SS``/``HH:MM:SS``.

    Two-part exports use elapsed minutes (up to 99). This input flexibility
    does not change the canonical three-part evidence locator grammar.
    """

    if not isinstance(value, str) or _TIMESTAMP_TEXT_RE.fullmatch(value) is None:
        raise ValueError(f"invalid timestamp: {value!r}")
    parts = tuple(int(piece) for piece in value.split(":"))
    if len(parts) == 2:
        hours, minutes, seconds = 0, *parts
    else:
        hours, minutes, seconds = parts
    if (len(parts) == 3 and minutes > 59) or seconds > 59:
        raise ValueError(f"invalid timestamp: {value!r}")
    return hours * 3600 + minutes * 60 + seconds


def _paired_marker_is_valid(opening: str, closing: str) -> bool:
    return (opening, closing) in {("[", "]"), ("【", "】"), ("(", ")")}


def literalize_timestamp_brackets(text: str) -> str:
    """Keep machine-generated prose visually bracketed, but never parse it as markers.

    Prefix markers generated from trusted segment offsets are added separately.
    Do not apply this transform to imported transcripts or generated prefix markers.
    """
    return text.translate(str.maketrans({"[": "［", "]": "］", "(": "（", ")": "）", "【": "〔", "】": "〕"}))


def extract_timestamp_marks(body: str) -> tuple[tuple[TimestampMark, ...], bool]:
    """Extract sidecar marks and report whether any timestamp parse failed.

    Ordinary bracketed prose is ignored.  A bracket whose contents clearly
    attempts a two- or three-part timestamp is considered a timestamp marker; if its
    digits/ranges are invalid the derivative is marked ``partial`` rather
    than silently claiming ``ready``.
    """

    if not isinstance(body, str):
        raise TypeError("body must be a string")
    marks: list[TimestampMark] = []
    had_failure = False
    for match in _MARKER_RE.finditer(body):
        opening = match.group("open")
        closing = match.group("close")
        if not _paired_marker_is_valid(opening, closing):
            continue
        stamp = match.group("stamp").strip()
        if _TIMESTAMP_TEXT_RE.fullmatch(stamp):
            try:
                marks.append(TimestampMark(timestamp_to_seconds(stamp), match.start()))
            except ValueError:
                had_failure = True
        elif _TIMESTAMP_LIKE_RE.fullmatch(stamp):
            # This is a timestamp-shaped marker (for example 00:61:02 or
            # 1x:02:03), so treating it as ordinary prose would hide a
            # provider extraction failure.
            had_failure = True
    # A provider can emit a truncated opening marker.  When its contents are
    # timestamp-shaped it is an extraction failure, not ordinary bracketed
    # prose, and the derivative must be marked Partial.
    for opening_match in re.finditer(r"(\[|【|\()[^\]\】\)]*", body):
        opening_content = opening_match.group(0)[1:].strip()
        if (
            body.find("\n", opening_match.start(), opening_match.end()) >= 0
            and _TIMESTAMP_LIKE_RE.fullmatch(opening_content) is None
        ):
            continue
        if opening_match.end() < len(body) and _paired_marker_is_valid(
            opening_match.group(0)[0], body[opening_match.end()]
        ):
            continue
        if _TIMESTAMP_LIKE_RE.fullmatch(opening_content):
            had_failure = True
    return tuple(marks), had_failure


def normalize_transcript(
    raw: str | bytes,
    *,
    entity_id: str,
    course_key: str,
    source_ref: SourceRef | Mapping[str, Any] | str,
    source_hash: str,
    source_version: int,
    processor_version: str,
    now: datetime | str | None = None,
) -> NormalizedTranscript:
    """Create a typed ``uls.transcript.v1`` derivative.

    The function is deterministic for fixed inputs except for the caller's
    explicit ``now`` value.  No LLM or cleanup/correction pass is involved.
    """

    body = normalize_newlines(raw)
    marks, had_failure = extract_timestamp_marks(body)
    front_matter = TranscriptFrontMatter(
        schema=TRANSCRIPT_SCHEMA,
        entity_id=entity_id,
        course_key=course_key,
        source_ref=source_ref,  # type: ignore[arg-type]
        source_hash=source_hash,
        source_version=source_version,
        processor_version=processor_version,
        normalized_at=now,
        status="partial" if had_failure else "ready",
    )
    return NormalizedTranscript(front_matter=front_matter, body=body, marks=marks)


# A short alias is useful for normalization pipelines that already use a
# generic ``normalize`` entry point.
normalize = normalize_transcript
parse_timestamp = timestamp_to_seconds
extract_marks = extract_timestamp_marks


def render_normalized_transcript(transcript: NormalizedTranscript) -> str:
    if not isinstance(transcript, NormalizedTranscript):
        raise TypeError("expected NormalizedTranscript")
    return transcript.to_markdown()


def contains_timestamp_marker(content: str) -> bool:
    """Return whether content has at least one valid two/three-part timestamp marker.

    Delegates to extract_timestamp_marks so this classification-candidate signal
    and the normalizer's own marker extraction can never use a different
    bracket/timestamp grammar. This is the single source of truth for what
    counts as a timestamp marker across ingestion classification and
    normalization.
    """

    if not isinstance(content, str):
        raise TypeError("content must be a string")
    marks, _had_failure = extract_timestamp_marks(content)
    return bool(marks)


__all__ = [
    "contains_timestamp_marker",
    "extract_marks",
    "extract_timestamp_marks",
    "normalize",
    "normalize_newlines",
    "normalize_transcript",
    "parse_timestamp",
    "render_normalized_transcript",
    "timestamp_to_seconds",
]
