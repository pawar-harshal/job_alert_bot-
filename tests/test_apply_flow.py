"""Buttons, Mail HR drafting/sending, tracker and the owner-only guard."""
import os
import tempfile

import pytest

from job_alert_bot.mailer import Mailer
from job_alert_bot.telegram import Commands, Digest
from job_alert_bot.tracker import Tracker
from job_alert_bot.utils import Configuration

ROW = {
    "site": "indeed", "title": "Python Developer", "company": "Acme", "location": "Mumbai, India",
    "job_url": "https://in.indeed.com/viewjob?jk=a1", "description": "Python FastAPI role",
    "date_posted": float("nan"),
}
OWNER = "12345"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(Configuration, "DEDUPE_DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
    monkeypatch.setattr(Configuration, "TELEGRAM_CHAT_ID", OWNER)
    monkeypatch.setattr(Configuration, "MAX_MAILS_PER_DAY", 15)
    Commands._awaiting_email.clear()
    calls = {"reply": [], "api": []}
    monkeypatch.setattr(Commands, "_send_reply", lambda text, reply_markup=None: calls["reply"].append((text, reply_markup)))
    monkeypatch.setattr(Commands, "_api", lambda method, payload=None, files=None: calls["api"].append((method, payload, files)) or {"ok": True})
    return calls


def _cb(data, chat=OWNER):
    return {"id": "cb1", "data": data, "message": {"message_id": 7, "chat": {"id": int(chat)}}}


def _mail_ready(monkeypatch, email="hr@acme.com", verified=True):
    monkeypatch.setattr(Commands.HrContact, "domain_from_row", lambda row: "acme.com")
    monkeypatch.setattr(Commands.HrContact, "find_hr_contact", lambda c, d: {"email": email, "verified": verified} if email else None)
    monkeypatch.setattr(Commands.Draft, "draft_email", lambda job, to: {"subject": "Python Developer role", "body": "Hi <team> & co,\nI'd love to talk."})
    monkeypatch.setattr(Mailer, "is_configured", lambda: True)
    monkeypatch.setattr(Mailer, "resume_available", lambda: True)


def test_tracker_roundtrip_and_export():
    job_id = Tracker.record_sent(dict(ROW), "k1", 80)
    assert Tracker.record_sent(dict(ROW), "k1", 80) == job_id          # idempotent
    job = Tracker.get_job(job_id)
    assert job["title"] == "Python Developer" and job["_status"] == "new" and job["date_posted"] is None
    assert Tracker.set_status(job_id, "saved") and not Tracker.set_status(job_id, "bogus")
    csv_text = Tracker.export_csv().decode("utf-8-sig")
    assert "Python Developer" in csv_text and "saved" in csv_text
    other = Tracker.record_sent({**ROW, "title": "Other"}, "k2")
    assert "Other" not in Tracker.export_csv().decode("utf-8-sig")        # still 'new'
    assert "Other" in Tracker.export_csv(include_new=True).decode("utf-8-sig")
    assert other != job_id


def test_keyboard_reflects_status():
    kb = Digest.build_keyboard(5, "https://x.com/j")
    labels = [b["text"] for r in kb["inline_keyboard"] for b in r]
    assert labels == ["🔗 Apply", "✉️ Mail HR", "💾 Save", "🚫 Skip"]
    assert "✅ Saved" in str(Digest.build_keyboard(5, "https://x.com/j", "saved"))
    assert "Skipped" in str(Digest.build_keyboard(5, "", "skipped"))
    assert "Apply" not in str(Digest.build_keyboard(5, "", "new"))


def test_cards_one_message_per_job_with_buttons(monkeypatch):
    sent = []
    monkeypatch.setattr(Digest, "send_message", lambda text, reply_markup=None: sent.append((text, reply_markup)) or True)
    monkeypatch.setattr(Digest.time, "sleep", lambda s: None)
    monkeypatch.setattr(Configuration, "BUTTONS_ENABLED", True)
    jobs = [{"row": dict(ROW), "job_key": "k1", "score": 85, "exp_note": ""},
            {"row": {**ROW, "title": "A & B <dev>"}, "job_key": "k2", "score": 75, "exp_note": ""}]
    assert Digest.send_digest(["x", "y"], jobs=jobs) is True
    assert len(sent) == 3                                               # header + 2 cards
    assert sent[1][1] and "callback_data" in str(sent[1][1])
    assert "A &amp; B &lt;dev&gt;" in sent[2][0]                        # HTML-safe
    # buttons off -> old combined digest
    sent.clear()
    monkeypatch.setattr(Configuration, "BUTTONS_ENABLED", False)
    Digest.send_digest(["entry"], jobs=jobs)
    assert len(sent) == 1 and sent[0][1] is None


def test_unknown_chat_is_ignored(env, monkeypatch):
    job_id = Tracker.record_sent(dict(ROW), "k1")
    Commands._process_update({"callback_query": _cb(f"s:{job_id}", chat="999")})
    Commands._process_update({"message": {"chat": {"id": 999}, "text": "/tracker"}})
    assert Tracker.get_job(job_id)["_status"] == "new" and env["reply"] == []


def test_save_and_skip_buttons(env):
    job_id = Tracker.record_sent(dict(ROW), "k1")
    Commands._process_update({"callback_query": _cb(f"s:{job_id}")})
    assert Tracker.get_job(job_id)["_status"] == "saved"
    assert any(m == "editMessageReplyMarkup" and "Saved" in str(p) for m, p, _ in env["api"])
    Commands._process_update({"callback_query": _cb(f"x:{job_id}")})
    assert Tracker.get_job(job_id)["_status"] == "skipped"


def test_mail_flow_send_marks_applied_and_blocks_double_send(env, monkeypatch):
    _mail_ready(monkeypatch)
    sent_mail = []
    monkeypatch.setattr(Mailer, "send_application", lambda to, subj, body: sent_mail.append((to, subj, body)) or (True, "sent"))
    job_id = Tracker.record_sent(dict(ROW), "k1")

    Commands._process_update({"callback_query": _cb(f"m:{job_id}")})
    text, kb = env["reply"][-1]
    assert "hr@acme.com" in text and "verified" in text and "&lt;team&gt; &amp; co" in text   # escaped
    assert "ds:" in str(kb)
    draft_id = int(str(kb).split("ds:")[1].split("'")[0])

    Commands._process_update({"callback_query": _cb(f"ds:{draft_id}")})
    assert sent_mail == [("hr@acme.com", "Python Developer role", "Hi <team> & co,\nI'd love to talk.")]
    job = Tracker.get_job(job_id)
    assert job["_status"] == "applied" and job["_mailed_to"] == "hr@acme.com"

    Commands._process_update({"callback_query": _cb(f"ds:{draft_id}")})      # second tap
    assert len(sent_mail) == 1 and "already sent" in env["reply"][-1][0]


def test_failed_send_can_be_retried(env, monkeypatch):
    _mail_ready(monkeypatch)
    results = [(False, "Gmail down"), (True, "sent")]
    monkeypatch.setattr(Mailer, "send_application", lambda *a: results.pop(0))
    job_id = Tracker.record_sent(dict(ROW), "k1")
    Commands.start_mail_flow(job_id)
    draft_id = int(str(env["reply"][-1][1]).split("ds:")[1].split("'")[0])
    Commands.send_draft(draft_id, int(OWNER), 7)
    assert "Gmail down" in env["reply"][-1][0] and Tracker.get_job(job_id)["_status"] == "new"
    Commands.send_draft(draft_id, int(OWNER), 7)
    assert Tracker.get_job(job_id)["_status"] == "applied"


def test_no_contact_asks_for_address_then_sends(env, monkeypatch):
    _mail_ready(monkeypatch, email="")
    monkeypatch.setattr(Mailer, "send_application", lambda to, s, b: (True, "sent"))
    job_id = Tracker.record_sent(dict(ROW), "k1")
    Commands.start_mail_flow(job_id)
    text, kb = env["reply"][-1]
    assert "no HR email found" in text and "ds:" not in str(kb)             # no Send yet
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": "not-an-email@"}})
    assert "doesn't look like an email" in env["reply"][-1][0]
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": "jobs@acme.com"}})
    text, kb = env["reply"][-1]
    assert "jobs@acme.com" in text and "unverified" in text and "ds:" in str(kb)


def test_sending_not_configured_shows_copy_only_draft(env, monkeypatch):
    _mail_ready(monkeypatch)
    monkeypatch.setattr(Mailer, "is_configured", lambda: False)
    job_id = Tracker.record_sent(dict(ROW), "k1")
    Commands.start_mail_flow(job_id)
    text, kb = env["reply"][-1]
    assert "isn't set up" in text and "ds:" not in str(kb)


def test_daily_cap(env, monkeypatch):
    _mail_ready(monkeypatch)
    monkeypatch.setattr(Configuration, "MAX_MAILS_PER_DAY", 0)
    monkeypatch.setattr(Mailer, "send_application", lambda *a: pytest.fail("must not send"))
    job_id = Tracker.record_sent(dict(ROW), "k1")
    Commands.start_mail_flow(job_id)
    draft_id = int(str(env["reply"][-1][1]).split("ds:")[1].split("'")[0])
    Commands.send_draft(draft_id, int(OWNER), 7)
    assert "Daily limit" in env["reply"][-1][0]


def test_tracker_commands_and_export(env):
    a = Tracker.record_sent(dict(ROW), "k1")
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": f"/interview {a}"}})
    assert Tracker.get_job(a)["_status"] == "interview"
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": "/tracker"}})
    assert "Interview (1)" in env["reply"][-1][0] and "Python Developer" in env["reply"][-1][0]
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": "/export"}})
    method, payload, files = env["api"][-1]
    assert method == "sendDocument" and b"Python Developer" in files["document"][1]
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": "/applied"}})
    assert "Use it like" in env["reply"][-1][0]


def test_mailer_validation_and_smtp(monkeypatch, tmp_path):
    resume = tmp_path / "r.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr(Configuration, "RESUME_PATH", str(resume))
    monkeypatch.setattr(Configuration, "SMTP_USER", "me@gmail.com")
    monkeypatch.setattr(Configuration, "SMTP_APP_PASSWORD", "abcd")
    assert not Mailer.send_application("bad", "s", "b")[0]

    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None): captured["host"] = (host, port)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, u, p): captured["login"] = (u, p)
        def send_message(self, msg): captured["msg"] = msg

    monkeypatch.setattr(Mailer.smtplib, "SMTP_SSL", FakeSMTP)
    ok, _ = Mailer.send_application("hr@acme.com", "Hello", "Body text")
    msg = captured["msg"]
    assert ok and captured["login"] == ("me@gmail.com", "abcd")
    assert msg["To"] == "hr@acme.com" and msg["Subject"] == "Hello"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["Harshal_Pawar_Resume.pdf"]


def test_test_command_sends_a_working_sample_card(env, monkeypatch):
    sent = []
    monkeypatch.setattr(Commands.Digest, "send_message", lambda text, reply_markup=None: sent.append((text, reply_markup)) or True)
    _mail_ready(monkeypatch, email="")
    Commands._process_update({"message": {"chat": {"id": int(OWNER)}, "text": "/test"}})
    text, kb = sent[-1]
    assert "TEST - Python Developer" in text and "m:" in str(kb)
    job_id = int(str(kb).split("m:")[1].split("'")[0])
    Commands._process_update({"callback_query": _cb(f"m:{job_id}")})
    assert "no HR email found" in env["reply"][-1][0]


def test_placeholders_are_fixed_or_block_sending(env, monkeypatch):
    from job_alert_bot.email_drafting import Draft
    parsed = Draft._parse_response("SUBJECT: Hi\nBODY:\nHi [Recruiter's Name],\n\nI am interested.\nHarshal")
    assert parsed["body"].startswith("Hi there,") and "[" not in parsed["body"]
    assert Draft.has_placeholder("Call me on [Your Phone]") and not Draft.has_placeholder("Hello there")

    _mail_ready(monkeypatch)
    monkeypatch.setattr(Commands.Draft, "draft_email", lambda job, to: {"subject": "S", "body": "Regards, [Your Name]"})
    job_id = Tracker.record_sent(dict(ROW), "k9")
    Commands.start_mail_flow(job_id)
    text, kb = env["reply"][-1]
    assert "[placeholder]" in text and "ds:" not in str(kb) and "dr:" in str(kb)
