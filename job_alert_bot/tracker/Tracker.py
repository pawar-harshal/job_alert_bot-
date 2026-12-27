"""
Job tracker + storage for the Telegram apply flow.

Every job that is sent to Telegram is stored here in full (so its buttons
keep working on old messages), together with a status the user moves it
through: new -> saved -> applied -> interview -> offer / rejected, or
skipped. Drafted emails are stored too, so a Send tap always sends exactly
the text that was shown.

Lives in the same SQLite file as the dedupe store. Both the cron job and
the Telegram listener write to it, so every call opens a short-lived
connection with a generous busy timeout.
"""
import csv
import io
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from job_alert_bot.telegram.MailMapping import _json_safe
from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("tracker.Tracker")

STATUSES = ("new", "saved", "applied", "interview", "offer", "rejected", "skipped")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _connect():
    conn = sqlite3.connect(Configuration.DEDUPE_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sent_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_key TEXT UNIQUE,
            row_json TEXT,
            status TEXT DEFAULT 'new',
            score INTEGER,
            mailed_to TEXT,
            note TEXT,
            sent_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER,
            to_email TEXT,
            subject TEXT,
            body TEXT,
            verified INTEGER DEFAULT 0,
            state TEXT DEFAULT 'pending',
            created_at TEXT,
            sent_at TEXT
        )
        """
    )
    conn.commit()
    return conn


def _job_from_record(rec) -> dict:
    job = json.loads(rec["row_json"] or "{}")
    job["_id"] = rec["id"]
    job["_status"] = rec["status"]
    job["_mailed_to"] = rec["mailed_to"]
    return job


# ---------------------------------------------------------------- jobs

def record_sent(row: dict, job_key: str, score=None) -> int:
    """Stores a job that is about to be sent. Idempotent per job_key (a
    retried digest gets the same id). Returns the job id."""
    safe = {k: _json_safe(v) for k, v in row.items() if not str(k).startswith("_")}
    safe["_screening"] = {k: _json_safe(v) for k, v in (row.get("_screening") or {}).items()}
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO sent_jobs (job_key, row_json, status, score, sent_at, updated_at) VALUES (?,?,?,?,?,?)",
            (job_key, json.dumps(safe), "new", score if (score is not None and score >= 0) else None, _now(), _now()),
        )
        conn.commit()
        return conn.execute("SELECT id FROM sent_jobs WHERE job_key = ?", (job_key,)).fetchone()["id"]


def get_job(job_id: int):
    with closing(_connect()) as conn:
        rec = conn.execute("SELECT * FROM sent_jobs WHERE id = ?", (job_id,)).fetchone()
    return _job_from_record(rec) if rec else None


def set_status(job_id: int, status: str, note: str = None, mailed_to: str = None) -> bool:
    if status not in STATUSES:
        return False
    with closing(_connect()) as conn:
        cur = conn.execute(
            "UPDATE sent_jobs SET status = ?, updated_at = ?, "
            "note = COALESCE(?, note), mailed_to = COALESCE(?, mailed_to) WHERE id = ?",
            (status, _now(), note, mailed_to, job_id),
        )
        conn.commit()
        return cur.rowcount > 0


def list_jobs(statuses=None, limit: int = 60):
    sql = "SELECT * FROM sent_jobs"
    params = []
    if statuses:
        sql += " WHERE status IN (%s)" % ",".join("?" * len(statuses))
        params += list(statuses)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    params.append(limit)
    with closing(_connect()) as conn:
        return [_job_from_record(r) for r in conn.execute(sql, params).fetchall()]


def export_csv(include_new: bool = False) -> bytes:
    where = "" if include_new else "WHERE status != 'new'"
    with closing(_connect()) as conn:
        recs = conn.execute(f"SELECT * FROM sent_jobs {where} ORDER BY id").fetchall()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "status", "title", "company", "location", "site", "match_score", "link", "mailed_to", "sent_at", "updated_at", "note"])
    for rec in recs:
        job = json.loads(rec["row_json"] or "{}")
        writer.writerow([
            rec["id"], rec["status"], job.get("title", ""), job.get("company", ""), job.get("location", ""),
            job.get("site", ""), rec["score"] if rec["score"] is not None else "", job.get("job_url", ""),
            rec["mailed_to"] or "", rec["sent_at"], rec["updated_at"], rec["note"] or "",
        ])
    return out.getvalue().encode("utf-8-sig")  # BOM so Excel opens it cleanly


# -------------------------------------------------------------- drafts

def create_draft(job_id: int, to_email: str, subject: str, body: str, verified: bool) -> int:
    with closing(_connect()) as conn:
        cur = conn.execute(
            "INSERT INTO drafts (job_id, to_email, subject, body, verified, state, created_at) VALUES (?,?,?,?,?,?,?)",
            (job_id, to_email or "", subject, body, 1 if verified else 0, "pending", _now()),
        )
        conn.commit()
        return cur.lastrowid


def get_draft(draft_id: int):
    with closing(_connect()) as conn:
        rec = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    return dict(rec) if rec else None


def update_draft(draft_id: int, **fields) -> bool:
    allowed = {"to_email", "subject", "body", "verified", "state", "sent_at"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    sets = ", ".join(f"{k} = ?" for k in fields)
    with closing(_connect()) as conn:
        cur = conn.execute(f"UPDATE drafts SET {sets} WHERE id = ?", (*fields.values(), draft_id))
        conn.commit()
        return cur.rowcount > 0


def claim_draft_for_sending(draft_id: int) -> bool:
    """Atomically moves a draft pending -> sending. A double tap on Send
    can therefore never mail the same draft twice."""
    with closing(_connect()) as conn:
        cur = conn.execute("UPDATE drafts SET state = 'sending' WHERE id = ? AND state = 'pending'", (draft_id,))
        conn.commit()
        return cur.rowcount == 1


def mails_sent_last_24h() -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    with closing(_connect()) as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM drafts WHERE state = 'sent' AND sent_at >= ?", (cutoff,)).fetchone()["n"]
