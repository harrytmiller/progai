"""Deliver queued emails from the outbox, after the change that queued them
has committed (never inside a booking transaction).

MAIL_BACKEND = "console"  (default) displays emails locally and marks them sent.
MAIL_BACKEND = "smtp"     sends through SMTP_HOST:SMTP_PORT using verified
                          "starttls" or "ssl". SMTP_USER and SMTP_PASSWORD
                          configure relay authentication.

Each row goes queued ('pending') -> 'processing' (claimed by one worker with a
conditional UPDATE, so two workers never send it twice) -> 'sent' (with the
Message-ID as provider_message_id) or 'retry_pending' after a failure, and
'failed' once MAX_ATTEMPTS are used up. Retries are spaced out (5, 20, 45, 80
minutes: EmailRepository.unsent), and a pass stops at the first sign that the
relay itself is down, so an outage costs each page at most one failed connection.

During a mail outage, registration and guest codes stay valid for a full
CODE_LIFETIME after delivery. Sign-in and invitation codes keep their original
expiry. Code emails past the delivery limit are dropped.

Unavoidable ambiguity: if a worker dies after the mail server accepted a
message but before marking it sent, the row is still 'processing'. After
STALE_MINUTES it is put back to 'retry_pending' and sent again, so that one
email may arrive twice. Losing it would be worse.
"""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid

from cryptography.fernet import InvalidToken

from ..repositories import (
    EmailRepository,
    PasswordResetRepository,
    VerificationCodeRepository,
)
from ..security import CODE_LIFETIME, epoch_ms, outbox_cipher
from ..timeutil import institution_now, utc_stamp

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
    if secure not in {"ssl", "starttls"}:
        raise smtplib.SMTPException("SMTP requires SSL or STARTTLS")
    host = config.get("SMTP_HOST", "localhost")
    port = int(config.get("SMTP_PORT", 25))
    context = ssl.create_default_context()
    connection = (smtplib.SMTP_SSL(host, port, timeout=10, context=context) if secure == "ssl"
                  else smtplib.SMTP(host, port, timeout=10))
    with connection as smtp:
        if secure == "starttls":
            smtp.starttls(context=context)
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
    resets = PasswordResetRepository(conn)
    clock = config.get("CLOCK") or institution_now
    for email in repo.unsent(MAX_ATTEMPTS):
        if not repo.claim(email["email_id"]):
            continue                                  # another worker has it
        kind = email["notification_type"]
        is_code = kind.endswith("_code")
        if kind == "password_reset" and not resets.mail_is_current(email["email_id"], epoch_ms()):
            repo.give_up(email["email_id"], "Password reset expired or was revoked")
            continue
        stale_hours = 5 / 60 if kind == "login_code" else STALE_CODE_HOURS
        if is_code and email["age_hours"] > stale_hours:
            repo.give_up(email["email_id"], "not sent: the code was too old to be useful")
            continue
        message_id = make_msgid(domain=domain)
        try:
            if email["encrypted"]:
                email = dict(email)
                email["body"] = outbox_cipher(config["SECRET_KEY"]).decrypt(
                    email["body"].encode()).decode()
            if backend == "smtp":
                _send_smtp(config, _message(config, email, message_id))
            elif is_code or email["encrypted"]:
                print(f"EMAIL to {email['to_address']} | {email['subject']}\n{email['body']}",
                      flush=True)
            else:
                log.info("EMAIL to %s | %s\n%s", email["to_address"], email["subject"],
                         email["body"], extra={"multiline": True})
        except InvalidToken:
            repo.give_up(email["email_id"], "Unable to decrypt the queued email")
            continue
        except (OSError, smtplib.SMTPException) as err:
            reason = type(err).__name__ if email["encrypted"] else _clean(err)
            repo.mark_failed(email["email_id"], reason)
            log.warning("Could not send email #%s (%s): %s", email["email_id"],
                        email["notification_type"], reason)
            if isinstance(err, MESSAGE_REFUSED):
                continue                  # this message was refused; try the others
            break                         # the relay is down or hanging: stop this pass
        repo.mark_sent(email["email_id"], message_id)
        if is_code and kind not in {"login_code", "invite_code"}:
            codes.extend_from(email["to_address"], email["notification_type"][:-len("_code")],
                              utc_stamp(clock() + CODE_LIFETIME))
        sent += 1
    return sent
