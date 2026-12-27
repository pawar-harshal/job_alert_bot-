"""
SQLite-backed dedupe store.

Fixes a real bug found in an earlier version: that version only checked
"have we seen this job?" against the database, which is only written to
AFTER a whole run finishes. So if the SAME posting turned up under two
different search terms in one run (common -- e.g. a role matches both
"AI Engineer" and "GenAI Developer"), it got queued twice into that run's
digest. Store.is_new() here also checks an in-memory "seen this run" set,
so a job is only ever queued once per run, in addition to never repeating
across runs.
"""
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("dedupe.Store")


def make_job_key(row: dict) -> str:
    """Stable dedupe key -- prefers the job's own URL; falls back to
    site+company+title so a dedupe check never crashes on a missing URL."""
    url = (row.get("job_url") or "").strip()
    if url:
        return url
    return f"{row.get('site','')}|{row.get('company','')}|{row.get('title','')}"


_COMPANY_NOISE = re.compile(
    r"\b(?:pvt|private|ltd|limited|llp|inc|incorporated|corp|corporation|technologies|technology|solutions|software|services|india|co)\b\.?",
    re.IGNORECASE,
)
_TITLE_NOISE = re.compile(r"\b(?:hiring|urgent|opening|immediate|joiners?|wfh|remote|hybrid|apply now)\b", re.IGNORECASE)


def _clean(text: str) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def make_fingerprint(row: dict) -> str:
    """Site-independent identity of a posting: company + title + city.
    The same role on LinkedIn and Indeed, a repost with a new job ID, or
    the same job listed twice all collapse to ONE fingerprint. Returns ""
    when there is not enough information to fingerprint safely (so two
    unknown-company rows are never merged by mistake)."""
    company = _clean(_COMPANY_NOISE.sub(" ", row.get("company") or ""))
    title = _clean(_TITLE_NOISE.sub(" ", re.sub(r"\([^)]*\)", " ", row.get("title") or "")))
    city = _clean((row.get("location") or "").split(",")[0])
    if not company or not title:
        return ""
    return f"{company}|{title}|{city}"


class Store:
    def __init__(self, db_path):
        try:
            self._conn = sqlite3.connect(db_path)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_jobs (
                    job_key TEXT PRIMARY KEY,
                    title TEXT,
                    company TEXT,
                    site TEXT,
                    first_seen_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._conn.commit()
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_fingerprints (
                    fingerprint TEXT PRIMARY KEY,
                    first_seen_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._conn.commit()
        except Exception as exc:
            log.error("Failed to open/initialize dedupe database at '%s': %s", db_path, exc)
            raise
        self._seen_fingerprints_this_run = set()
        # In-run cache -- see module docstring for why this exists
        # alongside the persistent table.
        self._seen_this_run = set()

    def is_new(self, job_key: str, fingerprint: str = "") -> bool:
        """True only if neither the job's URL key NOR its site-independent
        fingerprint (company + title + city) has been seen -- this run, or
        in the last REPOST_WINDOW_DAYS days."""
        if job_key in self._seen_this_run:
            return False
        cur = self._conn.execute("SELECT 1 FROM seen_jobs WHERE job_key = ?", (job_key,))
        if cur.fetchone() is not None:
            return False

        if fingerprint:
            if fingerprint in self._seen_fingerprints_this_run:
                return False
            cutoff = (datetime.now(timezone.utc) - timedelta(days=Configuration.REPOST_WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            cur = self._conn.execute(
                "SELECT 1 FROM seen_fingerprints WHERE fingerprint = ? AND first_seen_at >= ?",
                (fingerprint, cutoff),
            )
            if cur.fetchone() is not None:
                return False
        return True

    def mark_pending(self, job_key: str, fingerprint: str = ""):
        """Call this as soon as a job is queued for alerting (before the
        alert actually sends), so later jobs in the SAME run that match
        the same job_key are recognised as duplicates immediately."""
        self._seen_this_run.add(job_key)
        if fingerprint:
            self._seen_fingerprints_this_run.add(fingerprint)

    def mark_seen(self, job_key: str, title: str, company: str, site: str, fingerprint: str = ""):
        """Persist to the database -- call only once you know the job's
        alert (or filtered-out verdict) has been durably recorded."""
        try:
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_jobs (job_key, title, company, site) VALUES (?, ?, ?, ?)",
                (job_key, title, company, site),
            )
            if fingerprint:
                self._conn.execute(
                    "INSERT OR IGNORE INTO seen_fingerprints (fingerprint) VALUES (?)",
                    (fingerprint,),
                )
            self._conn.commit()
        except Exception as exc:
            log.error("Failed to persist seen-job record for '%s': %s", job_key, exc)
            raise
        self._seen_this_run.add(job_key)
        if fingerprint:
            self._seen_fingerprints_this_run.add(fingerprint)

    def close(self):
        self._conn.close()
