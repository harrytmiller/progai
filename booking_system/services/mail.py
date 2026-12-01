"""Deliver queued emails from the outbox, after the change that queued them
has committed (never inside a booking transaction).

MAIL_BACKEND = "console"  (default) logs each email and marks it sent: good for
                          a demo, where the code appears in the server window
                          and on the admin Outbox page.
MAIL_BACKEND = "smtp"     sends through SMTP_HOST:SMTP_PORT; SMTP_SECURE is
                          "starttls", "ssl" or "none"; SMTP_USER / SMTP_PASSWORD
                          log in. Nothing secret is hard-coded.

Each row goes queued ('pending') -> 'processing' (claimed by one worker with a
conditional UPDATE, so two workers never send it twice) -> 'sent' (with the
Message-ID as provider_message_id) or 'retry_pending' after a failure, and
'failed' once MAX_ATTEMPTS are used up. Retries are spaced out (5, 20, 45, 80
minutes: EmailRepository.unsent), and a pass stops at the first sign that the
relay itself is down, so an outage costs each page at most one failed connection.

Verification codes during a mail outage: a code email that is finally sent
late keeps its code valid for a full CODE_LIFETIME from the moment it went
out; one older than STALE_CODE_HOURS is not sent at all (the person has long
since asked for another).

Unavoidable ambiguity: if a worker dies after the mail server accepted a
message but before marking it sent, the row is still 'processing'. After
STALE_MINUTES it is put back to 'retry_pending' and sent again, so that one
email may arrive twice. Losing it would be worse.
"""

import logging
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

from ..repositories import EmailRepository, VerificationCodeRepository
from ..security import CODE_LIFETIME
from ..timeutil import institution_now

log = logging.getLogger("booking.mail")
MAX_ATTEMPTS = EmailRepository.MAX_ATTEMPTS
STALE_MINUTES = 15
STALE_CODE_HOURS = 24
# the server answered but refused this one message (other messages may still go)
MESSAGE_REFUSED = (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError,
                   smtplib.SMTPNotSupportedError)


def _message(config, email, message_id):
    message = EmailMessage()
    message["From"] = config.get("MAIL_SENDER", "bookings@uni.example")
    message["To"] = email["to_address"]
    message["Subject"] = email["subject"]
    message["Message-ID"] = message_id
    message.set_content(email["body"])
    if email["html_body"]:
        message.add_alternative(email["html_body"], subtype="html")
    return message


def _send_smtp(config, message):
    secure = (config.get("SMTP_SECURE") or "none").lower()
    connect = smtplib.SMTP_SSL if secure == "ssl" else smtplib.SMTP
    with connect(config.get("SMTP_HOST", "localhost"), int(config.get("SMTP_PORT", 25)),
                 timeout=10) as smtp:
        if secure == "starttls":
            smtp.starttls()
        if config.get("SMTP_USER"):
            smtp.login(config["SMTP_USER"], config.get("SMTP_PASSWORD") or "")
        smtp.send_message(message)


def _clean(err):
    """What is kept of an error: one line, short, no message body."""
    return " ".join(str(err).split())[:300] or type(err).__name__


def deliver_pending(conn, config):
    """Send every queued email this worker can claim. Returns how many were sent."""
    repo = EmailRepository(conn)
    repo.reclaim_stale(STALE_MINUTES)
    backend = config.get("MAIL_BACKEND", "console")
    domain = (config.get("MAIL_SENDER") or "bookings@uni.example").rpartition("@")[2]
    sent = 0
    codes = VerificationCodeRepository(conn)
    clock = config.get("CLOCK") or institution_now
    for email in repo.unsent(MAX_ATTEMPTS):
        if not repo.claim(email["email_id"]):
            continue                                  # another worker has it
        is_code = email["notification_type"].endswith("_code")
        if is_code and email["age_hours"] > STALE_CODE_HOURS:
            repo.give_up(email["email_id"], "not sent: the code was too old to be useful")
            continue
        message_id = make_msgid(domain=domain)
        try:
            if backend == "smtp":
                _send_smtp(config, _message(config, email, message_id))
            else:
                log.info("EMAIL to %s | %s\n%s", email["to_address"], email["subject"],
                         email["body"])
        except (OSError, smtplib.SMTPException) as err:
            repo.mark_failed(email["email_id"], _clean(err))
            log.warning("Could not send email #%s (%s): %s", email["email_id"],
                        email["notification_type"], _clean(err))
            if isinstance(err, MESSAGE_REFUSED):
                continue                  # this message was refused; try the others
            break                         # the relay is down or hanging: stop this pass
        repo.mark_sent(email["email_id"], message_id)
        if is_code:
            codes.extend_from(email["to_address"], email["notification_type"][:-len("_code")],
                              (clock() + CODE_LIFETIME).isoformat(timespec="seconds"))
        sent += 1
    return sent
