"""Pure local practice transitions. A trusted caller supplies fresh confirmed scope.

The pre-submit projection is Prompt only. After submit project Result and Feedback
explicitly; do not serialize internal source pins, Practice or ScopeProof to a client. The persistence adapter must resolve the
latest confirmation and COMPLETE source indexes and apply each transition in
one transaction. This module neither issues human approval nor reads evidence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from uuid import uuid4

from syllva.domain.errors import SyllvaError

_SHA256 = re.compile(r"[0-9a-f]{64}")
_BOUNDS = {"PAGE": (1, 1_000_000), "SECOND": (0, 359_999)}


class PracticeRefused(SyllvaError):
    code = "PRACTICE_REFUSED"


def _int(value: object, low: int, high: int = 2**63 - 1) -> bool:
    return type(value) is int and low <= value <= high


def _label(value: object, max_length: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= max_length and bool(value.strip())


def _hash(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _source_hash(value: object) -> bool:
    return isinstance(value, str) and _hash(value.removeprefix("sha256:"))


@dataclass(frozen=True)
class SourcePin:
    material_id: str
    source_row_id: int
    source_version: int
    source_hash: str
    derivative_id: int
    derivative_hash: str

    def __post_init__(self) -> None:
        if (not _label(self.material_id, 80)
                or not all(_int(n, 1) for n in (self.source_row_id, self.source_version, self.derivative_id))
                or not _source_hash(self.source_hash) or not _hash(self.derivative_hash)):
            raise PracticeRefused("invalid source identity")


@dataclass(frozen=True)
class Locator:
    source: SourcePin
    unit: str
    start: int
    end: int
    part: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, SourcePin) or not isinstance(self.unit, str) or self.unit not in _BOUNDS:
            raise PracticeRefused("invalid source locator")
        low, high = _BOUNDS[self.unit]
        if (not _int(self.start, low, high) or not _int(self.end, self.start, high)
                or (self.part is not None and not _int(self.part, 1))):
            raise PracticeRefused("invalid source locator")

    def contains(self, other: Locator) -> bool:
        return (self.source == other.source and self.unit == other.unit
                and self.start <= other.start <= other.end <= self.end)


@dataclass(frozen=True)
class ScopeProof:
    """Latest exact confirmation, not a draft or a client-supplied boolean."""

    exam_id: str
    course_key: str
    draft_id: int
    revision: int
    gate_id: int
    basis_hash: str
    ranges: tuple[Locator, ...]

    def __post_init__(self) -> None:
        if (not _label(self.exam_id, 124) or not _label(self.course_key, 120)
                or not _int(self.draft_id, 1) or not _int(self.revision, 1)
                or not _int(self.gate_id, 1) or not _hash(self.basis_hash)
                or not isinstance(self.ranges, tuple) or not 1 <= len(self.ranges) <= 12
                or not all(isinstance(r, Locator) and r.part is None for r in self.ranges)
                or len(set(self.ranges)) != len(self.ranges)):
            raise PracticeRefused("invalid confirmed scope")


@dataclass(frozen=True)
class CurrentScope:
    """Trusted projection of fresh DB rows and verified COMPLETE chunk indexes."""

    proof: ScopeProof
    indexed_locators: frozenset[Locator]

    def __post_init__(self) -> None:
        if (not isinstance(self.proof, ScopeProof) or not isinstance(self.indexed_locators, frozenset)
                or not all(isinstance(item, Locator) and item.part is not None for item in self.indexed_locators)):
            raise PracticeRefused("invalid indexed scope")


@dataclass(frozen=True)
class Prompt:
    question_id: str
    text: str
    choices: tuple[str, ...]


@dataclass(frozen=True)
class AuthoredQuestion:
    """Private author input. The prompt is the entire pre-submission projection."""

    prompt: Prompt
    correct_choice: int = field(repr=False)
    explanation: str = field(repr=False)
    evidence: Locator = field(repr=False)

    def __post_init__(self) -> None:
        p = self.prompt
        if (not isinstance(p, Prompt) or not _label(p.question_id, 80) or not _label(p.text, 2_000)
                or not isinstance(p.choices, tuple) or not 2 <= len(p.choices) <= 8
                or not all(_label(choice, 500) for choice in p.choices)
                or len(set(p.choices)) != len(p.choices)
                or not _int(self.correct_choice, 0, len(p.choices) - 1)
                or not _label(self.explanation, 3_000) or not isinstance(self.evidence, Locator)
                or self.evidence.part is None):
            raise PracticeRefused("invalid authored question")


class Outcome(str, Enum):
    UNANSWERED = "UNANSWERED"
    WRONG = "WRONG"
    CORRECT = "CORRECT"


@dataclass(frozen=True)
class Result:
    question_id: str
    selected_choice: int | None
    outcome: Outcome


@dataclass(frozen=True)
class Feedback:
    result: Result
    correct_choice: int
    explanation: str
    evidence: Locator


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    retry_of: str | None
    results: tuple[Result, ...] | None = None


@dataclass(frozen=True)
class Practice:
    """One manual set and its independent attempts; pure replacement, no I/O."""

    _proof: ScopeProof = field(repr=False)
    _questions: tuple[AuthoredQuestion, ...] = field(repr=False)
    _attempts: tuple[Attempt, ...] = field(default=(), repr=False)

    @classmethod
    def author(cls, current: CurrentScope | None, questions: tuple[AuthoredQuestion, ...]) -> Practice:
        if (not isinstance(questions, tuple) or not 1 <= len(questions) <= 20
                or not all(isinstance(q, AuthoredQuestion) for q in questions)
                or len({q.prompt.question_id for q in questions}) != len(questions)):
            raise PracticeRefused("invalid practice set")
        if not isinstance(current, CurrentScope):
            raise PracticeRefused("current confirmed scope is unavailable")
        state = cls(current.proof, questions)
        state._require_current(current)
        return state

    def _require_current(self, current: CurrentScope | None) -> None:
        if not isinstance(current, CurrentScope) or current.proof != self._proof:
            raise PracticeRefused("current confirmed scope is unavailable")
        for q in self._questions:
            if (q.evidence not in current.indexed_locators
                    or not any(r.contains(q.evidence) for r in current.proof.ranges)):
                raise PracticeRefused("selected evidence is outside the current confirmed scope")

    def _attempt(self, attempt_id: str) -> Attempt:
        for attempt in self._attempts:
            if attempt.attempt_id == attempt_id:
                return attempt
        raise PracticeRefused("unknown attempt")

    def history(self) -> tuple[Attempt, ...]:
        """Historical effort only, with no answer key, explanation or evidence."""
        return self._attempts

    def start(self, current: CurrentScope | None, *, retry_of: str | None = None) -> tuple[Practice, str]:
        self._require_current(current)
        if retry_of is not None and self._attempt(retry_of).results is None:
            raise PracticeRefused("retry requires a submitted attempt")
        if len(self._attempts) >= 1_000:
            raise PracticeRefused("attempt limit reached for this set")
        attempt_id = uuid4().hex
        if any(a.attempt_id == attempt_id for a in self._attempts):
            raise PracticeRefused("attempt identity collision")
        return replace(self, _attempts=(*self._attempts, Attempt(attempt_id, retry_of))), attempt_id

    def prompts(self, current: CurrentScope | None, attempt_id: str) -> tuple[Prompt, ...]:
        self._require_current(current)
        self._attempt(attempt_id)
        return tuple(q.prompt for q in self._questions)

    def submit(self, current: CurrentScope | None, attempt_id: str,
               choices: Mapping[str, int | None]) -> Practice:
        self._require_current(current)
        attempt = self._attempt(attempt_id)
        if attempt.results is not None:
            raise PracticeRefused("attempt already submitted")
        if not isinstance(choices, Mapping):
            raise PracticeRefused("invalid answers")
        selected = dict(choices)
        if set(selected) - {q.prompt.question_id for q in self._questions}:
            raise PracticeRefused("unknown question")
        results = []
        for q in self._questions:
            pick = selected.get(q.prompt.question_id)
            if pick is not None and not _int(pick, 0, len(q.prompt.choices) - 1):
                raise PracticeRefused("invalid answer choice")
            outcome = Outcome.UNANSWERED if pick is None else (
                Outcome.CORRECT if pick == q.correct_choice else Outcome.WRONG)
            results.append(Result(q.prompt.question_id, pick, outcome))
        submitted = replace(attempt, results=tuple(results))
        return replace(self, _attempts=tuple(
            submitted if a.attempt_id == attempt_id else a for a in self._attempts))

    def feedback(self, current: CurrentScope | None, attempt_id: str) -> tuple[Feedback, ...]:
        self._require_current(current)
        results = self._attempt(attempt_id).results
        if results is None:
            raise PracticeRefused("submit the attempt before requesting feedback")
        return tuple(Feedback(result, q.correct_choice, q.explanation, q.evidence)
                     for result, q in zip(results, self._questions, strict=True))
