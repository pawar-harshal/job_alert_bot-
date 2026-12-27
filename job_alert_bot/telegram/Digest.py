"""
Formats a run's matching jobs into as few Telegram messages as possible
(ideally one) and sends them.
"""
import html
import json
import time

import requests

from job_alert_bot.filtering import Location
from job_alert_bot.tracker import Tracker
from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("telegram.Digest")

# Telegram's hard limit on a single message's text.
TELEGRAM_MAX_MESSAGE_LEN = 4096


def send_message(text: str, reply_markup: dict = None) -> bool:
    url = f"https://api.telegram.org/bot{Configuration.TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {
        "chat_id": Configuration.TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": reply_markup is not None,
    }
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    try:
        resp = requests.post(url, data=data, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("ok"):
            log.error("Telegram API returned ok=false: %s", payload)
            return False
        return True
    except Exception as exc:
        log.error("Failed to send Telegram message: %s", exc)
        return False


def format_job_entry(index: int, row: dict, experience_note: str) -> str:
    """
    Deliberately minimal: title, company, location, source, and the
    platform link only. No description snippet, experience note,
    career-page line, or HR-contact line -- kept out of the alert text
    on purpose (short, scannable message), even though all of that is
    still computed elsewhere (career_page_url, hr_contact) for /mail
    and logging to use.
    """
    esc = lambda v: html.escape(str(v), quote=False)
    title = esc(row.get("title") or "Untitled role")
    company = esc(row.get("company") or "Unknown company")
    loc = esc(row.get("location") or "Location not listed")
    site = esc((row.get("site") or "").upper())
    url = row.get("job_url") or ""
    date_posted = row.get("date_posted") or "unknown date"
    remote_tag = " · Remote" if Location.is_remote(row) else ""

    lines = [
        f"{index}. <b>{title}</b>",
        f"🏢 {company}",
        f"📍 {loc}{remote_tag}",
        f"🌐 Source: {site}  ·  Posted: {date_posted}",
    ]
    if url:
        lines.append(f"🔗 Platform: {url}")

    info = row.get("_screening") or {}
    detail = []
    if info.get("match_score") is not None:
        detail.append(f"⭐ Match {info['match_score']}/100")
    if info.get("min_years") is not None:
        detail.append(f"{info['min_years']}+ yrs asked")
    elif experience_note:
        detail.append(experience_note)
    if detail:
        lines.insert(4, "  ·  ".join(detail))
    if info.get("reason"):
        lines.insert(5 if detail else 4, f"💬 {esc(info['reason'])}")
    if info.get("description_unavailable"):
        lines.append("⚠️ Description unavailable -- check the experience asked before applying")

    return "\n".join(lines)


def build_digest_messages(entries: list) -> list:
    """
    Combines every job entry into as few messages as possible -- splits
    only if the combined text would exceed Telegram's per-message length
    limit; a job entry is never cut mid-way.
    """
    if not entries:
        return []

    header = f"📋 <b>Job Alert Digest — {len(entries)} new match(es)</b>\n"
    separator = "\n\n" + ("—" * 20) + "\n\n"

    messages = []
    current = header
    current_has_entries = False

    for entry in entries:
        piece = entry if not current_has_entries else (separator + entry)
        if current_has_entries and (len(current) + len(piece) > TELEGRAM_MAX_MESSAGE_LEN):
            messages.append(current)
            current = entry
            current_has_entries = True
            continue
        current += piece
        current_has_entries = True

    if current_has_entries:
        messages.append(current)

    return messages


def build_keyboard(job_id: int, url: str = "", status: str = "new") -> dict:
    """Inline buttons under one job card. Labels reflect the current status."""
    rows = []
    if url and url.startswith(("http://", "https://")):
        rows.append([{"text": "🔗 Apply", "url": url}])
    save_label = "✅ Saved" if status in ("saved", "applied", "interview", "offer") else "💾 Save"
    if status == "skipped":
        rows.append([{"text": "🚫 Skipped", "callback_data": f"x:{job_id}"}])
    else:
        rows.append([
            {"text": "✉️ Mail HR", "callback_data": f"m:{job_id}"},
            {"text": save_label, "callback_data": f"s:{job_id}"},
            {"text": "🚫 Skip", "callback_data": f"x:{job_id}"},
        ])
    return {"inline_keyboard": rows}


def _send_cards(jobs: list) -> bool:
    """One message per job, best match first, each with its buttons."""
    all_sent = send_message(f"📋 <b>Job Alert — {len(jobs)} new match(es)</b>")
    time.sleep(1)
    for item in jobs:
        row = item["row"]
        job_id = Tracker.record_sent(row, item["job_key"], item.get("score"))
        text = format_job_entry(job_id, row, item.get("exp_note", ""))
        text = text.replace(f"{job_id}. <b>", f"#{job_id} <b>", 1)
        if not send_message(text, build_keyboard(job_id, row.get("job_url") or "")):
            all_sent = False
            log.warning("Failed to send the card for job #%d.", job_id)
        time.sleep(1)
    return all_sent


def send_digest(entries: list, jobs: list = None) -> bool:
    """Sends the run's matches. With `jobs` (and buttons enabled) each job
    is its own message with Apply / Mail HR / Save / Skip buttons;
    otherwise the old combined text digest. Returns True only if ALL
    messages sent -- callers should not mark jobs as seen on a partial
    failure, so nothing is silently lost."""
    if jobs and Configuration.BUTTONS_ENABLED:
        return _send_cards(jobs)

    messages = build_digest_messages(entries)
    all_sent = True
    for i, msg in enumerate(messages, start=1):
        if not send_message(msg):
            all_sent = False
            log.warning("Failed to send digest message %d/%d.", i, len(messages))
        time.sleep(1)
    return all_sent
