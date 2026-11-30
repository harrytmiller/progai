"""Deliver queued emails from the outbox.

MAIL_BACKEND = "console"  (default) logs each email and marks it sent: good for
                          a demo, where the code appears in the server window
                          and on the admin Outbox page.
MAIL_BACKEND = "smtp"     sends through SMTP_HOST:SMTP_PORT (optionally with
                          STARTTLS and SMTP_USER / SMTP_PASSWORD).

A failed send is retried on the next delivery run, up to 5 attempts.
"""

import logging
import smtplib
from email.message import EmailMessage

from ..repositories import EmailRepository

log = logging.getLogger("booking.mail")
MAX_ATTEMPTS = 5


def _send_smtp(config, email):
    message = EmailMessage()
    message["From"] = config.get("MAIL_SENDER", "bookings@uni.example")
    message["To"] = email["to_address"]
    message["Subject"] = email["subject"]
    message.set_content(email["body"])
    with smtplib.SMTP(config.get("SMTP_HOST", "localhost"), int(config.get("SMTP_PORT", 25)),
                      timeout=10) as smtp:
        if config.get("SMTP_STARTTLS"):
            smtp.starttls()
        if config.get("SMTP_USER"):
            smtp.login(config["SMTP_USER"], config.get("SMTP_PASSWORD") or "")
        smtp.send_message(message)


def deliver_pending(conn, config):
    """Send every unsent email. Returns how many were sent."""
    repo = EmailRepository(conn)
    backend = config.get("MAIL_BACKEND", "console")
    sent = 0
    for email in repo.unsent(MAX_ATTEMPTS):
        try:
            if backend == "smtp":
                _send_smtp(config, email)
            else:
                log.info("EMAIL to %s | %s\n%s", email["to_address"], email["subject"],
                         email["body"])
        except (OSError, smtplib.SMTPException) as err:
            repo.mark_failed(email["email_id"], err)
            log.warning("Could not send email #%s to %s: %s", email["email_id"],
                        email["to_address"], err)
            continue
        repo.mark_sent(email["email_id"])
        sent += 1
    return sent
