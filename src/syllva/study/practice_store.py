"""Durable, single-question practice with explicit safe wire projections."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from syllva.domain.errors import SyllvaError
from syllva.domain.models import PageLocator, TimeLocator, parse_locator
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter
from syllva.study.exam_drafts import EXAM, ExamDrafts
from syllva.study.practice import (
    Attempt,
    AuthoredQuestion,
    CurrentScope,
    Locator,
    Outcome,
    Practice,
    PracticeRefused,
    Prompt,
    Result,
)

_ATTEMPT = re.compile(r"[a-f0-9]{32}")
_LOCATOR_KEYS = {"material_id", "unit", "start", "end", "part"}
MAX_LOCATORS = 120
EXCERPT_LIMIT = 4_000


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _session_digest(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _window_digest(window: str) -> str:
    return hashlib.sha256(b"practice-window\0" + window.encode("utf-8")).hexdigest()


def _prompt(wire_id: str, prompt: Prompt) -> dict[str, Any]:
    return {"attempt_id": wire_id, "prompt": {"question_id": prompt.question_id,
                                              "text": prompt.text, "choices": list(prompt.choices)}}


def _ids(exam: str, attempt: str | None = None) -> None:
    if not 1 <= len(exam) <= 124 or not EXAM.fullmatch(exam):
        raise PracticeRefused("unknown exam")
    if attempt is not None and not _ATTEMPT.fullmatch(attempt):
        raise PracticeRefused("unknown attempt")


def _wire_locator(loc: Locator) -> dict[str, Any]:
    return {"material_id": loc.source.material_id, "unit": loc.unit, "start": loc.start, "end": loc.end, "part": loc.part}


def _ordered_locators(current: CurrentScope) -> list[Locator]:
    return sorted(current.indexed_locators, key=lambda x: (x.source.material_id, x.unit, x.start, x.end, x.part or 0))


def _parse_question(current: CurrentScope, body: Any) -> AuthoredQuestion:
    expected = {"question", "choices", "correct_choice", "explanation", "locator"}
    if not isinstance(body, dict) or set(body) != expected or not isinstance(body["choices"], list):
        raise PracticeRefused("invalid practice question")
    loc = body["locator"]
    if (not isinstance(loc, dict) or set(loc) != _LOCATOR_KEYS
            or not all(type(loc[k]) is int for k in ("start", "end", "part"))):
        raise PracticeRefused("choose an exact source chunk")
    evidence = next((i for i in _ordered_locators(current)[:MAX_LOCATORS] if _wire_locator(i) == loc), None)
    if evidence is None:
        raise PracticeRefused("source chunk is outside the current scope")
    return AuthoredQuestion(Prompt("Q1", body["question"], tuple(body["choices"])),
                            body["correct_choice"], body["explanation"], evidence)


class PracticeStore:
    def __init__(self, writer: StateWriter, exam_drafts: ExamDrafts):
        self.writer = writer
        self.exams = exam_drafts

    def _current(self, exam: str, revision: Any) -> CurrentScope:
        _ids(exam)
        if type(revision) is not int or revision < 1:
            raise PracticeRefused("choose the latest confirmed revision")
        current = self.exams.practice_scope(exam)
        if current is None or current.proof.revision != revision:
            raise PracticeRefused("exam scope is no longer current")
        return current

    def _set(self, current: CurrentScope) -> Any:
        return self.writer.query_one("SELECT id, question_json FROM practice_sets WHERE draft_id=? AND gate_id=?",
                                     (current.proof.draft_id, current.proof.gate_id))

    @staticmethod
    def _practice(current: CurrentScope, value: str) -> Practice:
        return Practice.author(current, (_parse_question(current, json.loads(value)),))

    def _pending(self, set_id: int, window: str) -> Any:
        return self.writer.query_one(
            "SELECT attempt_id, retry_of, session_digest, selected_choice, outcome FROM practice_attempts "
            "WHERE set_id=? AND window_digest=? AND submitted_at IS NULL", (set_id, _window_digest(window)),
        )

    def _resume(self, current: CurrentScope, question_json: str, pending: Any) -> dict[str, Any]:
        state = replace(self._practice(current, question_json), _attempts=(self._stored_attempt(pending),))
        identity = pending["attempt_id"]
        [prompt] = state.prompts(current, identity)
        return _prompt(identity, prompt)

    def summary(self, exam: str, session: str, window: str) -> dict[str, Any]:
        _ids(exam)
        with self.writer.transaction():
            current = self.exams.practice_scope(exam)
            authored_row = self._set(current) if current is not None else None
            authored = authored_row is not None
            pending = None
            if current is not None and authored_row is not None:
                row = self._pending(authored_row["id"], window)
                if row is not None and row["session_digest"] == _session_digest(session):
                    pending = self._resume(current, authored_row["question_json"], row)
            selected = _ordered_locators(current) if current is not None and not authored else []
            rows = self.writer.query(
                "SELECT a.attempt_id, a.retry_of, a.outcome, a.selected_choice, d.revision "
                "FROM practice_attempts a JOIN practice_sets p ON p.id=a.set_id "
                "JOIN exam_scope_drafts d ON d.id=p.draft_id JOIN exams e ON e.id=d.exam_row_id "
                "WHERE e.exam_id=? AND a.window_digest=? AND a.submitted_at IS NOT NULL "
                "ORDER BY a.submitted_at DESC, a.attempt_id DESC LIMIT 51", (exam, _window_digest(window)),
            )
            return {"current": current is not None, "revision": current.proof.revision if current is not None else None,
                    "authored": authored, "locators": [_wire_locator(loc) for loc in selected[:MAX_LOCATORS]],
                    "locators_truncated": len(selected) > MAX_LOCATORS, "attempts": [dict(r) for r in rows[:50]],
                    "attempts_truncated": len(rows) > 50, "pending": pending}

    @staticmethod
    def _fence_write(fence: ExitStack, session: str, lease: Callable[[str], AbstractContextManager[bool]]) -> None:
        # Enter last, after disk/proof checks. The outer ExitStack releases it only after SQLite commits.
        if not fence.enter_context(lease(session)):
            raise PracticeRefused("practice session is no longer active")

    def author(self, exam: str, body: Any, *, session: str, session_alive: Callable[[str], bool],
              session_lease: Callable[[str], AbstractContextManager[bool]]) -> None:
        if not isinstance(body, dict) or "revision" not in body:
            raise PracticeRefused("invalid practice question")
        with ExitStack() as fence, self.writer.transaction():
            # The request may have queued after admission and outlived its UI session.
            if not session_alive(session):
                raise PracticeRefused("practice session is no longer active")
            current = self._current(exam, body["revision"])
            supplied = {k: v for k, v in body.items() if k != "revision"}
            Practice.author(current, (_parse_question(current, supplied),))
            if self._set(current) is not None:
                raise PracticeRefused("this exam revision already has a question")
            encoded = json.dumps(supplied, ensure_ascii=False, separators=(",", ":"))
            try:
                encoded.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                raise PracticeRefused("authored question contains invalid text") from None
            if len(encoded) > 12_000:
                raise PracticeRefused("authored question exceeds storage limits")
            self._fence_write(fence, session, session_lease)
            self.writer.insert(Owner.CATALOG, Actor.UI_USER, "practice_sets", {
                "draft_id": current.proof.draft_id, "gate_id": current.proof.gate_id,
                "question_json": encoded, "created_at": _stamp(),
            })

    def start(self, exam: str, session: str, window: str, body: Any,
              *, session_alive: Callable[[str], bool],
              session_lease: Callable[[str], AbstractContextManager[bool]]) -> dict[str, Any]:
        if not isinstance(body, dict) or set(body) != {"revision", "retry_of"}:
            raise PracticeRefused("invalid attempt")
        previous = body["retry_of"]
        if previous is not None and (not isinstance(previous, str) or not _ATTEMPT.fullmatch(previous)):
            raise PracticeRefused("invalid previous attempt")
        with ExitStack() as fence, self.writer.transaction():
            # The request may have queued after admission and outlived its UI session.
            if not session_alive(session):
                raise PracticeRefused("practice session is no longer active")
            current = self._current(exam, body["revision"])
            row = self._set(current)
            if row is None:
                raise PracticeRefused("practice question has not been authored")
            pending = self._pending(row["id"], window)
            digest = _session_digest(session)
            if pending is not None and pending["session_digest"] == digest:
                if pending["retry_of"] != previous:
                    raise PracticeRefused("finish the pending attempt first")
                recovered = self._resume(current, row["question_json"], pending)
                self._fence_write(fence, session, session_lease)
                return recovered
            state = self._practice(current, row["question_json"])
            count = self.writer.query_one("SELECT count(*) AS n FROM practice_attempts WHERE set_id=?", (row["id"],))
            if count is None or (pending is None and count["n"] >= 1_000):
                raise PracticeRefused("attempt limit reached for this question")
            if previous is not None:
                old = self.writer.query_one(
                    "SELECT attempt_id, retry_of, selected_choice, outcome FROM practice_attempts "
                    "WHERE attempt_id=? AND set_id=? AND window_digest=? AND submitted_at IS NOT NULL",
                    (previous, row["id"], _window_digest(window)),
                )
                if old is None:
                    raise PracticeRefused("retry requires a submitted attempt on this revision")
                state = replace(state, _attempts=(self._stored_attempt(old),))
            started, identity = state.start(current, retry_of=previous)
            [prompt] = started.prompts(current, identity)
            self._fence_write(fence, session, session_lease)
            self.writer.insert(Owner.CATALOG, Actor.UI_USER, "practice_attempts", {
                "attempt_id": identity, "set_id": row["id"], "session_digest": digest,
                "window_digest": _window_digest(window), "retry_of": previous, "started_at": _stamp(),
            })
            return _prompt(identity, prompt)

    @staticmethod
    def _stored_attempt(row: Any) -> Attempt:
        outcome = Outcome(row["outcome"]) if row["outcome"] is not None else None
        results = (Result("Q1", row["selected_choice"], outcome),) if outcome is not None else None
        return Attempt(row["attempt_id"], row["retry_of"], results)

    def _row(self, exam: str, attempt: str, window: str) -> Any:
        _ids(exam, attempt)
        row = self.writer.query_one(
            "SELECT a.attempt_id, a.retry_of, a.session_digest, a.outcome, a.selected_choice, d.revision, "
            "p.draft_id, p.gate_id, p.question_json FROM practice_attempts a JOIN practice_sets p ON p.id=a.set_id "
            "JOIN exam_scope_drafts d ON d.id=p.draft_id JOIN exams e ON e.id=d.exam_row_id "
            "WHERE a.attempt_id=? AND e.exam_id=? AND a.window_digest=?", (attempt, exam, _window_digest(window)),
        )
        if row is None:
            raise PracticeRefused("unknown attempt")
        return row

    def _feedback(self, current: CurrentScope, row: Any) -> dict[str, Any]:
        state = replace(self._practice(current, row["question_json"]), _attempts=(self._stored_attempt(row),))
        [item] = state.feedback(current, row["attempt_id"])
        locator = _wire_locator(item.evidence)
        evidence = self._excerpt(item.evidence) if item.result.outcome is Outcome.WRONG else None
        return {"correct_choice": item.correct_choice, "explanation": item.explanation,
                "locator": locator if evidence is not None else None, "evidence": evidence}

    def _excerpt(self, expected: Locator) -> str | None:
        # Reuse the exact SHA-verified local index, not a general material/lecture read.
        try:
            index = self.exams.verified_chunk_index(expected.source.derivative_hash)
            found = []
            for chunk in index:
                loc = parse_locator(chunk["locator"])
                if isinstance(loc, PageLocator):
                    bounds = ("PAGE", loc.start_page, loc.end_page)
                elif isinstance(loc, TimeLocator):
                    bounds = ("SECOND", loc.start_seconds, loc.end_seconds)
                else:
                    continue
                if (loc.entity_id == expected.source.material_id and bounds == (expected.unit, expected.start, expected.end)
                        and chunk.get("part", 1) == expected.part):
                    found.append(chunk.get("content"))
            if len(found) == 1 and isinstance(found[0], str) and 0 < len(found[0]) <= EXCERPT_LIMIT:
                return found[0]
        except (ValueError, TypeError, KeyError, RecursionError, SyllvaError):
            pass
        return None

    def result(self, exam: str, attempt: str, window: str) -> dict[str, Any]:
        with self.writer.transaction():
            row = self._row(exam, attempt, window)
            if row["outcome"] is None:
                raise PracticeRefused("submit before requesting results")
            current = self.exams.practice_scope(exam)
            same = current is not None and current.proof.draft_id == row["draft_id"] and current.proof.gate_id == row["gate_id"]
            return {**{key: row[key] for key in ("attempt_id", "retry_of", "revision", "outcome", "selected_choice")},
                    "feedback": self._feedback(current, row) if same and current is not None else None}

    def submit(self, exam: str, attempt: str, session: str, window: str, body: Any,
               *, session_alive: Callable[[str], bool],
              session_lease: Callable[[str], AbstractContextManager[bool]]) -> dict[str, Any]:
        if not isinstance(body, dict) or set(body) != {"selected_choice"}:
            raise PracticeRefused("invalid answers")
        with ExitStack() as fence, self.writer.transaction():
            # The request may have queued after admission and outlived its UI session.
            if not session_alive(session):
                raise PracticeRefused("practice session is no longer active")
            row = self._row(exam, attempt, window)
            if row["session_digest"] != _session_digest(session) or row["outcome"] is not None:
                raise PracticeRefused("this session cannot submit the attempt")
            current = self._current(exam, row["revision"])
            if current.proof.draft_id != row["draft_id"] or current.proof.gate_id != row["gate_id"]:
                raise PracticeRefused("exam scope is no longer current")
            state = replace(self._practice(current, row["question_json"]), _attempts=(self._stored_attempt(row),))
            graded = state.submit(current, attempt, {"Q1": body["selected_choice"]})
            attempts = graded.history()
            assert attempts and attempts[0].results is not None
            [answer] = attempts[0].results
            # The writer transaction serializes this watermark across windows and revisions.
            # It records submission order even when the host clock ties or moves backwards.
            latest = self.writer.query_one("SELECT MAX(submitted_at) AS stamp FROM practice_attempts WHERE submitted_at IS NOT NULL")
            stamp = _stamp()
            if latest is not None and latest["stamp"] is not None and stamp <= latest["stamp"]:
                stamp = (datetime.fromisoformat(latest["stamp"]) + timedelta(microseconds=1)).isoformat(timespec="microseconds")
            self._fence_write(fence, session, session_lease)
            self.writer.update(Owner.CATALOG, Actor.UI_USER, "practice_attempts", {"attempt_id": attempt},
                               {"selected_choice": answer.selected_choice, "outcome": answer.outcome.value,
                                "submitted_at": stamp})
            saved = {"attempt_id": attempt, "retry_of": row["retry_of"], "revision": row["revision"],
                     "outcome": answer.outcome.value, "selected_choice": answer.selected_choice, "feedback": None}
        # A fresh result read checks current scope without extending the short write lease.
        return self.result(exam, attempt, window) if session_alive(session) else saved
