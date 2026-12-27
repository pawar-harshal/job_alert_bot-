"""
Stack filter: keeps a job if it mentions at least one core or adaptable
technology, and hard-drops it if it lists .NET/C++/C# as a requirement.

Improvements over plain substring matching:
  * Keywords match as whole words, so "java" no longer matches inside
    "javascript" and "react" does not match "reactive".
  * If the job has NO usable description (only a title or a short preview
    -- common for LinkedIn), it is NOT rejected for "no keywords". It
    passes with a flag so the later description fetch / LLM scoring step
    can decide, instead of silently losing good jobs.
"""
import re

from job_alert_bot.utils import Configuration

# Anything shorter than this is treated as "no real description".
MIN_USABLE_DESCRIPTION_CHARS = 250

_ROLE_WORDS = re.compile(r"engineer|developer|programmer|sde|swe|software|full[- ]?stack|backend|back[- ]end|ai\b|ml\b", re.IGNORECASE)


def _word_pattern(keyword: str):
    kw = keyword.strip().lower()
    if not kw:
        return None
    # allow . + # inside keywords (.net, c++, node.js) -- only alnum counts as a word char
    return re.compile(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", re.IGNORECASE)


_INCLUDE = None
_EXCLUDE = None


def _load():
    global _INCLUDE, _EXCLUDE
    if _INCLUDE is None:
        _INCLUDE = [(k.strip().lower(), _word_pattern(k)) for k in Configuration.ALL_INCLUDE_KEYWORDS if k.strip()]
        _EXCLUDE = [(k.strip().lower(), _word_pattern(k)) for k in Configuration.EXCLUDE_STACK_KEYWORDS if k.strip()]


def has_usable_description(row: dict) -> bool:
    return len((row.get("description") or "").strip()) >= MIN_USABLE_DESCRIPTION_CHARS


def matched_keywords(row: dict) -> list:
    _load()
    text = f"{row.get('title') or ''} {row.get('description') or ''}"
    return [k for k, pat in _INCLUDE if pat and pat.search(text)]


def passes(row: dict):
    """Returns (passes: bool, reason: str)."""
    _load()
    text = f"{row.get('title') or ''} {row.get('description') or ''}"

    for k, pat in _EXCLUDE:
        if pat and pat.search(text):
            return False, f"excluded stack match: '{k}'"

    hits = matched_keywords(row)
    if hits:
        return True, f"matched: {', '.join(hits[:4])}"

    if not has_usable_description(row) and _ROLE_WORDS.search(row.get("title") or ""):
        return True, "description unavailable -- judged on title"

    return False, "no matching stack keywords"
