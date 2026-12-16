"""Durable, local objective practice with explicit safe wire projections."""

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
MAX_MOCK_QUESTIONS = 10
LOCATOR_ORDER = ('material_id', 'unit', 'start', 'end', 'part')
EXCERPT_LIMIT = 4_000
# ECMAScript String.trim whitespace/line terminators; form submissions use JS trim.
_FORM_TRIM = "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680" + "".join(
    chr(code) for code in range(0x2000, 0x200B)
) + "\u2028\u2029\u202f\u205f\u3000\ufeff"


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _session_digest(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _window_digest(window: str) -> str:
    return hashlib.sha256(b"practice-window\0" + window.encode("utf-8")).hexdigest()


def _prompts(wire_id: str, prompts: tuple[Prompt, ...]) -> dict[str, Any]:
    visible = [{"question_id": item.question_id, "text": item.text, "choices": list(item.choices)}
               for item in prompts]
    if len(visible) == 1:
        return {"attempt_id": wire_id, "prompt": visible[0]}
    return {"attempt_id": wire_id, "prompts": visible}


def _answer(result: Result) -> dict[str, Any]:
    return {"question_id": result.question_id, "selected_choice": result.selected_choice,
            "outcome": result.outcome.value}


def _score(results: tuple[Result, ...]) -> dict[str, int]:
    return {"correct": sum(item.outcome is Outcome.CORRECT for item in results), "total": len(results)}


def _ids(exam: str, attempt: str | None = None) -> None:
    if not 1 <= len(exam) <= 124 or not EXAM.fullmatch(exam):
        raise PracticeRefused("unknown exam")
    if attempt is not None and not _ATTEMPT.fullmatch(attempt):
        raise PracticeRefused("unknown attempt")


def _wire_locator(loc: Locator) -> dict[str, Any]:
    return {"material_id": loc.source.material_id, "unit": loc.unit, "start": loc.start, "end": loc.end, "part": loc.part}


def _ordered_locators(current: CurrentScope) -> list[Locator]:
    return sorted(current.indexed_locators, key=lambda x: (x.source.material_id, x.unit, x.start, x.end, x.part or 0))


def _parse_question(body: Any, allowed: dict[tuple[str, str, int, int, int | None], Locator],
                    number: int) -> AuthoredQuestion:
    expected = {"question", "choices", "correct_choice", "explanation", "locator"}
    if not isinstance(body, dict) or set(body) != expected or not isinstance(body["choices"], list):
        raise PracticeRefused("invalid practice question")
    loc = body["locator"]
    if (not isinstance(loc, dict) or set(loc) != _LOCATOR_KEYS
            or not all(type(loc[k]) is int for k in ("start", "end", "part"))
            or not all(isinstance(loc[k], str) for k in ("material_id", "unit"))):
        raise PracticeRefused("choose an exact source chunk")
    evidence = allowed.get(tuple(loc[k] for k in LOCATOR_ORDER))
    if evidence is None:
        raise PracticeRefused("source chunk is outside the current scope")
    return AuthoredQuestion(Prompt(f"Q{number}", body["question"], tuple(body["choices"])),
                            body["correct_choice"], body["explanation"], evidence)


def parse_practice_json(raw: bytes | str) -> Any:
    """Never let a second basis, question list or locator shadow the first."""
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        return values

    return json.loads(raw, object_pairs_hook=unique)


def _parse_questions(current: CurrentScope, supplied: Any) -> tuple[AuthoredQuestion, ...]:
    questions = supplied if isinstance(supplied, list) else [supplied]
    if isinstance(supplied, list) and not 2 <= len(questions) <= MAX_MOCK_QUESTIONS:
        raise PracticeRefused("invalid mock exam size")
    allowed = {(loc.source.material_id, loc.unit, loc.start, loc.end, loc.part): loc
               for loc in _ordered_locators(current)[:MAX_LOCATORS]}
    return tuple(_parse_question(q, allowed, i) for i, q in enumerate(questions, 1))


def _encode_authored_questions(supplied: Any) -> str:
    """Validate the exact compact representation stored in practice_sets."""
    encoded = json.dumps(supplied, ensure_ascii=False, separators=(",", ":"))
    try:
        encoded.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise PracticeRefused("authored question contains invalid text") from None
    if len(encoded) > 12_000:
        raise PracticeRefused("authored question exceeds storage limits")
    return encoded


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
        return Practice.author(current, _parse_questions(current, json.loads(value)))

    def _pending(self, set_id: int, window: str) -> Any:
        return self.writer.query_one(
            "SELECT attempt_id, retry_of, session_digest, selected_choice, outcome FROM practice_attempts "
            "WHERE set_id=? AND window_digest=? AND submitted_at IS NULL", (set_id, _window_digest(window)),
        )

    def _resume(self, current: CurrentScope, question_json: str, pending: Any) -> dict[str, Any]:
        state = replace(self._practice(current, question_json), _attempts=(self._stored_attempt(pending),))
        identity = pending["attempt_id"]
        return _prompts(identity, state.prompts(current, identity))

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
                "SELECT a.attempt_id, a.retry_of, a.outcome, a.selected_choice, d.revision, x.results_json, "
                "substr(p.question_json,1,1)='[' AS is_mock "
                "FROM practice_attempts a JOIN practice_sets p ON p.id=a.set_id "
                "JOIN exam_scope_drafts d ON d.id=p.draft_id JOIN exams e ON e.id=d.exam_row_id "
                "LEFT JOIN practice_question_results x ON x.attempt_id=a.attempt_id "
                "WHERE e.exam_id=? AND a.window_digest=? AND a.submitted_at IS NOT NULL "
                "ORDER BY a.submitted_at DESC, a.attempt_id DESC LIMIT 51", (exam, _window_digest(window)),
            )
            history = []
            for row in rows[:50]:
                item = dict(row)
                is_mock = item.pop("is_mock")
                encoded = item.pop("results_json")
                if is_mock or encoded is not None:
                    item.pop("selected_choice")
                    item["score"] = _score(self._stored_results(row))
                history.append(item)
            return {"current": current is not None, "revision": current.proof.revision if current is not None else None,
                    "authored": authored, "locators": [_wire_locator(loc) for loc in selected[:MAX_LOCATORS]],
                    "locators_truncated": len(selected) > MAX_LOCATORS, "attempts": history,
                    "attempts_truncated": len(rows) > 50, "pending": pending}

    @staticmethod
    def _fence_write(fence: ExitStack, session: str, lease: Callable[[str], AbstractContextManager[bool]]) -> None:
        # Enter last, after disk/proof checks. The outer ExitStack releases it only after SQLite commits.
        if not fence.enter_context(lease(session)):
            raise PracticeRefused("practice session is no longer active")

    @staticmethod
    def _draft_basis(current: CurrentScope, session: str, loc: Locator) -> str:
        proof = current.proof
        raw = json.dumps([session, proof.exam_id, proof.revision, proof.draft_id, proof.gate_id, proof.basis_hash,
                          _wire_locator(loc), loc.source.source_hash, loc.source.derivative_hash], sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def drafting_context(self, exam: str, body: Any, *, session: str,
                         session_lease: Callable[[str], AbstractContextManager[bool]]) -> dict[str, Any]:
        """Return one deliberately selected source excerpt for local authoring, not learner feedback."""
        if not isinstance(body, dict) or set(body) not in ({"revision", "locator"}, {"revision", "locator", "basis", "draft"}):
            raise PracticeRefused("invalid drafting context request")
        selected = body["locator"]
        if (not isinstance(selected, dict) or set(selected) != _LOCATOR_KEYS
                or not all(type(selected[k]) is int for k in ("start", "end", "part"))
                or not all(isinstance(selected[k], str) for k in ("material_id", "unit"))):
            raise PracticeRefused("choose an exact source chunk")
        with ExitStack() as fence, self.writer.transaction():
            current = self._current(exam, body["revision"])
            if self._set(current) is not None:
                raise PracticeRefused("this exam revision already has a question")
            match = next((loc for loc in _ordered_locators(current)[:MAX_LOCATORS]
                          if _wire_locator(loc) == selected), None)
            source = self._excerpt(match) if match is not None else None
            if match is None or source is None:
                raise PracticeRefused("drafting source is unavailable")
            basis = self._draft_basis(current, session, match)
            result = {"revision": current.proof.revision, "locator": _wire_locator(match),
                      "source_version": match.source.source_version, "basis": basis}
            if "draft" in body:
                if body["basis"] != basis:
                    raise PracticeRefused("drafting source changed")
                try:
                    draft = body["draft"]
                    if not isinstance(draft, str) or len(draft.encode("utf-8")) > 12_000:
                        raise ValueError
                    raw = parse_practice_json(draft)
                    if not isinstance(raw, dict) or set(raw) != {"question", "choices", "correct_choice", "explanation"}:
                        raise ValueError
                    choices = raw["choices"]
                    if not isinstance(choices, list) or any(
                        not isinstance(choice, str) or "\n" in choice or "\r" in choice
                        for choice in choices
                    ):
                        raise ValueError
                    # Trim without filtering: a missing entry would change the correct answer index.
                    submitted = {**raw, "choices": [choice.strip(_FORM_TRIM) for choice in choices],
                                 "locator": selected}
                    Practice.author(current, _parse_questions(current, submitted))
                    _encode_authored_questions(submitted)
                except (ValueError, RecursionError):
                    raise PracticeRefused("invalid question draft") from None
                result["draft"] = submitted
            else:
                result["excerpt"] = source
            self._fence_write(fence, session, session_lease)
            return result

    def author(self, exam: str, body: Any, *, session: str, session_alive: Callable[[str], bool],
              session_lease: Callable[[str], AbstractContextManager[bool]]) -> None:
        if not isinstance(body, dict) or "revision" not in body:
            raise PracticeRefused("invalid practice question")
        with ExitStack() as fence, self.writer.transaction():
            # The request may have queued after admission and outlived its UI session.
            if not session_alive(session):
                raise PracticeRefused("practice session is no longer active")
            current = self._current(exam, body["revision"])
            batch = "questions" in body
            if batch:
                incoming = body["questions"]
                if (set(body) != {"revision", "questions"} or not isinstance(incoming, list)
                        or not 2 <= len(incoming) <= MAX_MOCK_QUESTIONS):
                    raise PracticeRefused("invalid mock exam")
            else:
                incoming = [{k: v for k, v in body.items() if k != "revision"}]

            # A basis is transient, per question, and never part of the sealed set.
            if not all(isinstance(item, dict) for item in incoming):
                raise PracticeRefused("invalid practice question")
            clean = [{k: v for k, v in item.items() if k != "draft_basis"} for item in incoming]
            supplied = clean if batch else clean[0]
            parsed = _parse_questions(current, supplied)
            Practice.author(current, parsed)
            for item, question in zip(incoming, parsed, strict=True):
                if ("draft_basis" in item
                        and item["draft_basis"] != self._draft_basis(current, session, question.evidence)):
                    raise PracticeRefused("drafting source changed")
            if self._set(current) is not None:
                raise PracticeRefused("this exam revision already has a question")
            encoded = _encode_authored_questions(supplied)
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
                    "SELECT a.attempt_id, retry_of, selected_choice, outcome, x.results_json, "
                    "substr(p.question_json,1,1)='[' AS is_mock FROM practice_attempts a "
                    "JOIN practice_sets p ON p.id=a.set_id LEFT JOIN practice_question_results x ON x.attempt_id=a.attempt_id "
                    "WHERE a.attempt_id=? AND a.set_id=? AND window_digest=? AND submitted_at IS NOT NULL",
                    (previous, row["id"], _window_digest(window)),
                )
                if old is None:
                    raise PracticeRefused("retry requires a submitted attempt on this revision")
                state = replace(state, _attempts=(self._stored_attempt(old),))
            started, identity = state.start(current, retry_of=previous)
            visible = _prompts(identity, started.prompts(current, identity))
            self._fence_write(fence, session, session_lease)
            self.writer.insert(Owner.CATALOG, Actor.UI_USER, "practice_attempts", {
                "attempt_id": identity, "set_id": row["id"], "session_digest": digest,
                "window_digest": _window_digest(window), "retry_of": previous, "started_at": _stamp(),
            })
            return visible

    @staticmethod
    def _stored_results(row: Any) -> tuple[Result, ...]:
        encoded = row["results_json"]
        if bool(row["is_mock"]) != (encoded is not None):
            raise PracticeRefused("stored attempt results unavailable")
        if encoded is None:
            return (Result("Q1", row["selected_choice"], Outcome(row["outcome"])),)
        try:
            values = json.loads(encoded)
            if not isinstance(values, list) or not 2 <= len(values) <= MAX_MOCK_QUESTIONS:
                raise ValueError
            results = []
            for i, item in enumerate(values, 1):
                identifier = f"Q{i}"
                if not isinstance(item, dict) or item.get("question_id") != identifier:
                    raise ValueError
                choice, outcome = item["selected_choice"], Outcome(item["outcome"])
                if ((choice is None) != (outcome is Outcome.UNANSWERED)
                        or (choice is not None and (type(choice) is not int or not 0 <= choice < 8))):
                    raise ValueError
                results.append(Result(identifier, choice, outcome))
            return tuple(results)
        except (KeyError, TypeError, ValueError, RecursionError):
            raise PracticeRefused("stored attempt results unavailable") from None

    @classmethod
    def _stored_attempt(cls, row: Any) -> Attempt:
        return Attempt(row["attempt_id"], row["retry_of"],
                       cls._stored_results(row) if row["outcome"] is not None else None)

    def _row(self, exam: str, attempt: str, window: str) -> Any:
        _ids(exam, attempt)
        row = self.writer.query_one(
            "SELECT a.attempt_id, a.retry_of, a.session_digest, a.outcome, a.selected_choice, d.revision, "
            "p.draft_id, p.gate_id, p.question_json, x.results_json, substr(p.question_json,1,1)='[' AS is_mock "
            "FROM practice_attempts a JOIN practice_sets p ON p.id=a.set_id "
            "JOIN exam_scope_drafts d ON d.id=p.draft_id JOIN exams e ON e.id=d.exam_row_id "
            "LEFT JOIN practice_question_results x ON x.attempt_id=a.attempt_id "
            "WHERE a.attempt_id=? AND e.exam_id=? AND a.window_digest=?", (attempt, exam, _window_digest(window)),
        )
        if row is None:
            raise PracticeRefused("unknown attempt")
        return row

    def _feedback(self, current: CurrentScope, row: Any) -> list[dict[str, Any]]:
        state = replace(self._practice(current, row["question_json"]), _attempts=(self._stored_attempt(row),))
        try:
            items = state.feedback(current, row["attempt_id"])
        except ValueError:
            raise PracticeRefused("stored attempt results do not match the set") from None
        feedback = []
        for prompt, item in zip(state.prompts(current, row["attempt_id"]), items, strict=True):
            locator = _wire_locator(item.evidence)
            evidence = self._excerpt(item.evidence) if item.result.outcome is Outcome.WRONG else None
            feedback.append({"correct_choice": item.correct_choice, "explanation": item.explanation,
                             "locator": locator if evidence is not None else None, "evidence": evidence})
            if len(items) > 1:
                feedback[-1].update({"question_id": prompt.question_id, "question": prompt.text})
        return feedback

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
            details = self._feedback(current, row) if same and current is not None else None
            return self._result_wire(row, self._stored_results(row), details)

    @staticmethod
    def _result_wire(row: Any, results: tuple[Result, ...], details: list[dict[str, Any]] | None) -> dict[str, Any]:
        wire = {key: row[key] for key in ("attempt_id", "retry_of", "revision", "outcome")}
        if len(results) == 1:
            return {**wire, "selected_choice": results[0].selected_choice, "feedback": details[0] if details else None}
        return {**wire, "score": _score(results), "results": [_answer(answer) for answer in results],
                "feedback": details}

    def submit(self, exam: str, attempt: str, session: str, window: str, body: Any,
               *, session_alive: Callable[[str], bool],
              session_lease: Callable[[str], AbstractContextManager[bool]]) -> dict[str, Any]:
        if not isinstance(body, dict) or not (set(body) in ({"selected_choice"}, {"choices"})):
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
            prompts = state.prompts(current, attempt)
            if (len(prompts) == 1) != ("selected_choice" in body):
                raise PracticeRefused("answer format does not match the practice set")
            choices = {"Q1": body["selected_choice"]} if len(prompts) == 1 else body["choices"]
            if not isinstance(choices, dict):
                raise PracticeRefused("invalid answers")
            graded = state.submit(current, attempt, choices)
            attempts = graded.history()
            assert attempts and attempts[0].results is not None
            answers = attempts[0].results
            # Keep the legacy header for ordering/immutability. For a mock exam
            # the representative choice is not exposed or used for per-item marks.
            outcomes = {answer.outcome for answer in answers}
            outcome = (Outcome.WRONG if Outcome.WRONG in outcomes else
                       Outcome.UNANSWERED if Outcome.UNANSWERED in outcomes else Outcome.CORRECT)
            representative = next((answer.selected_choice for answer in answers if answer.selected_choice is not None),
                                  None) if outcome is not Outcome.UNANSWERED else None
            # The writer transaction serializes this watermark across windows and revisions.
            # It records submission order even when the host clock ties or moves backwards.
            latest = self.writer.query_one("SELECT MAX(submitted_at) AS stamp FROM practice_attempts WHERE submitted_at IS NOT NULL")
            stamp = _stamp()
            if latest is not None and latest["stamp"] is not None and stamp <= latest["stamp"]:
                stamp = (datetime.fromisoformat(latest["stamp"]) + timedelta(microseconds=1)).isoformat(timespec="microseconds")
            self._fence_write(fence, session, session_lease)
            self.writer.update(Owner.CATALOG, Actor.UI_USER, "practice_attempts", {"attempt_id": attempt},
                               {"selected_choice": representative, "outcome": outcome.value, "submitted_at": stamp})
            if len(answers) > 1:
                self.writer.insert(Owner.CATALOG, Actor.UI_USER, "practice_question_results", {
                    "attempt_id": attempt, "results_json": json.dumps([_answer(item) for item in answers], separators=(",", ":")),
                })
            saved = self._result_wire({**dict(row), "outcome": outcome.value}, answers, None)
        # A fresh result read checks current scope without extending the short write lease.
        return self.result(exam, attempt, window) if session_alive(session) else saved
