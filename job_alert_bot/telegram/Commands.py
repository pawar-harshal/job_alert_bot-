"""
Telegram listener: the buttons under each job card and the text commands.

Buttons on a job card:
    Mail HR  -> finds the HR contact, drafts an email, shows it with
                [Send] [Redraft] [Cancel]. Send mails it from the user's
                Gmail with the resume attached -- only after that tap.
    Save     -> adds the job to the tracker (status "saved").
    Skip     -> marks the job as not interested.

Text commands:
    /tracker                      saved / applied / interview / offer jobs
    /applied N  /interview N  /offer N  /rejected N  /saved N
    /export  (or /export all)     the tracker as a CSV file for Excel / Sheets
    /mail N                       same as the Mail HR button for job #N
    /help

Only messages from the configured TELEGRAM_CHAT_ID are obeyed -- this bot
can now send mail on the user's behalf, so anyone else is ignored.

Run as its own long-lived process (it is not part of the cron job):

    python -m job_alert_bot.telegram.Commands

A single bad update must never kill the listener.
"""
import html
import json
import time

import requests

from job_alert_bot.email_drafting import Draft
from job_alert_bot.enrichment import HrContact
from job_alert_bot.mailer import Mailer
from job_alert_bot.telegram import Digest, MailMapping
from job_alert_bot.tracker import Tracker
from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("telegram.Commands")

_API = "https://api.telegram.org/bot{token}/{method}"
_POLL_TIMEOUT_SECONDS = 30
_POLL_ERROR_BACKOFF_SECONDS = 10
_MAX_SHOWN_BODY_CHARS = 3000

# draft id waiting for the user to type an email address (no contact was found)
_awaiting_email = {}

_STATUS_COMMANDS = {
    "/applied": "applied", "/interview": "interview", "/offer": "offer",
    "/rejected": "rejected", "/saved": "saved",
}
_STATUS_ICONS = {"saved": "💾", "applied": "📤", "interview": "🎤", "offer": "🎉", "rejected": "❌", "skipped": "🚫", "new": "🆕"}

_HELP = (
    "<b>Commands</b>\n"
    "/tracker – your saved / applied jobs\n"
    "/applied N · /interview N · /offer N · /rejected N · /saved N – update job #N\n"
    "/export – tracker as a CSV (Excel / Google Sheets); /export all includes unopened jobs\n"
    "/mail N – draft an email for job #N\n"
    "/test – send a sample job card to try the buttons\n\n"
    "Under each job: Apply, Mail HR, Save, Skip."
)


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


# ----------------------------------------------------------- telegram io

def _api(method: str, payload: dict = None, files: dict = None):
    try:
        url = _API.format(token=Configuration.TELEGRAM_BOT_TOKEN, method=method)
        if files:
            resp = requests.post(url, data=payload or {}, files=files, timeout=30)
        else:
            resp = requests.post(url, json=payload or {}, timeout=20)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log.error("Telegram %s failed: %s", method, exc)
        return None


def _send_reply(text: str, reply_markup: dict = None):
    payload = {
        "chat_id": Configuration.TELEGRAM_CHAT_ID, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _api("sendMessage", payload)


def _answer(callback_id: str, text: str = ""):
    _api("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})


def _set_buttons(chat_id, message_id, keyboard: dict):
    _api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id, "reply_markup": keyboard})


def _is_owner(chat_id) -> bool:
    return str(chat_id) == str(Configuration.TELEGRAM_CHAT_ID)


# --------------------------------------------------------- mail drafting

def _draft_keyboard(draft_id: int, can_send: bool) -> dict:
    row = []
    if can_send:
        row.append({"text": "📤 Send", "callback_data": f"ds:{draft_id}"})
    row.append({"text": "🔄 Redraft", "callback_data": f"dr:{draft_id}"})
    row.append({"text": "✖ Cancel", "callback_data": f"dc:{draft_id}"})
    return {"inline_keyboard": [row]}


def _show_draft(job_id: int, job: dict, draft_id: int, to_email: str, verified: bool, subject: str, body: str):
    title, company = job.get("title") or "the role", job.get("company") or "the company"
    shown_body = body if len(body) <= _MAX_SHOWN_BODY_CHARS else body[:_MAX_SHOWN_BODY_CHARS] + "…"

    notes = []
    can_send = bool(to_email) and Mailer.is_valid_email(to_email)
    if to_email:
        notes.append(f"To: {_esc(to_email)} ({'verified' if verified else 'unverified guess'})")
    else:
        notes.append("To: <b>no HR email found</b> – reply to this chat with the email address to send to.")
    if Draft.has_placeholder(subject, body):
        can_send = False
        notes.append("⚠️ The draft still has a [placeholder] – tap Redraft.")
    if not Mailer.is_configured():
        can_send = False
        notes.append("⚠️ Sending isn't set up yet – copy this into Gmail.")
    elif not Mailer.resume_available():
        can_send = False
        notes.append("⚠️ Resume PDF not found on the server – copy this into Gmail.")
    else:
        notes.append("📎 Resume will be attached.")

    text = (
        f"✉️ <b>Draft for #{job_id}</b> – {_esc(title)} @ {_esc(company)}\n"
        + "\n".join(notes)
        + f"\n\n<b>Subject:</b> {_esc(subject)}\n\n{_esc(shown_body)}"
    )
    _send_reply(text, _draft_keyboard(draft_id, can_send))


def start_mail_flow(job_id: int, to_email: str = None, verified: bool = None):
    job = Tracker.get_job(job_id)
    if job is None:
        _send_reply(f"Couldn't find job #{job_id}.")
        return

    if to_email is None:
        domain = HrContact.domain_from_row(job)
        contact = HrContact.find_hr_contact(job.get("company") or "", domain) if domain else None
        to_email = contact["email"] if contact else ""
        verified = bool(contact and contact.get("verified"))

    drafted = Draft.draft_email(job, to_email or "")
    if drafted is None:
        _send_reply(f"Couldn't draft an email for #{job_id} right now – try again in a minute.")
        return

    draft_id = Tracker.create_draft(job_id, to_email, drafted["subject"], drafted["body"], bool(verified))
    if not to_email:
        _awaiting_email.clear()
        _awaiting_email[draft_id] = True
    _show_draft(job_id, job, draft_id, to_email, bool(verified), drafted["subject"], drafted["body"])


def send_draft(draft_id: int, chat_id, message_id):
    draft = Tracker.get_draft(draft_id)
    if draft is None:
        _send_reply("That draft no longer exists.")
        return
    if Tracker.mails_sent_last_24h() >= Configuration.MAX_MAILS_PER_DAY:
        _send_reply(f"Daily limit of {Configuration.MAX_MAILS_PER_DAY} mails reached – try again tomorrow.")
        return
    if not Tracker.claim_draft_for_sending(draft_id):
        _send_reply("That draft was already sent or cancelled.")
        return

    ok, message = Mailer.send_application(draft["to_email"], draft["subject"], draft["body"])
    if ok:
        Tracker.update_draft(draft_id, state="sent", sent_at=Tracker._now())
        Tracker.set_status(draft["job_id"], "applied", note="mailed HR", mailed_to=draft["to_email"])
        _set_buttons(chat_id, message_id, {"inline_keyboard": [[{"text": "✅ Sent", "callback_data": "noop"}]]})
        _send_reply(f"✅ Sent to {_esc(draft['to_email'])}. Job #{draft['job_id']} is now marked <b>applied</b>.")
    else:
        Tracker.update_draft(draft_id, state="pending")  # allow a retry
        _send_reply(f"❌ Not sent: {_esc(message)}")


# --------------------------------------------------------------- buttons

def _handle_callback(cb: dict):
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    cb_id = cb.get("id", "")
    if not _is_owner(chat_id):
        log.warning("Ignoring a button press from an unknown chat.")
        _answer(cb_id)
        return

    data = cb.get("data") or ""
    kind, _, arg = data.partition(":")
    try:
        num = int(arg)
    except ValueError:
        num = None
    message_id = msg.get("message_id")

    if kind == "noop":
        _answer(cb_id)
    elif kind == "m" and num is not None:
        _answer(cb_id, "Drafting…")
        start_mail_flow(num)
    elif kind in ("s", "x") and num is not None:
        job = Tracker.get_job(num)
        if job is None:
            _answer(cb_id, "Job not found")
            return
        status = "saved" if kind == "s" else "skipped"
        # don't downgrade a job that is already further along
        if job["_status"] in ("applied", "interview", "offer", "rejected") and status == "saved":
            _answer(cb_id, f"Already {job['_status']}")
            return
        Tracker.set_status(num, status)
        _answer(cb_id, "Saved ✅" if status == "saved" else "Skipped")
        _set_buttons(chat_id, message_id, Digest.build_keyboard(num, job.get("job_url") or "", status))
    elif kind == "ds" and num is not None:
        _answer(cb_id, "Sending…")
        send_draft(num, chat_id, message_id)
    elif kind == "dr" and num is not None:
        draft = Tracker.get_draft(num)
        if draft is None:
            _answer(cb_id, "Draft not found")
            return
        _answer(cb_id, "Redrafting…")
        Tracker.update_draft(num, state="cancelled")
        start_mail_flow(draft["job_id"], draft["to_email"] or "", bool(draft["verified"]))
    elif kind == "dc" and num is not None:
        Tracker.update_draft(num, state="cancelled")
        _awaiting_email.pop(num, None)
        _answer(cb_id, "Cancelled")
        _set_buttons(chat_id, message_id, {"inline_keyboard": [[{"text": "✖ Cancelled", "callback_data": "noop"}]]})
    else:
        _answer(cb_id)


# -------------------------------------------------------------- commands

def _job_line(job: dict) -> str:
    icon = _STATUS_ICONS.get(job["_status"], "•")
    return f"{icon} #{job['_id']} {_esc(job.get('title'))} @ {_esc(job.get('company'))}"


def _send_test_card():
    """A fake job so the buttons (Save, Skip, Mail HR -> Send) can be tried
    without waiting for a real match. Mail HR on it asks for an address:
    reply with your own to test sending safely."""
    row = {
        "site": "test", "title": "TEST - Python Developer (sample job)", "company": "Sample Company",
        "location": "Mumbai, India", "job_url": "https://example.com/jobs/sample",
        "description": "Sample posting used to test the bot. Python, FastAPI, React, 0-2 years.",
        "_screening": {"match_score": 99, "reason": "sample card for testing"},
    }
    job_id = Tracker.record_sent(row, f"test-{int(time.time())}", 99)
    text = Digest.format_job_entry(job_id, row, "").replace(f"{job_id}. <b>", f"#{job_id} <b>", 1)
    Digest.send_message(text, Digest.build_keyboard(job_id, row["job_url"]))


def _show_tracker():
    jobs = Tracker.list_jobs(("saved", "applied", "interview", "offer"), limit=60)
    if not jobs:
        _send_reply("Your tracker is empty. Tap 💾 Save under a job, or mail HR, to add one.")
        return
    order = ["interview", "offer", "applied", "saved"]
    lines = ["<b>📒 Tracker</b>"]
    for status in order:
        group = [j for j in jobs if j["_status"] == status]
        if group:
            lines.append(f"\n<b>{status.title()} ({len(group)})</b>")
            lines += [_job_line(j) for j in group]
    text = "\n".join(lines)
    _send_reply(text[:4000])


def _send_export(include_new: bool):
    data = Tracker.export_csv(include_new=include_new)
    files = {"document": ("job_tracker.csv", data, "text/csv")}
    _api("sendDocument", {"chat_id": Configuration.TELEGRAM_CHAT_ID, "caption": "Your job tracker"}, files=files)


def _legacy_mail(job_number: int):
    """Old behaviour: /mail N against the digest's own numbering."""
    job = MailMapping.get_job(job_number)
    if job is None:
        _send_reply(f"Couldn't find job #{job_number}.")
        return
    domain = HrContact.domain_from_row(job)
    contact = HrContact.find_hr_contact(job.get("company") or "", domain) if domain else None
    drafted = Draft.draft_email(job, contact["email"] if contact else "")
    if drafted is None:
        _send_reply("Couldn't draft an email right now – try again shortly.")
        return
    to = contact["email"] if contact else "not found"
    _send_reply(f"✉️ Draft\nTo: {_esc(to)}\n\n<b>Subject:</b> {_esc(drafted['subject'])}\n\n{_esc(drafted['body'])}")


def _handle_text(text: str):
    text = (text or "").strip()
    if not text:
        return
    parts = text.split()
    cmd = parts[0].lower().split("@")[0]

    if cmd in ("/start", "/help"):
        _send_reply(_HELP)
    elif cmd == "/tracker":
        _show_tracker()
    elif cmd == "/test":
        _send_test_card()
    elif cmd == "/export":
        _send_export(include_new=len(parts) > 1 and parts[1].lower() == "all")
    elif cmd in _STATUS_COMMANDS:
        try:
            job_id = int(parts[1])
        except (IndexError, ValueError):
            _send_reply(f"Use it like: {cmd} 12")
            return
        if Tracker.set_status(job_id, _STATUS_COMMANDS[cmd]):
            job = Tracker.get_job(job_id)
            _send_reply(f"Updated: {_job_line(job)}")
        else:
            _send_reply(f"Couldn't find job #{job_id}.")
    elif cmd == "/mail":
        try:
            job_id = int(parts[1])
        except (IndexError, ValueError):
            _send_reply("Use it like: /mail 12")
            return
        if Tracker.get_job(job_id) is not None:
            start_mail_flow(job_id)
        else:
            _legacy_mail(job_id)
    elif "@" in text and len(parts) == 1 and _awaiting_email:
        draft_id = next(iter(_awaiting_email))
        if not Mailer.is_valid_email(text):
            _send_reply("That doesn't look like an email address – try again, or tap Cancel.")
            return
        draft = Tracker.get_draft(draft_id)
        if draft is None or draft["state"] != "pending":
            _awaiting_email.clear()
            return
        Tracker.update_draft(draft_id, to_email=text, verified=0)
        _awaiting_email.clear()
        job = Tracker.get_job(draft["job_id"]) or {}
        _show_draft(draft["job_id"], job, draft_id, text, False, draft["subject"], draft["body"])


def _process_update(update: dict):
    callback = update.get("callback_query")
    if callback:
        _handle_callback(callback)
        return

    message = update.get("message") or {}
    if not _is_owner((message.get("chat") or {}).get("id")):
        if message:
            log.warning("Ignoring a message from an unknown chat.")
        return
    _handle_text(message.get("text", ""))


def run_polling_loop():
    log.info("Starting Telegram listener (long-polling)...")
    offset = None

    while True:
        try:
            params = {"timeout": _POLL_TIMEOUT_SECONDS, "allowed_updates": json.dumps(["message", "callback_query"])}
            if offset is not None:
                params["offset"] = offset

            resp = requests.get(
                _API.format(token=Configuration.TELEGRAM_BOT_TOKEN, method="getUpdates"),
                params=params, timeout=_POLL_TIMEOUT_SECONDS + 10,
            )
            resp.raise_for_status()
            payload = resp.json()

            if not payload.get("ok"):
                log.warning("Telegram getUpdates returned ok=false: %s", payload)
                time.sleep(_POLL_ERROR_BACKOFF_SECONDS)
                continue

            for update in payload.get("result", []):
                offset = update["update_id"] + 1
                try:
                    _process_update(update)
                except Exception as exc:
                    log.error("Unexpected error processing update %s: %s", update.get("update_id"), exc)
                    _send_reply("Something went wrong with that – check the logs.")

        except requests.RequestException as exc:
            log.warning("Telegram getUpdates request failed, retrying: %s", exc)
            time.sleep(_POLL_ERROR_BACKOFF_SECONDS)
        except Exception as exc:
            log.error("Unexpected error in polling loop: %s", exc)
            time.sleep(_POLL_ERROR_BACKOFF_SECONDS)


if __name__ == "__main__":
    run_polling_loop()
