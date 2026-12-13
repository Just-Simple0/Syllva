"""Local study notes: explicit, append-only section revisions with exact source pins."""

from __future__ import annotations

import hmac
import json
import secrets
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import asdict
from typing import Any

from syllva.domain.errors import SyllvaError
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter
from syllva.study.exam_drafts import EXAM, ExamDrafts
from syllva.study.practice import Locator

MAX_LOCATORS = 120
_LOCATOR_FIELDS = ("material_id", "unit", "start", "end", "part")
_FIELDS = {"scope_revision", "section", "expected_revision", "title", "body", "change_reason", "citation"}


class NoteRefused(SyllvaError):
    code = "NOTE_REFUSED"


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _wire(locator: Locator) -> dict[str, Any]:
    return dict(zip(_LOCATOR_FIELDS, (locator.source.material_id, locator.unit, locator.start, locator.end, locator.part),
                    strict=True))


def _ordered(locators: frozenset[Locator]) -> list[Locator]:
    return sorted(locators, key=lambda loc: tuple(_wire(loc).values()))


def _strict_int(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _text(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.strip() or "\0" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class ConsolidatedNotes:
    def __init__(self, writer: StateWriter, exams: ExamDrafts):
        self.writer = writer
        self.exams = exams
        self._secret = secrets.token_bytes(32)

    def _exam(self, exam: str) -> int:
        if not 1 <= len(exam) <= 124 or not EXAM.fullmatch(exam):
            raise NoteRefused("unknown exam")
        row = self.writer.query_one("SELECT id FROM exams WHERE exam_id=?", (exam,))
        if row is None:
            raise NoteRefused("unknown exam")
        return int(row["id"])

    def index(self, before: int | None = None) -> dict[str, Any]:
        rows = self.writer.query(
            "SELECT e.id,e.exam_id,c.course_key,d.title FROM exams e JOIN courses c ON c.id=e.course_id "
            "JOIN exam_scope_drafts d ON d.exam_row_id=e.id AND d.revision=("
            "SELECT MAX(n.revision) FROM exam_scope_drafts n WHERE n.exam_row_id=e.id) "
            "WHERE (? IS NULL OR e.id<?) ORDER BY e.id DESC LIMIT 51", (before, before),
        )
        return {"exams": [{k: row[k] for k in ("exam_id", "course_key", "title")} for row in rows[:50]],
                "next_before": rows[49]["id"] if len(rows) > 50 else None}

    def snapshot(self, exam: str, offset: int = 0) -> dict[str, Any]:
        with self.writer.transaction():
            exam_row = self._exam(exam)
            scope = self.exams.practice_scope(exam)
            locators = _ordered(scope.indexed_locators) if scope else []
            verified = {_json(asdict(loc)): _wire(loc) for loc in locators}
            rows = self.writer.query(
                "SELECT s.section,s.revision,s.title,s.body,s.change_reason,s.draft_id,s.gate_id,s.citation_json "
                "FROM consolidated_note_sections s WHERE s.exam_row_id=? AND s.revision=("
                "SELECT MAX(n.revision) FROM consolidated_note_sections n "
                "WHERE n.exam_row_id=s.exam_row_id AND n.section=s.section) ORDER BY s.section", (exam_row,),
            )
            sections = []
            for row in rows:
                item = dict(row)
                stored = item.pop("citation_json")
                draft_id, gate_id = item.pop("draft_id"), item.pop("gate_id")
                same = scope is not None and draft_id == scope.proof.draft_id and gate_id == scope.proof.gate_id
                item["citation"] = verified.get(stored) if same else None
                item["evidence_status"] = "CURRENT" if item["citation"] is not None else "STALE"
                sections.append(item)
            return {"scope_revision": scope.proof.revision if scope else None, "sections": sections,
                    "locators": [_wire(loc) for loc in locators[offset:offset + MAX_LOCATORS]],
                    "locators_truncated": len(locators) > offset + MAX_LOCATORS,
                    "locator_offset": offset}

    def edit(self, exam: str, supplied: Any, *, save: bool, session: str,
             alive: Callable[[str], bool], lease: Callable[[str], AbstractContextManager[bool]]) -> dict[str, Any]:
        if not isinstance(supplied, dict) or set(supplied) != (_FIELDS | {"preview_token"} if save else _FIELDS):
            raise NoteRefused("invalid section edit")
        body = {key: supplied[key] for key in _FIELDS}
        section, expected = body["section"], body["expected_revision"]
        if (not _strict_int(section, 1, 24) or not _strict_int(expected, 0, 999)
                or not _strict_int(body["scope_revision"], 1, 2**63 - 1)
                or not all(_text(body[k], cap) for k, cap in (("title", 120), ("body", 4000), ("change_reason", 300)))):
            raise NoteRefused("invalid section fields")
        citation = body["citation"]
        if (not isinstance(citation, dict) or set(citation) != set(_LOCATOR_FIELDS)
                or not all(type(citation[k]) is int for k in ("start", "end", "part"))
                or not all(isinstance(citation[k], str) for k in ("unit", "material_id"))):
            raise NoteRefused("invalid citation")
        with ExitStack() as fence, self.writer.transaction():
            if not alive(session):
                raise NoteRefused("session expired")
            exam_row = self._exam(exam)
            scope = self.exams.practice_scope(exam)
            if scope is None or scope.proof.revision != body["scope_revision"]:
                raise NoteRefused("exam scope is no longer current")
            match = next((loc for loc in scope.indexed_locators if _wire(loc) == citation), None)
            if match is None:
                raise NoteRefused("citation not in current scope")
            before = self.writer.query_one(
                "SELECT revision,title,body FROM consolidated_note_sections WHERE exam_row_id=? AND section=? "
                "ORDER BY revision DESC LIMIT 1", (exam_row, section),
            )
            if expected != (before["revision"] if before else 0):
                raise NoteRefused("section changed since it was loaded")
            pin = _json(asdict(match))
            token = hmac.digest(self._secret, _json([session, exam_row, scope.proof.basis_hash,
                                scope.proof.draft_id, scope.proof.gate_id, pin, body]).encode("ascii"), "sha256").hex()
            if not save:
                return {"preview_token": token, "before": dict(before) if before else None, "after": body}
            provided = supplied["preview_token"]
            if not isinstance(provided, str) or len(provided) != 64 or not provided.isascii() or not hmac.compare_digest(provided, token):
                raise NoteRefused("preview this exact change first")
            if not fence.enter_context(lease(session)):
                raise NoteRefused("session expired")
            self.writer.insert(Owner.USER, Actor.UI_USER, "consolidated_note_sections", {
                "exam_row_id": exam_row, "section": section, "revision": expected + 1,
                "draft_id": scope.proof.draft_id, "gate_id": scope.proof.gate_id, "title": body["title"],
                "body": body["body"], "change_reason": body["change_reason"], "citation_json": pin,
            })
            return {"section": section, "revision": expected + 1}
