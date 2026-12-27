"""
Runs the filters and gives a verdict per job. Each individual filter lives
in its own module (Location.py, Title.py, Stack.py, Experience.py) so any
one of them can be changed or tested without touching the others.

The pipeline runs them in two groups, because the second group needs the
job's full description and fetching that costs a request:

    cheap_filters(row)    -- location + title; need no description
    content_filters(row)  -- stack + experience; need the description

should_alert() runs both groups (kept for callers that don't care about
the split).
"""
from job_alert_bot.filtering import Experience, Location, Stack, Title
from job_alert_bot.utils.Logger import get_logger

log = get_logger("filtering")


def cheap_filters(row: dict):
    """Location + title. Returns (passes: bool, reason: str)."""
    if not Location.passes(row):
        return False, "location not in Mumbai area / not remote"

    title_ok, title_reason = Title.passes(row)
    if not title_ok:
        return False, title_reason

    return True, ""


def content_filters(row: dict):
    """Stack + experience (need the description).
    Returns (passes: bool, reason: str, experience_note: str)."""
    stack_ok, stack_reason = Stack.passes(row)
    if not stack_ok:
        return False, stack_reason, ""

    exp_ok, exp_note = Experience.passes(row)
    if not exp_ok:
        return False, exp_note, ""

    return True, stack_reason, exp_note


def should_alert(row: dict):
    """
    Runs all filters against one job (a plain dict, as yielded by a
    sourcing module). Returns (passes: bool, reason: str, experience_note: str).
    """
    ok, reason = cheap_filters(row)
    if not ok:
        return False, reason, ""
    return content_filters(row)
