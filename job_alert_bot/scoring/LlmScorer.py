"""
LLM scoring of ONE job against the candidate profile (data/profile.txt).

The cheap regex filters remove obvious misses first; this step reads the
real title + description and returns a structured verdict:

    {
      "min_years": 0-15 or null,     # minimum experience the job asks for
      "seniority": "intern|entry|junior|mid|senior|lead",
      "match_score": 0-100,          # fit for THIS candidate
      "reason": "one short line"
    }

Design rules:
  * One verdict per job, cached forever (dedupe/Cache.py) -- the LLM is
    never asked twice about the same job.
  * Never raises. No API key, an API failure, or unparsable output all
    return None, and the pipeline falls back to the regex filters. The LLM
    never silently blocks a run.
  * temperature 0 and a strict JSON-only instruction for repeatable output.
"""
import json
import re

from job_alert_bot.dedupe.Cache import Cache
from job_alert_bot.utils import Configuration
from job_alert_bot.utils.LlmClient import LlmNotConfigured, call_llm
from job_alert_bot.utils.Logger import get_logger

log = get_logger("scoring.LlmScorer")

_VALID_SENIORITY = {"intern", "entry", "junior", "mid", "senior", "lead"}

_SYSTEM = (
    "You screen job postings for one specific candidate. You are strict and literal. "
    "Reply with ONE JSON object and nothing else -- no markdown, no commentary."
)

_USER_TEMPLATE = """CANDIDATE PROFILE
{profile}

JOB POSTING
Title: {title}
Company: {company}
Location: {location}
Description:
{description}

Return exactly this JSON object:
{{
  "min_years": <integer minimum years of experience the job asks for overall, or null if it states none>,
  "seniority": "<one of: intern, entry, junior, mid, senior, lead>",
  "match_score": <integer 0-100: how well this job fits the candidate, considering stack, level and role type>,
  "reason": "<one short sentence, max 20 words>"
}}

Rules:
- min_years is the OVERALL minimum the posting asks for (use the highest overall requirement, not a per-skill number). A range like "2-4 years" means 2.
- "0-1 years", "fresher" or "entry level" mean min_years 0 and seniority entry/junior.
- If the posting asks for 3 or more years, seniority is mid or higher and match_score must be below 50.
- Senior/lead/manager/architect roles, internships, and roles outside the candidate's stack score below 40.
- Do not invent requirements that are not in the text."""


def _load_profile() -> str:
    try:
        with open(Configuration.PROFILE_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception as exc:
        log.warning("Could not read candidate profile at '%s': %s", Configuration.PROFILE_PATH, exc)
        return ""


_PROFILE = None


def _extract_json(text: str):
    if not text:
        return None
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None
    return None


def parse_verdict(text: str):
    """Validates/normalises the model's reply. Returns a clean dict or None."""
    data = _extract_json(text)
    if not isinstance(data, dict):
        return None

    try:
        score = int(round(float(data.get("match_score"))))
    except (TypeError, ValueError):
        return None
    score = max(0, min(100, score))

    min_years = data.get("min_years")
    try:
        min_years = None if min_years is None else max(0, min(30, int(round(float(min_years)))))
    except (TypeError, ValueError):
        min_years = None

    seniority = str(data.get("seniority") or "").strip().lower()
    if seniority not in _VALID_SENIORITY:
        seniority = "mid" if (min_years or 0) >= 3 else "junior"

    reason = str(data.get("reason") or "").strip().replace("\n", " ")[:160]
    return {"min_years": min_years, "seniority": seniority, "match_score": score, "reason": reason}


def score_job(row: dict, job_key: str, cache: Cache):
    """Returns a verdict dict (see module docstring) or None if unavailable."""
    global _PROFILE

    if not Configuration.LLM_SCORING_ENABLED or not Configuration.LLM_API_KEY:
        return None

    has_description = bool((row.get("description") or "").strip())

    # A title-only verdict is a guess: never reuse or store it, so the job
    # gets a proper read if its description turns up later.
    if has_description:
        cached = cache.get_verdict(job_key)
        if cached:
            return cached

    if _PROFILE is None:
        _PROFILE = _load_profile()

    description = (row.get("description") or "").strip()
    description = description[: Configuration.MAX_DESCRIPTION_CHARS_FOR_LLM] or "(no description available -- judge from the title only)"

    messages = [
        {"role": "system", "content": _SYSTEM},
        {
            "role": "user",
            "content": _USER_TEMPLATE.format(
                profile=_PROFILE,
                title=row.get("title") or "",
                company=row.get("company") or "",
                location=row.get("location") or "",
                description=description,
            ),
        },
    ]

    try:
        reply = call_llm(messages, temperature=0, max_tokens=250)
    except LlmNotConfigured:
        return None
    except Exception as exc:
        log.warning("LLM scoring failed for '%s' @ '%s', falling back to rule-based filters: %s", row.get("title"), row.get("company"), exc)
        return None

    verdict = parse_verdict(reply)
    if verdict is None:
        log.warning("LLM returned an unparsable verdict for '%s' @ '%s': %.200s", row.get("title"), row.get("company"), reply)
        return None

    if has_description:
        cache.put_verdict(job_key, verdict)
    return verdict


def decide(verdict: dict, no_description: bool = False):
    """Applies the thresholds to a verdict. Returns (alert: bool, why: str).
    With no description the model only saw the title, so a higher score is required."""
    min_score = Configuration.MIN_MATCH_SCORE_NO_DESC if no_description else Configuration.MIN_MATCH_SCORE
    if verdict["seniority"] in ("senior", "lead"):
        return False, f"LLM: {verdict['seniority']} role -- {verdict['reason']}"
    if verdict["min_years"] is not None and verdict["min_years"] > Configuration.MAX_EXPERIENCE_YEARS:
        return False, f"LLM: needs {verdict['min_years']}+ yrs -- {verdict['reason']}"
    if verdict["match_score"] < min_score:
        return False, f"LLM: match {verdict['match_score']} < {min_score} -- {verdict['reason']}"
    return True, f"LLM: match {verdict['match_score']} -- {verdict['reason']}"
