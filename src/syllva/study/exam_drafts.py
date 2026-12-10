"""Local draft snapshots only; not an exam scope confirmation or evidence route."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from syllva.domain.errors import SyllvaError
from syllva.domain.models import PageLocator, TimeLocator, parse_locator
from syllva.gate.fingerprints import ExamTarget
from syllva.library.blobs import BlobError, BlobStore
from syllva.normalization.chunks import CHUNKS_SCHEMA, CHUNKS_SCHEMA_VERSION
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter
from syllva.study.practice import CurrentScope, Locator, PracticeRefused, ScopeProof, SourcePin

COURSE_CODE = re.compile(r"[A-Z][A-Z0-9]*")
EXAM = re.compile(r"[A-Z][A-Z0-9]*-E[0-9]{2}")
MAX_SOURCE_INDEX_BYTES = 8 * 1024 * 1024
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
    def __init__(self, writer: StateWriter, blobs: BlobStore) -> None:
        self.writer = writer
        self.blobs = blobs

    def courses(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.writer.query(
            "SELECT course_key, name, code FROM courses ORDER BY course_key LIMIT 251")
                if COURSE_CODE.fullmatch(str(r["code"] or r["course_key"]))]

    def _material(self, course: str, key: str) -> Any:
        return self.writer.query_one(
            "SELECT m.kind, v.id AS row_id, v.source_hash, v.source_version, d.id AS derivative_id, d.blob_sha256 FROM materials m "
            "JOIN courses c ON c.id=m.course_id JOIN source_files f ON f.id=m.source_file_id "
            "JOIN source_versions v ON v.source_file_id=f.id "
            "JOIN derivatives d ON d.id=(SELECT max(x.id) FROM derivatives x WHERE x.source_version_id=v.id "
            "AND x.kind='chunks' AND x.schema_version=?) "
            "WHERE c.course_key=? AND m.material_id=? AND m.processing_status='READY' AND f.deleted_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM source_versions newer WHERE newer.source_file_id=f.id "
            "AND newer.source_version>v.source_version) "
            "AND d.completeness='COMPLETE'",
            (CHUNKS_SCHEMA_VERSION, course, key),
        )

    def materials(self, course: str) -> list[dict[str, Any]]:
        if not 1 <= len(course) <= 120:
            raise ExamDraftRefused("invalid course id")
        rows = self.writer.query(
            "SELECT m.material_id, f.display_name AS title, m.kind, v.source_version "
            "FROM courses c JOIN materials m ON m.course_id=c.id JOIN source_files f ON f.id=m.source_file_id "
            "JOIN source_versions v ON v.source_file_id=f.id "
            "WHERE c.course_key=? AND m.processing_status='READY' AND f.deleted_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM source_versions newer WHERE newer.source_file_id=f.id "
            "AND newer.source_version>v.source_version) "
            "AND (SELECT d.completeness FROM derivatives d WHERE d.source_version_id=v.id "
            "AND d.kind='chunks' AND d.schema_version=? ORDER BY d.id DESC LIMIT 1)='COMPLETE' ORDER BY m.material_id LIMIT 251",
            (course, CHUNKS_SCHEMA_VERSION),
        )
        return [dict(r) for r in rows]

    def verified_chunk_index(self, blob: str) -> list[dict[str, Any]]:
        """Read only a bounded local index with the expected exact SHA."""
        try:
            with self.blobs.open(blob) as handle:
                raw = handle.read(MAX_SOURCE_INDEX_BYTES + 1)
            if len(raw) > MAX_SOURCE_INDEX_BYTES or hashlib.sha256(raw).hexdigest() != blob:
                raise ValueError("invalid source index")
            index = json.loads(raw)
            if not isinstance(index, dict) or index.get("schema") != CHUNKS_SCHEMA or not isinstance(index.get("chunks"), list):
                raise ValueError("invalid source index")
            chunks = index["chunks"]
            if not all(isinstance(chunk, dict) for chunk in chunks):
                raise ValueError("invalid source index")
            return chunks
        except (BlobError, OSError, ValueError, TypeError, RecursionError, SyllvaError):
            raise ExamDraftRefused("local source ranges are unavailable") from None

    def _parts(self, blob: str, material_id: str, unit: str) -> set[tuple[int, int, int]]:
        try:
            spans = set()
            for chunk in self.verified_chunk_index(blob):
                locator = parse_locator(chunk["locator"])
                part = chunk.get("part", 1)
                if locator.entity_id != material_id or type(part) is not int or part < 1:
                    raise ValueError("mismatched source index")
                content = chunk.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                if isinstance(locator, PageLocator) and unit == "PAGE":
                    span = (locator.start_page, locator.end_page, part)
                elif isinstance(locator, TimeLocator) and unit == "SECOND":
                    span = (locator.start_seconds, locator.end_seconds, part)
                else:
                    continue
                if span in spans:
                    raise ValueError("duplicated chunk identity")
                spans.add(span)
            return spans
        except (ValueError, KeyError, TypeError, SyllvaError):
            raise ExamDraftRefused("local source ranges are unavailable") from None

    def _pin(self, course: str, ranges: Any, *, check_spans: bool = True) -> list[dict[str, Any]]:
        if not isinstance(ranges, list) or not 1 <= len(ranges) <= 12:
            raise ExamDraftRefused("select between 1 and 12 explicit ranges")
        selected: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        spans_by_source: dict[int, set[tuple[int, int]]] = {}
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
            derivative = int(row["derivative_id"])
            if check_spans:
                if derivative not in spans_by_source:
                    spans_by_source[derivative] = {
                        (a, b) for a, b, _ in self._parts(str(row["blob_sha256"]), material, unit)
                    }
                spans = spans_by_source[derivative]
                if (not spans or start < min(a for a, _ in spans) or end > max(b for _, b in spans)
                        or not any(start <= a <= b <= end for a, b in spans)):
                    raise ExamDraftRefused("range falls outside complete extracted source evidence")
            selected[key] = {**raw, "source_row_id": int(row["row_id"]), "source_hash": str(row["source_hash"]),
                             "derivative_id": derivative, "derivative_hash": str(row["blob_sha256"])}
        return [selected[k] for k in sorted(selected)]

    def save(self, body: Any) -> tuple[str, int]:
        if not isinstance(body, dict) or set(body) != {
            "exam_id", "expected_revision", "course_key", "title", "notice_revision", "ranges"
        }:
            raise ExamDraftRefused("invalid draft")
        exam, expected, course = (body[k] for k in ("exam_id", "expected_revision", "course_key"))
        if (not isinstance(course, str) or not 1 <= len(course) <= 120 or type(expected) is not int
                or not 0 <= expected < 2**31 or (exam is not None and (not isinstance(exam, str) or len(exam) > 124 or not EXAM.fullmatch(exam)))):
            raise ExamDraftRefused("invalid exam identity")
        title, notice = _label(body["title"]), _label(body["notice_revision"])
        with self.writer.transaction():
            row = self.writer.query_one("SELECT id, code FROM courses WHERE course_key=?", (course,))
            if row is None:
                raise ExamDraftRefused("unknown course")
            course_id = int(row["id"])
            code = str(row["code"] or course)
            if not COURSE_CODE.fullmatch(code) or len(code) > 120:
                raise ExamDraftRefused("course code cannot form exam ids")
            pinned = self._pin(course, body["ranges"])
            if exam is None:
                if expected != 0:
                    raise ExamDraftRefused("invalid initial revision")
                prefix = f"{code}-E"
                existing = self.writer.query(
                    "SELECT exam_id FROM exams WHERE exam_id BETWEEN ? AND ?", (prefix + "00", prefix + "99"))
                used = [int(r["exam_id"][-2:]) for r in existing if re.fullmatch(re.escape(prefix) + r"[0-9]{2}", r["exam_id"])]
                number = max(used, default=0) + 1
                exam = f"{prefix}{number:02d}" if number <= 99 else None
                if exam is None:
                    raise ExamDraftRefused("course exam id space exhausted")
                row_id = self.writer.insert(Owner.CATALOG, Actor.UI_USER, "exams", {
                    "exam_id": exam, "course_id": course_id, "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                })
            else:
                row = self.writer.query_one(
                    "SELECT e.id, max(d.revision) AS revision FROM exams e JOIN exam_scope_drafts d ON d.exam_row_id=e.id "
                    "WHERE e.exam_id=? AND e.course_id=? GROUP BY e.id",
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

    def confirmation_target(self, exam_id: str) -> ExamTarget | None:
        """Read the newest exact source-valid basis in the native gate's writer transaction."""
        with self.writer.transaction():
            row = self.writer.query_one(
                "SELECT e.exam_id, c.course_key, c.name, d.id, d.revision, d.title, d.notice_revision, "
                "d.basis_hash, d.ranges_json, EXISTS(SELECT 1 FROM exam_scope_confirmations proof "
                "WHERE proof.draft_id=d.id) AS already_confirmed "
                "FROM exam_scope_drafts d JOIN exams e ON e.id=d.exam_row_id JOIN courses c ON c.id=e.course_id "
                "WHERE e.exam_id=? ORDER BY d.revision DESC LIMIT 1", (exam_id,),
            )
            if row is None or row["already_confirmed"]:
                return None
            try:
                pinned = json.loads(row["ranges_json"])
                requested = [{k: r[k] for k in RANGE_KEYS} for r in pinned]
                current = self._pin(row["course_key"], requested)
                proof = _basis(exam_id, row["course_key"], row["revision"], row["title"], row["notice_revision"], current)
                if current != pinned or proof != row["basis_hash"]:
                    return None
                material_hashes = tuple(sorted({(r["material_id"], r["source_hash"]) for r in current}))
                ranges = tuple((r["material_id"], r["source_version"], r["unit"], r["start"], r["end"]) for r in current)
                return ExamTarget(row["id"], row["title"], row["name"], row["notice_revision"], row["revision"],
                                  proof, material_hashes, ranges)
            except (ExamDraftRefused, ValueError, KeyError, TypeError, RecursionError):
                return None

    def practice_scope(self, exam_id: str) -> CurrentScope | None:
        """Current authoritative scope proof for practice; an old confirmed flag is insufficient."""
        with self.writer.transaction():
            row = self.writer.query_one(
                "SELECT c.course_key, d.id, d.revision, d.title, d.notice_revision, d.basis_hash, d.ranges_json, "
                "proof.gate_id FROM exams e JOIN courses c ON c.id=e.course_id "
                "JOIN exam_scope_drafts d ON d.exam_row_id=e.id "
                "JOIN exam_scope_confirmations proof ON proof.draft_id=d.id AND proof.exam_row_id=e.id "
                "AND proof.gate_id=e.scope_gate_id "
                "WHERE e.exam_id=? AND e.scope_confirmed=1 "
                "AND NOT EXISTS (SELECT 1 FROM exam_scope_drafts n WHERE n.exam_row_id=e.id AND n.revision>d.revision)",
                (exam_id,),
            )
            if row is None:
                return None
            try:
                pinned = json.loads(row["ranges_json"])
                current = self._pin(row["course_key"], [{k: r[k] for k in RANGE_KEYS} for r in pinned], check_spans=False)
                proof_hash = _basis(exam_id, row["course_key"], row["revision"], row["title"], row["notice_revision"], current)
                if pinned != current or proof_hash != row["basis_hash"]:
                    return None
                ranges, locators = [], set()
                indexes: dict[int, set[tuple[int, int, int]]] = {}
                for r in current:
                    pin = SourcePin(r["material_id"], r["source_row_id"], r["source_version"],
                                    r["source_hash"], r["derivative_id"], r["derivative_hash"])
                    span = Locator(pin, r["unit"], r["start"], r["end"])
                    ranges.append(span)
                    if pin.derivative_id not in indexes:
                        indexes[pin.derivative_id] = self._parts(pin.derivative_hash, pin.material_id, span.unit)
                    selected = {Locator(pin, span.unit, first, last, part)
                                for first, last, part in indexes[pin.derivative_id]
                                if span.start <= first <= last <= span.end}
                    if not selected:
                        return None
                    locators.update(selected)
                return CurrentScope(ScopeProof(exam_id, row["course_key"], row["id"], row["revision"],
                                               row["gate_id"], proof_hash, tuple(ranges)), frozenset(locators))
            except (ExamDraftRefused, PracticeRefused, ValueError, KeyError, TypeError, RecursionError):
                return None

    def list(self) -> list[dict[str, Any]]:
        with self.writer.transaction():
            rows = self.writer.query(
                 "SELECT e.exam_id, c.course_key, d.revision, d.title, d.notice_revision, d.ranges_json, d.basis_hash, "
                "EXISTS(SELECT 1 FROM exam_scope_confirmations proof "
                "WHERE proof.draft_id=d.id AND proof.gate_id=e.scope_gate_id AND e.scope_confirmed=1) AS confirmed "
                "FROM exam_scope_drafts d JOIN exams e ON e.id=d.exam_row_id JOIN courses c ON c.id=e.course_id "
                "WHERE NOT EXISTS (SELECT 1 FROM exam_scope_drafts n "
                "WHERE n.exam_row_id=d.exam_row_id AND n.revision>d.revision) ORDER BY d.id DESC LIMIT 51",
            )
            result = []
            for row in rows:
                item = dict(row)
                confirmed = bool(item.pop("confirmed"))
                basis_hash = item.pop("basis_hash")
                ranges = json.loads(item.pop("ranges_json"))
                raw = [{k: r[k] for k in RANGE_KEYS} for r in ranges]
                try:
                    current = ranges == self._pin(item["course_key"], raw, check_spans=confirmed)
                    current = current and basis_hash == _basis(
                        item["exam_id"], item["course_key"], item["revision"], item["title"], item["notice_revision"], ranges,
                    )
                except ExamDraftRefused:
                    current = False
                state = ("CONFIRMED" if confirmed else "PROVISIONAL") if current else "STALE"
                result.append({**item, "state": state, "ranges": raw})
            return result
