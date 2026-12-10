"""Local draft snapshots only; not an exam scope confirmation or evidence route."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from syllva.domain.errors import SyllvaError
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter

COURSE = re.compile(r"[A-Z][A-Z0-9]{0,30}")
EXAM = re.compile(r"[A-Z][A-Z0-9]{0,30}-E[0-9]{2}")
SOURCE_BOUNDS = {"PAGE": (1, 1_000_000), "SECOND": (0, 359_999)}
RANGE_KEYS = {"material_id", "source_version", "unit", "start", "end"}


class ExamDraftRefused(SyllvaError):
    code = "EXAM_DRAFT_REFUSED"


def _label(value: Any) -> str:
    if not isinstance(value, str):
        raise ExamDraftRefused("invalid exam label")
    value = unicodedata.normalize("NFC", value).strip()
    if not 1 <= len(value) <= 80 or any(unicodedata.category(ch).startswith("C") for ch in value):
        raise ExamDraftRefused("invalid exam label")
    return value


def _basis(exam_id: str, course: str, revision: int, title: str, notice: str,
           ranges: list[dict[str, Any]]) -> str:
    # Separate notice/ranges and exact source identity, not a filename/content-only hash.
    data = json.dumps(["exam-scope-draft-v1", exam_id, course, revision, title, notice, ranges],
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class ExamDrafts:
    def __init__(self, writer: StateWriter) -> None:
        self.writer = writer

    def courses(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.writer.query("SELECT course_key, name FROM courses ORDER BY course_key LIMIT 251")
                if COURSE.fullmatch(r["course_key"])]

    def _material(self, course: str, key: str) -> Any:
        return self.writer.query_one(
            "SELECT m.kind, v.id AS row_id, v.source_hash, v.source_version FROM materials m "
            "JOIN courses c ON c.id=m.course_id JOIN source_files f ON f.id=m.source_file_id "
            "JOIN source_versions v ON v.source_file_id=f.id "
            "WHERE c.course_key=? AND m.material_id=? AND m.processing_status='READY' AND f.deleted_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM source_versions newer WHERE newer.source_file_id=f.id "
            "AND newer.source_version>v.source_version) "
            "AND (SELECT d.completeness FROM derivatives d WHERE d.source_version_id=v.id "
            "AND d.kind='chunks' ORDER BY d.id DESC LIMIT 1)='COMPLETE'",
            (course, key),
        )

    def materials(self, course: str) -> list[dict[str, Any]]:
        if not COURSE.fullmatch(course):
            raise ExamDraftRefused("invalid course id")
        rows = self.writer.query(
            "SELECT m.material_id, f.display_name AS title, m.kind, v.source_version "
            "FROM courses c JOIN materials m ON m.course_id=c.id JOIN source_files f ON f.id=m.source_file_id "
            "JOIN source_versions v ON v.source_file_id=f.id "
            "WHERE c.course_key=? AND m.processing_status='READY' AND f.deleted_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM source_versions newer WHERE newer.source_file_id=f.id "
            "AND newer.source_version>v.source_version) "
            "AND (SELECT d.completeness FROM derivatives d WHERE d.source_version_id=v.id "
            "AND d.kind='chunks' ORDER BY d.id DESC LIMIT 1)='COMPLETE' ORDER BY m.material_id LIMIT 251",
            (course,),
        )
        return [dict(r) for r in rows]

    def _pin(self, course: str, ranges: Any) -> list[dict[str, Any]]:
        if not isinstance(ranges, list) or not 1 <= len(ranges) <= 12:
            raise ExamDraftRefused("select between 1 and 12 explicit ranges")
        selected: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        for raw in ranges:
            if not isinstance(raw, dict) or set(raw) != RANGE_KEYS:
                raise ExamDraftRefused("invalid range")
            material, version, unit, start, end = (raw[k] for k in ("material_id", "source_version", "unit", "start", "end"))
            if (not isinstance(material, str) or not 1 <= len(material) <= 80 or type(version) is not int or version < 1
                    or not isinstance(unit, str) or unit not in SOURCE_BOUNDS or type(start) is not int or type(end) is not int):
                raise ExamDraftRefused("invalid range")
            low, high = SOURCE_BOUNDS[unit]
            key = (material, unit, start, end)
            if not low <= start <= end <= high or key in selected:
                raise ExamDraftRefused("invalid or duplicate range")
            row = self._material(course, material)
            if row is None or version != row["source_version"] or ((unit == "SECOND") != (row["kind"] == "TRANSCRIPT")):
                raise ExamDraftRefused("range must use a complete current source in the exam's course")
            selected[key] = {**raw, "source_row_id": int(row["row_id"]), "source_hash": str(row["source_hash"])}
        return [selected[k] for k in sorted(selected)]

    def save(self, body: Any) -> tuple[str, int]:
        if not isinstance(body, dict) or set(body) != {
            "exam_id", "expected_revision", "course_key", "title", "notice_revision", "ranges"
        }:
            raise ExamDraftRefused("invalid draft")
        exam, expected, course = (body[k] for k in ("exam_id", "expected_revision", "course_key"))
        if (not isinstance(course, str) or not COURSE.fullmatch(course) or type(expected) is not int
                or not 0 <= expected < 2**31 or (exam is not None and (not isinstance(exam, str) or not EXAM.fullmatch(exam)))):
            raise ExamDraftRefused("invalid exam identity")
        title, notice = _label(body["title"]), _label(body["notice_revision"])
        with self.writer.transaction():
            row = self.writer.query_one("SELECT id FROM courses WHERE course_key=?", (course,))
            if row is None:
                raise ExamDraftRefused("unknown course")
            course_id = int(row["id"])
            pinned = self._pin(course, body["ranges"])
            if exam is None:
                if expected != 0:
                    raise ExamDraftRefused("invalid initial revision")
                existing = {str(r["exam_id"]) for r in self.writer.query(
                    "SELECT exam_id FROM exams WHERE course_id=?", (course_id,))}
                exam = next((key for n in range(1, 100) if (key := f"{course}-E{n:02d}") not in existing), None)
                if exam is None:
                    raise ExamDraftRefused("course exam id space exhausted")
                row_id = self.writer.insert(Owner.CATALOG, Actor.UI_USER, "exams", {
                    "exam_id": exam, "course_id": course_id, "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                })
            else:
                row = self.writer.query_one(
                    "SELECT e.id, max(d.revision) AS revision FROM exams e JOIN exam_scope_drafts d ON d.exam_row_id=e.id "
                    "WHERE e.exam_id=? AND e.course_id=? AND e.scope_confirmed=0 GROUP BY e.id",
                    (exam, course_id),
                )
                if row is None or row["revision"] != expected:
                    raise ExamDraftRefused("exam draft changed or is not editable")
                row_id = int(row["id"])
            revision = expected + 1
            self.writer.insert(Owner.CATALOG, Actor.UI_USER, "exam_scope_drafts", {
                "exam_row_id": row_id, "revision": revision, "title": title, "notice_revision": notice,
                "ranges_json": json.dumps(pinned, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                "basis_hash": _basis(exam, course, revision, title, notice, pinned),
                "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            })
            return exam, revision

    def list(self) -> list[dict[str, Any]]:
        with self.writer.transaction():
            rows = self.writer.query(
                "SELECT e.exam_id, c.course_key, d.revision, d.title, d.notice_revision, d.ranges_json "
                "FROM exam_scope_drafts d JOIN exams e ON e.id=d.exam_row_id JOIN courses c ON c.id=e.course_id "
                "WHERE e.scope_confirmed=0 AND NOT EXISTS (SELECT 1 FROM exam_scope_drafts n "
                "WHERE n.exam_row_id=d.exam_row_id AND n.revision>d.revision) ORDER BY d.id DESC LIMIT 51",
            )
            result = []
            for row in rows:
                item = dict(row)
                ranges = json.loads(item.pop("ranges_json"))
                raw = [{k: r[k] for k in RANGE_KEYS} for r in ranges]
                try:
                    current = ranges == self._pin(item["course_key"], raw)
                except ExamDraftRefused:
                    current = False
                result.append({**item, "state": "PROVISIONAL" if current else "STALE", "ranges": raw})
            return result
