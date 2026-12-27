"""
Experience filter: keeps a job if the minimum years mentioned is <=
Configuration.MAX_EXPERIENCE_YEARS, or if no experience requirement could
be found in the description at all (kept, flagged as "not specified").

This is the cheap, rule-based first pass. When the LLM scorer is enabled
(scoring/LlmScorer.py) it makes the final call; this module is also the
fallback if the LLM is unavailable.

Improvements over the first version:
  * En/em dashes ("5–8 years") and "to" ranges are understood.
  * Number words ("five years") are understood.
  * "yrs", "yr", "years'" and "years of experience" are understood.
  * A number only counts when the word "experience"/"exp" (or a typical
    phrase like "minimum", "at least", "required") appears near it, so
    "founded 10 years ago" or "last 3 years" are ignored.
  * Returns BOTH the lowest and highest requirement found, for the alert.

Needs the FULL job description to work well -- a short preview usually
has no experience line at all; the pipeline fetches the full description
first for LinkedIn jobs that passed the cheap filters.
"""
import re

from job_alert_bot.utils import Configuration

_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12,
}
_WORD_RE = "|".join(_WORDS)
_NUM = rf"(\d{{1,2}}(?:\.\d)?|{_WORD_RE})"
_YEARS = r"(?:years?|yrs?|yr)"
_SEP = r"(?:-|to|and)"

_RANGE = re.compile(rf"{_NUM}\s*\+?\s*{_SEP}\s*{_NUM}\s*\+?\s*{_YEARS}", re.IGNORECASE)
_PLUS = re.compile(rf"{_NUM}\s*\+\s*{_YEARS}", re.IGNORECASE)
_MIN = re.compile(rf"(?:minimum|min\.?|at least|atleast|over|more than)\s*(?:of\s*)?{_NUM}\s*\+?\s*{_YEARS}", re.IGNORECASE)
_PLAIN = re.compile(rf"{_NUM}\s*{_YEARS}", re.IGNORECASE)

_CONTEXT_WORDS = re.compile(r"experience|exp\b|expertise|hands[- ]on|proficien|required|requirement|must|minimum|at least", re.IGNORECASE)
_CONTEXT_WINDOW = 70  # characters either side of the number


def _to_int(token: str):
    token = token.lower()
    if token in _WORDS:
        return _WORDS[token]
    try:
        return int(float(token))
    except ValueError:
        return None


def _normalise(text: str) -> str:
    return (
        text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
        .replace("\u00a0", " ")
    )


_PAST_WORDS = re.compile(r"(?:last|past|next|previous|ago|since)\s*$", re.IGNORECASE)


def extract_requirements(description: str, need_context: bool = True):
    """Returns (lowest_min, highest_min) of the 'years required' statements
    found near experience wording, or (None, None) if there are none.

    need_context=False is used for job TITLES ("... Mumbai - 0-3Yrs"),
    where there is no surrounding sentence to check."""
    if not description:
        return None, None

    text = _normalise(description)
    mins = []

    def _near_experience(m):
        start = max(0, m.start() - _CONTEXT_WINDOW)
        end = min(len(text), m.end() + _CONTEXT_WINDOW)
        return bool(_CONTEXT_WORDS.search(text[start:end]))

    taken = []  # spans already consumed by a more specific pattern

    def _overlaps(m):
        return any(m.start() < e and s < m.end() for s, e in taken)

    for pattern, uses_two in ((_RANGE, True), (_MIN, False), (_PLUS, False), (_PLAIN, False)):
        for m in pattern.finditer(text):
            if _overlaps(m):
                continue
            if need_context and not _near_experience(m):
                continue
            if _PAST_WORDS.search(text[max(0, m.start() - 14):m.start()]):
                continue
            first = _to_int(m.group(1))
            if first is None:
                continue
            taken.append((m.start(), m.end()))
            mins.append(first)

    if not mins:
        return None, None
    return min(mins), max(mins)


def extract_min_years(description: str):
    """Kept for compatibility: the lowest 'minimum years' number found."""
    return extract_requirements(description)[0]


def passes(row: dict):
    """Returns (passes: bool, note: str)."""
    low, high = extract_requirements(row.get("description") or "")
    if low is None:
        # Titles often carry it: "Software Engineer - Mumbai - 0-3Yrs"
        low, high = extract_requirements(row.get("title") or "", need_context=False)

    if low is None:
        return True, "experience not specified"
    if low <= Configuration.MAX_EXPERIENCE_YEARS:
        return True, f"~{low}+ yrs required"
    return False, f"~{low}+ yrs required (too senior)"
