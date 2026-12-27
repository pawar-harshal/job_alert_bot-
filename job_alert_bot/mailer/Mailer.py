"""
Sends an application email from the user's own Gmail, with the resume
attached. Only ever called from the Telegram "Send" button, i.e. after the
user has seen the exact draft and tapped Send.

Needs a Gmail address plus a Google App Password (Google Account ->
Security -> 2-Step Verification -> App passwords), not the real password.
"""
import mimetypes
import os
import re
import smtplib
from email.message import EmailMessage

from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("mailer.Mailer")

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def is_valid_email(address: str) -> bool:
    return bool(address) and bool(_EMAIL_RE.match(address.strip()))


def is_configured() -> bool:
    return bool(Configuration.SMTP_USER and Configuration.SMTP_APP_PASSWORD)


def resume_available() -> bool:
    return os.path.isfile(Configuration.RESUME_PATH)


def send_application(to_email: str, subject: str, body: str):
    """Returns (ok: bool, message: str). Never raises."""
    if not is_configured():
        return False, "Sending is not set up (smtp_user / smtp_app_password missing in config.ini)."
    if not resume_available():
        return False, f"Resume file not found at {Configuration.RESUME_PATH}."
    to_email = (to_email or "").strip()
    if not is_valid_email(to_email):
        return False, f"'{to_email}' is not a valid email address."

    try:
        msg = EmailMessage()
        msg["From"] = f"{Configuration.SENDER_NAME} <{Configuration.SMTP_USER}>"
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)

        ctype, _ = mimetypes.guess_type(Configuration.RESUME_PATH)
        maintype, subtype = (ctype or "application/pdf").split("/", 1)
        filename = f"{Configuration.SENDER_NAME.replace(' ', '_')}_Resume.pdf"
        with open(Configuration.RESUME_PATH, "rb") as f:
            msg.add_attachment(f.read(), maintype=maintype, subtype=subtype, filename=filename)

        with smtplib.SMTP_SSL(Configuration.SMTP_HOST, Configuration.SMTP_PORT, timeout=30) as smtp:
            smtp.login(Configuration.SMTP_USER, Configuration.SMTP_APP_PASSWORD)
            smtp.send_message(msg)
        log.info("Application email sent to %s.", to_email)
        return True, "sent"
    except smtplib.SMTPAuthenticationError:
        log.error("Gmail rejected the login (wrong address or App Password).")
        return False, "Gmail rejected the login -- check smtp_user and the App Password."
    except Exception as exc:
        log.error("Failed to send application email to %s: %s", to_email, exc)
        return False, f"Could not send: {exc}"
