"""
Title filter: drops a job outright if its TITLE signals the wrong level or
the wrong kind of role -- checked against the title only, never the
description, so a description that merely mentions "mentoring senior
stakeholders" isn't wrongly dropped.

Matching is by WHOLE WORD / phrase (not plain substring), so "sr" does not
fire inside another word and "lead" does not fire inside "leader-board".
Two sources are combined:
  * BUILT_IN_EXCLUDES below -- seniority and level markers that should
    always be dropped for a ~1-2 year profile, so this works even if
    config.ini's list is short.
  * exclude_title_keywords / extra_exclude_title_keywords from config.ini.

Level suffix patterns ("Engineer II", "SDE-3", "Developer 3") are caught
by a regex, because they are written in many different ways.
"""
import re

from job_alert_bot.utils import Configuration

BUILT_IN_EXCLUDES = [
    # seniority
    "senior", "sr", "lead", "principal", "staff", "manager", "architect",
    "head", "director", "vp", "vice president", "distinguished", "fellow",
    "team lead", "tech lead", "technical lead", "engineering manager",
    # level not for this profile
    "intern", "internship", "trainee", "apprentice", "fresher batch",
    # clearly different roles
    "data scientist", "devops", "dev ops", "sre", "site reliability",
    "qa", "tester", "sdet", "support engineer", "sales", "recruiter",
]

# "Engineer II", "SDE-3", "Developer 3", "Software Engineer IV", "SDE III"
_LEVEL_SUFFIX = re.compile(
    r"\b(?:sde|swe|engineer|developer|programmer)\s*[-–]?\s*(?:ii|iii|iv|v|2|3|4|5)\b",
    re.IGNORECASE,
)


def _compile(keyword: str):
    kw = keyword.strip().lower()
    if not kw:
        return None
    # whole-word match; a trailing "." in the keyword (e.g. "sr.") is optional
    kw = kw.rstrip(".")
    return re.compile(r"(?<![a-z0-9])" + re.escape(kw) + r"\.?(?![a-z0-9])", re.IGNORECASE)


def _patterns():
    words = list(BUILT_IN_EXCLUDES) + list(Configuration.EXCLUDE_TITLE_KEYWORDS) + list(
        getattr(Configuration, "EXTRA_EXCLUDE_TITLE_KEYWORDS", [])
    )
    seen, patterns = set(), []
    for w in words:
        key = w.strip().lower().rstrip(".")
        if not key or key in seen:
            continue
        seen.add(key)
        pat = _compile(w)
        if pat is not None:
            patterns.append((key, pat))
    return patterns


_PATTERNS = None


def passes(row: dict):
    """Returns (passes: bool, reason: str)."""
    global _PATTERNS
    if _PATTERNS is None:
        _PATTERNS = _patterns()

    title = (row.get("title") or "")

    for key, pat in _PATTERNS:
        if pat.search(title):
            return False, f"excluded title match: '{key}'"

    if _LEVEL_SUFFIX.search(title):
        return False, "excluded title match: level II/III or higher"

    return True, ""
