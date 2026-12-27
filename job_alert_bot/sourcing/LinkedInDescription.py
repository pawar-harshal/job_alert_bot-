"""
Fetches the FULL description of a LinkedIn job -- carefully.

Why this module exists: asking jobspy to fetch every description made
LinkedIn rate-limit (429) this server's cloud IP, so full descriptions were
switched off -- and with only a short preview, senior jobs slipped through
and good jobs were dropped for "no keywords".

How this avoids that:
  * Called only for jobs that are NEW and already passed the cheap title +
    location filters (a handful per run, not ~300).
  * Capped per run (linkedin_desc_max_per_run), with a random delay between
    requests.
  * Every description is cached forever -- never fetched twice.
  * On the first sign of blocking (429/403/999 or a login wall) it STOPS
    for the rest of the run and refuses to try again for
    linkedin_block_cooldown_minutes, instead of hammering a blocked IP.
  * It never raises: any failure just returns None, and the pipeline flags
    the job "description unavailable" rather than guessing.

Uses LinkedIn's public guest job-posting page (no login, no account).
"""
import random
import re
import time

import requests

from job_alert_bot.dedupe.Cache import Cache, now_ts
from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("sourcing.LinkedInDescription")

_GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
_BLOCK_STATUSES = (429, 403, 999)
_BLOCKED_UNTIL_KEY = "linkedin_blocked_until"
_JOB_ID_RE = re.compile(r"(\d{8,})(?:[/?#]|$)")


def extract_job_id(job_url: str):
    """Pulls the numeric LinkedIn job ID out of a job URL (both the old
    /jobs/view/123456789 and the newer /jobs/view/title-at-company-123456789)."""
    if not job_url or "linkedin.com" not in job_url:
        return None
    path = job_url.split("?")[0].rstrip("/")
    m = _JOB_ID_RE.search(path + "/")
    return m.group(1) if m else None


def parse_description(html: str):
    """Extracts the description text from the guest posting HTML, or None."""
    if not html:
        return None
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # bs4 ships with python-jobspy, so this is just a guard
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\s+", " ", text).strip()
        return text or None

    soup = BeautifulSoup(html, "html.parser")
    node = (
        soup.select_one("div.show-more-less-html__markup")
        or soup.select_one("div.description__text")
        or soup.select_one("section.show-more-less-html")
    )
    if node is None:
        return None
    for br in node.find_all("br"):
        br.replace_with("\n")
    text = node.get_text(separator="\n")
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text or None


class LinkedInDescriptionFetcher:
    """One instance per run -- holds the per-run counters."""

    def __init__(self, cache: Cache):
        self._cache = cache
        self._fetched_this_run = 0
        self._blocked_this_run = False
        self._last_request_at = 0.0

    def _in_cooldown(self) -> bool:
        raw = self._cache.get_meta(_BLOCKED_UNTIL_KEY)
        try:
            return raw is not None and now_ts() < float(raw)
        except ValueError:
            return False

    def _start_cooldown(self):
        self._blocked_this_run = True
        until = now_ts() + Configuration.LINKEDIN_BLOCK_COOLDOWN_MINUTES * 60
        self._cache.set_meta(_BLOCKED_UNTIL_KEY, str(until))
        log.warning(
            "LinkedIn looks like it is blocking requests -- pausing description fetches for %d minute(s).",
            Configuration.LINKEDIN_BLOCK_COOLDOWN_MINUTES,
        )

    def get(self, job_key: str, job_url: str):
        """Returns the full description text, or None (never raises)."""
        cached = self._cache.get_description(job_key)
        if cached:
            return cached

        if not Configuration.LINKEDIN_DESC_FETCH_ENABLED:
            return None
        if self._blocked_this_run or self._in_cooldown():
            return None
        if self._fetched_this_run >= Configuration.LINKEDIN_DESC_MAX_PER_RUN:
            log.info("LinkedIn description cap (%d) reached for this run.", Configuration.LINKEDIN_DESC_MAX_PER_RUN)
            return None

        job_id = extract_job_id(job_url)
        if not job_id:
            return None

        # polite, randomised spacing between requests
        wait = random.uniform(Configuration.LINKEDIN_DESC_DELAY_MIN_SECONDS, Configuration.LINKEDIN_DESC_DELAY_MAX_SECONDS)
        elapsed = time.time() - self._last_request_at
        if self._last_request_at and elapsed < wait:
            time.sleep(wait - elapsed)

        self._fetched_this_run += 1
        self._last_request_at = time.time()
        try:
            resp = requests.get(_GUEST_URL.format(job_id=job_id), headers=_HEADERS, timeout=15)
        except requests.RequestException as exc:
            log.warning("LinkedIn description request failed for job %s: %s", job_id, exc)
            return None

        if resp.status_code in _BLOCK_STATUSES:
            self._start_cooldown()
            return None
        if resp.status_code != 200:
            log.warning("LinkedIn description request for job %s returned HTTP %s.", job_id, resp.status_code)
            return None

        text = parse_description(resp.text)
        if not text:
            # 200 but no description block usually means a login/captcha wall
            if "authwall" in resp.text.lower() or "sign in" in resp.text.lower()[:3000]:
                self._start_cooldown()
            else:
                log.warning("LinkedIn description page for job %s had no description block.", job_id)
            return None

        self._cache.put_description(job_key, text)
        return text
