"""Accounts: email verification codes, identity, login throttling and erasure.

Email verification answers three problems found in review:
* Anyone who knew a guest's email and University ID could book in their name
  or register and take over their bookings. Now every guest booking and every
  registration is confirmed with a code sent to that email address.
* Forms used to say "an account already uses that email", which told an
  attacker who is registered. Now every case gets the same response ("check
  your email"); only the inbox owner learns what happened.
* Codes can't be brute-forced: at most 3 sent per address per 15 minutes,
  5 guesses per code, and each guess is counted atomically *before* it is
  checked, so parallel requests can't sneak extra guesses in.

What a pending registration or booking contains (including the password hash)
is stored with the code in the database, not in the browser's cookie.
"""

import json
import logging
import secrets
from datetime import datetime

from ..db import Status, transaction
from ..repositories import (BookingRepository, EmailRepository, LoginAttemptRepository,
                            UserRepository, VerificationCodeRepository)
from ..security import (CODE_LIFETIME, MAX_CODE_ATTEMPTS, code_matches, hash_code,
                        lockout_remaining, new_code)
from ..validation import ValidationError
from .notifications import Notifier

log = logging.getLogger("booking.accounts")

MAX_CODES_PER_WINDOW = 3          # codes (or notices) per address per CODE_LIFETIME


class AccountService:
    def __init__(self, conn, clock=datetime.now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.users = UserRepository(conn)
        self.codes = VerificationCodeRepository(conn)
        self.attempts = LoginAttemptRepository(conn)
        self.notifier = Notifier(conn, base_url)

    def _now(self):
        return self.clock().isoformat(timespec="seconds")

    # ------------------------------------------------------------- codes
    def _record_send(self, email, purpose, code_hash, payload):
        """Store a code row if the per-address limit allows. Returns False when
        the limit is reached (the caller still shows the same page)."""
        now = self.clock()
        since = (now - CODE_LIFETIME).isoformat(timespec="seconds")
        if self.codes.sent_since(email, purpose, since) >= MAX_CODES_PER_WINDOW:
            log.warning("Code limit reached for %s (%s)", email, purpose)
            return False
        self.codes.add(email, purpose, code_hash, (now + CODE_LIFETIME).isoformat(timespec="seconds"),
                       now.isoformat(timespec="seconds"),
                       json.dumps(payload) if payload is not None else None)
        return True

    def send_code(self, email, purpose, intro, payload=None):
        code = new_code()
        with transaction(self.conn):
            if not self._record_send(email, purpose, hash_code(code, email), payload):
                return False
            self.notifier.email(email, "Your Campus Resource Booking code",
                                f"{intro}\n\nYour code is: {code}\n\nIt expires in "
                                f"{int(CODE_LIFETIME.total_seconds() // 60)} minutes. If you "
                                "didn't ask for this, you can ignore this email.")
        return True

    def _send_notice(self, email, purpose, subject, body):
        """For addresses that already have an account: no usable code, just a notice.
        It still counts towards the limit, so resending behaves the same either way."""
        with transaction(self.conn):
            if self._record_send(email, purpose, "unusable:" + secrets.token_hex(16), None):
                self.notifier.email(email, subject, body)

    def verify_code(self, email, purpose, code):
        """Check `code`. Returns the code row (with its payload); does NOT use it up -
        call consume_code() inside the transaction that acts on it."""
        row = self.codes.active(email, purpose, self._now())
        if row is None:
            raise ValidationError("That code is wrong or has expired. Check the latest email, "
                                  "or request a new code.")
        if not self.codes.reserve_attempt(row["code_id"], MAX_CODE_ATTEMPTS):
            raise ValidationError("Too many wrong codes. Request a new code.")
        if not code_matches(row["code_hash"], code, email):
            raise ValidationError("That code is wrong or has expired. Check the latest email, "
                                  "or request a new code.")
        return row

    def consume_code(self, code_id):
        self.codes.mark_used(code_id, self._now())

    def pending(self, email, purpose):
        payload = self.codes.latest_payload(email, purpose)
        return json.loads(payload) if payload else None

    # ------------------------------------------------------- identity
    def resolve_identity(self, email, university_id):
        """Decide which record a *verified* email address may use.

        Returns the guest record for this email (or None for a new person).
        Refuses if a registered account owns the email or the University ID.
        If an unverified-for-this-ID guest record holds the University ID under a
        different email, the verified owner wins: that record loses the ID (logged
        for the team to review), so nobody can block someone by squatting their ID.
        """
        by_email = self.users.get_by_email(email)
        if by_email and not by_email["is_guest"]:
            raise ValidationError("You already have an account. Please log in.")
        by_id = self.users.get_by_university_id(university_id)
        if by_id and (by_email is None or by_id["user_id"] != by_email["user_id"]):
            if not by_id["is_guest"]:
                raise ValidationError("That University ID is already registered to another "
                                      "account. Contact the Learning Resources team.")
            self.users.set_university_id(by_id["user_id"], f"G{by_id['user_id']:07d}")
            log.warning("University ID %s moved from guest %s (%s) to verified %s", university_id,
                        by_id["user_id"], by_id["email"], email)
        if by_email and by_email["university_id"] != university_id:
            self.users.set_university_id(by_email["user_id"], university_id)
        return by_email["user_id"] if by_email else None

    # ------------------------------------------------------- registration
    def start_registration(self, details):
        """Email a code (or, if the email is already registered, a notice).
        The caller shows the same "check your email" page either way."""
        email = details["email"]
        existing = self.users.get_by_email(email)
        if existing and not existing["is_guest"]:
            self._send_notice(email, "register", "You already have an account",
                              "Someone (hopefully you) tried to register with this email "
                              "address, but you already have an account. Just log in - "
                              "no new account was created.")
            return
        intro = ("Use this code to finish creating your account." if existing is None else
                 "Use this code to turn your guest bookings into a full account.")
        self.send_code(email, "register", intro, payload=details)

    def resend_registration(self, email):
        details = self.pending(email, "register")
        if details:
            self.start_registration(details)
        else:   # an already-registered address: same behaviour as the first request
            self._send_notice(email, "register", "You already have an account",
                              "Someone asked to register this email address again. You already "
                              "have an account - just log in.")

    def payload_for(self, row, nonce):
        """The pending details stored with a verified code, but only if they were
        created by the same browser (matching nonce). Otherwise someone else's
        later request for the same email could be completed with this code."""
        details = json.loads(row["payload"]) if row["payload"] else None
        if not details or not nonce or not secrets.compare_digest(
                str(details.get("nonce", "")), str(nonce)):
            raise ValidationError("That code is wrong or has expired. Check the latest email, "
                                  "or request a new code.")
        return details

    def complete_registration(self, email, code, nonce):
        """Verify the code, then create the account (or upgrade a guest record)."""
        row = self.verify_code(email, "register", code)
        details = self.payload_for(row, nonce)
        with transaction(self.conn):
            guest_id = self.resolve_identity(email, details["university_id"])
            if guest_id:
                self.users.upgrade_guest(guest_id, details["full_name"], details["password_hash"],
                                         details["department_id"], details["course"])
                user_id = guest_id
            else:
                user_id = self.users.create(details["university_id"], details["full_name"],
                                            email, details["password_hash"], role="student",
                                            department_id=details["department_id"],
                                            course=details["course"])
            self.consume_code(row["code_id"])
        log.info("Account %s registered (user %s%s)", email, user_id,
                 ", upgraded from guest" if guest_id else "")
        return user_id

    # -------------------------------------------------------- guests
    def start_guest_verification(self, email, payload=None):
        existing = self.users.get_by_email(email)
        if existing and not existing["is_guest"]:
            self._send_notice(email, "guest", "Please log in to book",
                              "Someone tried to book as a guest with this email address. "
                              "Because you have an account, please log in to book. "
                              "Nothing was booked.")
            return
        self.send_code(email, "guest", "Use this code to confirm your booking.", payload=payload)

    # -------------------------------------------------------- login
    def begin_login_attempt(self, email, ip_address, settings):
        """Check the lockout and record a (provisional) failed attempt in ONE
        transaction, so parallel requests are counted one after another.
        Returns (minutes_locked, attempt_id)."""
        with transaction(self.conn):
            locked = lockout_remaining(self.attempts, email, ip_address or "", self.clock(),
                                       settings.get_int("lockout_threshold", 5),
                                       settings.get_int("lockout_minutes", 15))
            if locked:
                return locked, None
            return 0, self.attempts.add(email, ip_address or "", False, self._now())

    def login_succeeded(self, attempt_id, user_id):
        with transaction(self.conn):
            self.attempts.mark_success(attempt_id)
            self.users.record_login(user_id, self._now())

    # -------------------------------------------------------- erasure
    def anonymise(self, user_id, actor_id=None):
        """Erase personal data, cancel future bookings, keep anonymous history."""
        from .booking import BookingService
        service = BookingService(self.conn, self.clock)
        today = self.clock().date().isoformat()
        with transaction(self.conn):
            user = self.users.get(user_id)
            if user is None:
                return
            # Anonymise FIRST: this also takes them off every waiting list, so
            # cancelling their bookings below can't re-book them from their own list.
            self.users.anonymise(user_id, self._now())
            for booking in BookingRepository(self.conn).for_user(user_id, today):
                if booking["status_id"] == Status.CONFIRMED:
                    service._cancel(booking, actor_id or user_id, "account deleted")
            self.attempts.delete_for_email(user["email"])
            EmailRepository(self.conn).delete_to(user["email"])
            self.conn.execute("DELETE FROM verification_codes WHERE email = ?", (user["email"],))
        log.info("User %s anonymised (requested by %s)", user_id, actor_id)

    def delete_or_anonymise(self, user_id, actor_id=None):
        """Hard-delete someone with no history; anonymise anyone with bookings."""
        if self.users.booking_count(user_id):
            self.anonymise(user_id, actor_id)
            return "anonymised"
        with transaction(self.conn):
            user = self.users.get(user_id)
            self.attempts.delete_for_email(user["email"])
            EmailRepository(self.conn).delete_to(user["email"])
            self.conn.execute("DELETE FROM verification_codes WHERE email = ?", (user["email"],))
            self.users.delete(user_id)
        log.info("User %s deleted (requested by %s)", user_id, actor_id)
        return "deleted"
