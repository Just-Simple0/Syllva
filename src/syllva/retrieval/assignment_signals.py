"""Shared pure assignment signals for filtering study evidence."""

from __future__ import annotations

import re
import unicodedata

# Strong assignment vocabulary: Latin words match on word boundaries, Hangul by substring.
_STRONG_LATIN = (
    r"assignments?", r"homework", r"hw\s?\d+", r"deliverables?", r"due(?!\s+to\b)", r"deadlines?", r"submit(?:ted|ting|s)?",
    r"submission", r"upload(?:ed|ing|s)?", r"hand[\s\-]?in", r"hand[\s\-]?out\s+(?:the\s+)?report",
    r"turn[\s\-]?in", r"problem\s+set", r"lab\s+report", r"term\s+project", r"grading\s+criteria",
)
_STRONG_HANGUL = ("과제", "숙제", "제출", "마감", "기한", "업로드", "레포트", "리포트", "보고서", "배점", "채점 기준", "평가 기준")
_LATIN = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(_STRONG_LATIN) + r")(?![A-Za-z0-9])", re.IGNORECASE)
_HANGUL = re.compile("|".join(re.escape(word) for word in _STRONG_HANGUL))

def canonical_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "Co", "Cn"))


def has_strong_assignment_signal(text: str) -> bool:
    canonical = canonical_text(text)
    return bool(_LATIN.search(canonical) or _HANGUL.search(canonical))
