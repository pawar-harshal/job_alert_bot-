"""
Small SQLite-backed caches that live in the same database file as the
dedupe store:

  * descriptions -- a LinkedIn job description is fetched ONCE, ever.
  * scores       -- an LLM verdict for a job is computed ONCE, ever.
  * meta         -- tiny key/value flags (e.g. "LinkedIn blocked until ...").

Everything here is best-effort: a cache failure is logged and treated as
a cache miss, never allowed to crash a run.
"""
import json
import sqlite3
import time

from job_alert_bot.utils.Logger import get_logger

log = get_logger("dedupe.Cache")


class Cache:
    def __init__(self, db_path):
        self._conn = sqlite3.connect(db_path)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS descriptions ("
            "job_key TEXT PRIMARY KEY, description TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS scores ("
            "job_key TEXT PRIMARY KEY, verdict_json TEXT, scored_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        self._conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        self._conn.commit()

    # --- descriptions ---------------------------------------------------
    def get_description(self, job_key: str):
        try:
            row = self._conn.execute("SELECT description FROM descriptions WHERE job_key = ?", (job_key,)).fetchone()
            return row[0] if row else None
        except Exception as exc:
            log.warning("Description cache read failed for '%s': %s", job_key, exc)
            return None

    def put_description(self, job_key: str, description: str):
        try:
            self._conn.execute("INSERT OR REPLACE INTO descriptions (job_key, description) VALUES (?, ?)", (job_key, description))
            self._conn.commit()
        except Exception as exc:
            log.warning("Description cache write failed for '%s': %s", job_key, exc)

    # --- LLM verdicts ---------------------------------------------------
    def get_verdict(self, job_key: str):
        try:
            row = self._conn.execute("SELECT verdict_json FROM scores WHERE job_key = ?", (job_key,)).fetchone()
            return json.loads(row[0]) if row else None
        except Exception as exc:
            log.warning("Score cache read failed for '%s': %s", job_key, exc)
            return None

    def put_verdict(self, job_key: str, verdict: dict):
        try:
            self._conn.execute("INSERT OR REPLACE INTO scores (job_key, verdict_json) VALUES (?, ?)", (job_key, json.dumps(verdict)))
            self._conn.commit()
        except Exception as exc:
            log.warning("Score cache write failed for '%s': %s", job_key, exc)

    # --- meta flags -----------------------------------------------------
    def get_meta(self, key: str):
        try:
            row = self._conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
            return row[0] if row else None
        except Exception as exc:
            log.warning("Meta read failed for '%s': %s", key, exc)
            return None

    def set_meta(self, key: str, value: str):
        try:
            self._conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, value))
            self._conn.commit()
        except Exception as exc:
            log.warning("Meta write failed for '%s': %s", key, exc)

    def close(self):
        self._conn.close()


def now_ts() -> float:
    return time.time()
