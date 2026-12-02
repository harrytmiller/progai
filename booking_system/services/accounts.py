"""Accounts: verified institutional identity, email codes, login throttling,
guest-history linking and erasure.

Who someone is comes from the institutional directory, never from what they
type. Registering or booking as a guest needs three things:
1. role (student / staff) + institutional ID + email that are *exactly* one
   directory record (a matching pair alone is not proof of identity, so...)
2. ...a one-time code sent to that directory email address proves the person
   controls it;
3. the name, course / department and role are then copied from the directory.

The response is the same whatever happened ("if those details match a
university record, we've emailed a code"), so the forms can't be used to find
out who is in the directory or who has an account. Codes are only ever sent to
addresses that are in the directory. Limits: 3 codes per address per 15 min,
MAX_CODES_PER_IP per client per 15 min, 5 guesses per code, each guess counted
atomically before it is checked.

What a pending registration or booking contains (including the password hash)
is stored with the code in the database, not in the browser's cookie.
"""

import json
import logging
import secrets
from datetime import timedelta

from .. import codes
from ..db import transaction
from ..permissions import admin_emails, is_admin
from ..repositories import (
    AppealRepository,
    AuditRepository,
    BookingRepository,
    DirectoryRepository,
    EmailRepository,
    LoginAttemptRepository,
    NoShowRepository,
    UserRepository,
    VerificationCodeRepository,
)
from ..security import (
    CODE_LIFETIME,
    MAX_CODE_ATTEMPTS,
    code_matches,
    hash_code,
    lockout_remaining,
    new_code,
    secret_digest,
)
from ..timeutil import UTC_FORMAT, institution_now, parse_utc, utc_stamp
from ..validation import ValidationError
from .booking import BookingError, BookingService
from .notifications import Notifier

log = logging.getLogger("booking.accounts")

MAX_CODES_PER_WINDOW = 3          # codes (or notices) per address per CODE_LIFETIME
WRONG_CODE = "That code is wrong or has expired. Check the latest email, or request a new code."
ALREADY_REGISTERED = "You already have an account. Please log in."


class AccountService:
    MAX_CODES_PER_IP = 10         # codes one client may trigger per CODE_LIFETIME

    def __init__(self, conn, clock=institution_now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.users = UserRepository(conn)
        self.codes = VerificationCodeRepository(conn)
        self.attempts = LoginAttemptRepository(conn)
        self.directory = DirectoryRepository(conn)
        self.audit = AuditRepository(conn)
        self.notifier = Notifier(conn, base_url)

    def _now(self):
        """Now, as record-keeping timestamps are stored (UTC, v12)."""
        return utc_stamp(self.clock())

    # ------------------------------------------------------------- codes
    def _record_send(self, email, purpose, code_hash, payload, ip_address=""):
        """Store a code row if the per-address and per-client limits allow.
        Returns False when a limit is reached (the caller still shows the same page)."""
        now = self.clock()
        since = utc_stamp(now - CODE_LIFETIME)
        if self.codes.sent_since(email, purpose, since) >= MAX_CODES_PER_WINDOW:
            log.warning("Code limit reached for an address (%s)", purpose)
            return False
        if ip_address and self.codes.sent_from_ip_since(ip_address, since) >= \
                self.MAX_CODES_PER_IP:
            log.warning("Code limit reached for client %s (%s)", ip_address, purpose)
            return False
        self.codes.add(email, purpose, code_hash, utc_stamp(now + CODE_LIFETIME), utc_stamp(now),
                       json.dumps(payload) if payload is not None else None, ip_address)
        return True

    def send_code(self, email, purpose, intro, payload=None, ip_address="", *, signing_key=None):
        code = new_code()
        digest = hash_code(code, email)
        if signing_key is not None:
            digest = secret_digest(signing_key, f"email-code-{purpose}", digest)
        with transaction(self.conn):
            if not self._record_send(email, purpose, digest, payload, ip_address):
                return False
            expiry = ("Your sign-in expires 5 minutes after you entered your password."
                      if purpose == "login" else
                      f"It expires in {int(CODE_LIFETIME.total_seconds() // 60)} minutes.")
            self.notifier.email(email, "Your Campus Resource Booking code",
                                f"{intro}\n\nYour code is: {code}\n\n{expiry} If you "
                                "didn't ask for this, you can ignore this email.",
                                kind=f"{purpose}_code")
        return True

    def _send_notice(self, email, purpose, subject, body, ip_address=""):
        """No usable code, just a notice. It still counts towards the limits, so
        resending behaves the same either way."""
        with transaction(self.conn):
            if self._record_send(email, purpose, "unusable:" + secrets.token_hex(16), None,
                                 ip_address):
                self.notifier.email(email, subject, body, kind=f"{purpose}_notice")
                return True
        return False

    def verify_code(self, email, purpose, code, *, signing_key=None, nonce=None):
        """Check `code`. Returns the code row (with its payload); does NOT use it up -
        call consume_code() inside the transaction that acts on it."""
        row = self.codes.active(email, purpose, self._now())
        if row is None:
            raise ValidationError(WRONG_CODE, codes.EMAIL_VERIFICATION_REQUIRED)
        if nonce is not None:
            self.payload_for(row, nonce)
        if not self.codes.reserve_attempt(row["code_id"], MAX_CODE_ATTEMPTS):
            raise ValidationError("Too many wrong codes. Request a new code.",
                                  codes.EMAIL_VERIFICATION_REQUIRED)
        if signing_key is None:
            matches = code_matches(row["code_hash"], code, email)
        else:
            digest = hash_code((code or "").strip(), email)
            keyed = secret_digest(signing_key, f"email-code-{purpose}", digest)
            matches = secrets.compare_digest(row["code_hash"], keyed)
        if not matches:
            log.warning("Wrong %s code entered (code %s, attempt %s)", purpose, row["code_id"],
                        row["attempts"] + 1)
            raise ValidationError(WRONG_CODE, codes.EMAIL_VERIFICATION_REQUIRED)
        return row

    def consume_code(self, code_id):
        """Use a code up. Fails if it was already used (a parallel request won)."""
        if not self.codes.mark_used(code_id, self._now()):
            raise ValidationError(WRONG_CODE, codes.EMAIL_VERIFICATION_REQUIRED)

    def pending(self, email, purpose):
        payload = self.codes.latest_payload(email, purpose)
        return json.loads(payload) if payload else None

    def payload_for(self, row, nonce):
        """The pending details stored with a verified code, but only if they were
        created by the same browser (matching nonce). Otherwise someone else's
        later request for the same email could be completed with this code."""
        details = json.loads(row["payload"]) if row["payload"] else None
        if not details or not nonce or not secrets.compare_digest(
                str(details.get("nonce", "")), str(nonce)):
            raise ValidationError(WRONG_CODE, codes.EMAIL_VERIFICATION_REQUIRED)
        return details

    # ------------------------------------------------------ account status
    def _can_log_in(self, user):
        return (user is not None and not user["is_guest"] and not user["anonymised_at"]
                and user["password_hash"])

    # ------------------------------------------------------- identity
    def directory_match(self, role, institutional_id, email):
        """The directory record for exactly this role + ID + email, or None."""
        return self.directory.match(role, institutional_id, email)

    def _mismatch_notice(self, email, purpose, ip_address):
        """The details didn't match a record. If the email itself belongs to a
        directory record, tell its owner (it may be a typo); never email others."""
        if self.directory.by_email("student", email) or self.directory.by_email("staff", email):
            self._send_notice(email, purpose, "We couldn't match your details",
                              "Someone (hopefully you) used this email address with a student "
                              "number or staff ID that doesn't match your university record, "
                              "so no code was sent. Check the number and whether you chose "
                              "student or staff, then try again.", ip_address)

    def _identity_record(self, role, institutional_id, email):
        """Inside a transaction: the user row for this verified identity.

        Returns (record, row) where row is the account/guest record or None.
        Raises if the identity is no longer valid or already has an account.
        """
        record = self.directory_match(role, institutional_id, email)
        if record is None:
            raise ValidationError("Those details no longer match a university record.",
                                  codes.IDENTITY_VERIFICATION_FAILED)
        row = self.users.get_by_identity(role, institutional_id)
        if row is None:
            # A guest record from before identities were verified, for the same
            # person (same email AND same ID AND same role), is linked, not duplicated.
            legacy = self.users.get_by_email(email)
            if legacy is not None:
                if (legacy["is_guest"] and legacy["role"] == role
                        and legacy["university_id"] == institutional_id
                        and legacy["student_number"] is None and legacy["staff_id"] is None):
                    self.users.link_identity(legacy["user_id"], role, institutional_id,
                                             self._now())
                    row = self.users.get(legacy["user_id"])
                elif not legacy["is_guest"]:
                    raise ValidationError(ALREADY_REGISTERED, codes.ACCOUNT_ALREADY_EXISTS)
                else:
                    raise ValidationError("Those details are linked to a different record. "
                                          "Contact the Learning Resources team.",
                                          codes.IDENTITY_VERIFICATION_FAILED)
        elif not row["is_guest"]:
            raise ValidationError(ALREADY_REGISTERED, codes.ACCOUNT_ALREADY_EXISTS)
        return record, row

    def _profile_from(self, role, record):
        """Name, course and department come from the directory record."""
        if role == "student":
            return {"full_name": record["full_name"], "course": record["course"] or None,
                    "department_id": record["department_id"]}
        return {"full_name": record["full_name"], "course": None,
                "department_id": record["department_id"]}

    def guest_identity(self, role, institutional_id, email):
        """Inside a transaction, after the email code: the guest record to book
        under, created from the directory if this person has none yet."""
        record, row = self._identity_record(role, institutional_id, email)
        profile = self._profile_from(role, record)
        if row is not None:
            self.users.update_profile(row["user_id"], profile["full_name"],
                                      profile["department_id"], profile["course"])
            return row["user_id"], record
        user_id = self.users.create(
            institutional_id, profile["full_name"], record["email"], "", role=role,
            department_id=profile["department_id"], course=profile["course"], is_guest=True,
            student_number=institutional_id if role == "student" else None,
            staff_id=institutional_id if role == "staff" else None, verified_at=self._now())
        self.audit.add("guest_identity_created", "user", user_id, user_id, {"role": role},
                       actor_role="guest")
        return user_id, record

    # ------------------------------------------------------- registration
    def start_registration(self, role, institutional_id, email, password_hash, nonce,
                           ip_address=""):
        """Email a code if the details are exactly one directory record that has no
        account yet; a notice if it already has one; nothing to anyone else.
        Returns True if a code was sent (the caller shows the same page either way)."""
        record = self.directory_match(role, institutional_id, email)
        if record is None:
            self._mismatch_notice(email, "register", ip_address)
            return False
        existing = self.users.get_by_identity(role, institutional_id) or \
            self.users.get_by_email(email)
        if existing is not None and not existing["is_guest"]:
            self._send_notice(email, "register", "You already have an account",
                              "Someone (hopefully you) tried to register with your university "
                              "details, but you already have an account. Just log in - no new "
                              "account was created.", ip_address)
            return False
        intro = ("Use this code to finish creating your account." if existing is None else
                 "Use this code to turn your guest bookings into a full account.")
        return self.send_code(email, "register", intro, payload={
            "role": role, "institutional_id": institutional_id, "email": email,
            "password_hash": password_hash, "nonce": nonce}, ip_address=ip_address)

    def resend_registration(self, email, ip_address=""):
        details = self.pending(email, "register")
        if details:
            self.start_registration(details["role"], details["institutional_id"], email,
                                    details["password_hash"], details["nonce"], ip_address)

    def complete_registration(self, email, code, nonce):
        """Verify the code, then create the account (or turn this person's guest
        record into one, which keeps every earlier guest booking: "linking")."""
        row = self.verify_code(email, "register", code)
        details = self.payload_for(row, nonce)
        role, institutional_id = details["role"], details["institutional_id"]
        return self._activate_account(row, role, institutional_id, email, details["password_hash"])

    def send_invitation(self, role, institutional_id, signing_key, activation_url, actor_id):
        with transaction(self.conn):
            record = self.directory.get(role, institutional_id)
            if record is None:
                raise ValidationError("That university record no longer exists.")
            email = record["email"]
            self._identity_record(role, institutional_id, email)
            conflict = self.users.get_by_university_id(institutional_id)
            if conflict and (conflict["role"], conflict["email"]) != (role, email):
                raise ValidationError("That university ID is already used by another account.")
            now = self._now()
            issued_at = parse_utc(now)
            since = (issued_at - CODE_LIFETIME).strftime(UTC_FORMAT)
            if self.codes.sent_since(email, "invite", since) >= MAX_CODES_PER_WINDOW:
                raise ValidationError("Too many invitations were sent recently. Try again later.")
            code = new_code()
            digest = secret_digest(signing_key, "email-code-invite", hash_code(code, email))
            expires = (issued_at + timedelta(hours=24)).strftime(UTC_FORMAT)
            payload = json.dumps({"role": role, "institutional_id": institutional_id})
            self.codes.add(email, "invite", digest, expires, now, payload)
            self.notifier.email(
                email, "Your Campus Resource Booking invitation",
                f"Open this page to create your account:\n{activation_url}\n\n"
                f"Enter your university email address and this code: {code}\n\n"
                "Use the latest code. It expires in 24 hours.", kind="invite_code")
            self.audit.add("invitation_sent", "directory", institutional_id, actor_id,
                           {"role": role})

    def accept_invitation(self, email, code, signing_key, password_hash):
        row = self.verify_code(email, "invite", code, signing_key=signing_key)
        details = json.loads(row["payload"])
        return self._activate_account(row, details["role"], details["institutional_id"],
                                      email, password_hash)

    def _activate_account(self, row, role, institutional_id, email, password_hash):
        with transaction(self.conn):
            if row["expires_at"] <= self._now():
                raise ValidationError(WRONG_CODE)
            self.consume_code(row["code_id"])         # first: parallel attempts stop here
            record, existing = self._identity_record(role, institutional_id, email)
            profile = self._profile_from(role, record)
            if existing is not None:
                user_id = existing["user_id"]
                self.users.upgrade_guest(user_id, profile["full_name"], password_hash,
                                         profile["department_id"], profile["course"])
                linked = self.users.booking_count(user_id)
            else:
                user_id = self.users.create(
                    institutional_id, profile["full_name"], record["email"],
                    password_hash, role=role, department_id=profile["department_id"],
                    course=profile["course"],
                    student_number=institutional_id if role == "student" else None,
                    staff_id=institutional_id if role == "staff" else None,
                    verified_at=self._now())
                linked = 0
            self.audit.add("registered", "user", user_id, user_id,
                           {"role": role, "linked_bookings": linked}, actor_role=role)
            self.notifier.notify(
                user_id, "Your account is ready",
                f"Welcome, {profile['full_name']}. Your Campus Resource Booking account is "
                "set up and your email address is confirmed."
                + (f" The {linked} booking(s) you made as a guest are now in your account."
                   if linked else "")
                + " You can book, change and cancel from your account page. If you didn't "
                "create this account, contact the Learning Resources team.", "/account/",
                kind="account_created")
        log.info("Account registered (user %s, %s, %d earlier guest booking(s) linked)",
                 user_id, role, linked)
        return user_id

    # -------------------------------------------------------- guests
    def start_guest_verification(self, role, institutional_id, email, payload=None,
                                 ip_address=""):
        """Same rules as registration: a code only for an exact directory match."""
        record = self.directory_match(role, institutional_id, email)
        if record is None:
            self._mismatch_notice(email, "guest", ip_address)
            return False
        existing = self.users.get_by_identity(role, institutional_id) or \
            self.users.get_by_email(email)
        if existing is not None and not existing["is_guest"]:
            self._send_notice(email, "guest", "Please log in to book",
                              "Someone tried to book as a guest with your university details. "
                              "Because you have an account, please log in to book. Nothing "
                              "was booked.", ip_address)
            return False
        return self.send_code(email, "guest", "Use this code to confirm your booking.",
                              payload=payload, ip_address=ip_address)

    # -------------------------------------------------------- legacy accounts
    def link_legacy_accounts(self):
        """Link accounts made before identities were verified, but only where the
        directory has exactly the same ID and email for the account's role."""
        linked = 0
        with transaction(self.conn):
            for user in self.users.legacy_accounts():
                if user["role"] not in ("student", "staff"):
                    continue
                if self.directory_match(user["role"], user["university_id"], user["email"]):
                    if self.users.get_by_identity(user["role"], user["university_id"]):
                        continue
                    self.users.link_identity(user["user_id"], user["role"],
                                             user["university_id"], self._now())
                    self.audit.add("identity_linked", "user", user["user_id"], None,
                                   {"role": user["role"], "by": "legacy link"})
                    linked += 1
        return linked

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
                self._lockout_notice(email)
                return locked, None
            return 0, self.attempts.add(email, ip_address or "", False, self._now())

    def _lockout_notice(self, email):
        """Tell the account holder (at most once a day) that sign-in is paused
        after repeated failures - it may be someone else trying their password."""
        user = self.users.get_by_email(email)
        if self._can_log_in(user):
            self.notifier.notify(
                user["user_id"], "Sign-in paused after failed attempts",
                "There were several failed attempts to sign in to your Campus Resource "
                "Booking account, so signing in is paused for a few minutes. If that was "
                "you, wait and try again (or reset your password). If it wasn't, reset your "
                "password and tell the Learning Resources team.", "/login/forgot",
                kind="security_notice",
                dedup_key=f"lockout:{user['user_id']}:{self.clock().date().isoformat()}")

    def security_notice(self, user_id, subject, body):
        """Tell someone about a change to their sign-in (password, two-step sign-in),
        so they notice one they didn't make."""
        with transaction(self.conn):
            self.notifier.notify(user_id, subject, body + " If this wasn't you, reset your "
                                 "password and contact the Learning Resources team straight "
                                 "away.", "/account/", kind="security_notice")

    def login_succeeded(self, attempt_id, user_id):
        with transaction(self.conn):
            self.attempts.mark_success(attempt_id)
            self.users.record_login(user_id, self._now())

    # -------------------------------------------------------- erasure
    def move_to_record(self, user_id, role, institutional_id, actor_id):
        """Point an account at another university record, e.g. a student who
        became a member of staff. Bookings and history stay with the account;
        no-shows and restrictions belong to each record, so the new one counts
        its own. The account then signs in with the new record's email."""
        from ..validation import validate_institutional_id
        institutional_id = validate_institutional_id(institutional_id)
        if role not in ("student", "staff"):
            raise ValidationError("Choose student or staff.")
        with transaction(self.conn):
            user = self.users.get(user_id)
            if user is None or user["is_guest"] or user["anonymised_at"]:
                raise BookingError("Only student and staff accounts can be moved.",
                                   codes.VALIDATION_FAILED)
            record = self.directory.get(role, institutional_id)
            if record is None:
                raise BookingError(f"There is no {role} record {institutional_id}.",
                                   codes.NOT_FOUND)
            owner = self.users.get_by_identity(role, institutional_id)
            if owner is not None and owner["user_id"] != user_id:
                raise BookingError(f"That record already belongs to account #{owner['user_id']}.",
                                   codes.ACCOUNT_ALREADY_EXISTS)
            clash = self.users.get_by_email(record["email"])
            if clash is not None and clash["user_id"] != user_id:
                raise BookingError(f"{record['email']} is already used by account "
                                   f"#{clash['user_id']}.", codes.ACCOUNT_ALREADY_EXISTS)
            department = record["department_id"]      # the new record's, for either role
            self.conn.execute(
                "UPDATE users SET student_number = ?, staff_id = ?, local_id = NULL, role = ?,"
                " email = ?, full_name = ?, course = ?, department_id = ?,"
                " identity_verified_at = ?, session_version = session_version + 1"
                " WHERE user_id = ?",
                (institutional_id if role == "student" else None,
                 institutional_id if role == "staff" else None, role,
                 record["email"], record["full_name"],
                 record["course"] if role == "student" else None, department, self._now(),
                 user_id))
            self.audit.add("identity_moved", "user", user_id, actor_id,
                           {"from": user["institutional_id"] and
                            f"{user['role']}:{user['institutional_id']}",
                            "to": f"{role}:{institutional_id}"})
            self.notifier.notify(user_id, "Your account now uses your new university record",
                                 f"Your Campus Resource Booking account now uses your {role} "
                                 f"record ({institutional_id}). Sign in with {record['email']}. "
                                 "Your bookings and history are still there.", "/account/",
                                 kind="account_moved")
        log.info("Account %s moved to %s record %s by %s", user_id, role, institutional_id,
                 actor_id)

    def anonymise(self, user_id, actor_id=None):
        """Erase personal data, cancel future bookings, keep anonymous history."""
        service = BookingService(self.conn, self.clock)
        today = self.clock().date().isoformat()
        with transaction(self.conn):
            user = self.users.get(user_id)
            if user is None:
                return
            self._refuse_last_admin(user)
            identity = [(role, key) for role, key in (("student", user["student_number"]),
                                                       ("staff", user["staff_id"])) if key]
            # Anonymise FIRST, so the bookings cancelled below belong to an
            # already-anonymous account.
            self.users.anonymise(user_id, self._now())
            for booking in BookingRepository(self.conn).for_user(user_id, today):
                service.cancel_for_account_closure(booking, actor_id or user_id)
            self._scrub_sign_ups(user["student_number"])
            no_shows = NoShowRepository(self.conn)
            no_shows.delete_for_identity(user_id)
            for role, key in identity:
                AppealRepository(self.conn).delete_for_identity(role, key)
                # their bookings are anonymous now, so nothing counts against the record
                no_shows.delete_for_identity(user_id, role, key)
                service.apply_no_show_rule(None, role, key)
            self.attempts.delete_for_email(user["email"])
            EmailRepository(self.conn).delete_to(user["email"])
            self.conn.execute("DELETE FROM verification_codes WHERE email = ?", (user["email"],))
            self.audit.add("anonymised", "user", user_id, actor_id,
                           {"by": "self" if actor_id == user_id else
                            ("retention" if actor_id is None else "admin")})
        log.info("User %s anonymised (requested by %s)", user_id, actor_id)

    def _scrub_sign_ups(self, student_number):
        """Give up their places at events still to come, and unlink every sign-up
        from their record (the rows stay, anonymously, for attendance counts)."""
        if not student_number:
            return
        self.conn.execute(
            "UPDATE event_attendees SET status = 'cancelled',"
            " cancelled_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),"
            " updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
            " WHERE student_number = ? AND status = 'confirmed'"
            " AND booking_id IN (SELECT booking_id FROM bookings"
            " WHERE booking_date || 'T' || start_time > ?)",
            (student_number, self.clock().isoformat(timespec="minutes")))
        self.conn.execute("UPDATE event_attendees SET student_number = NULL"
                          " WHERE student_number = ?", (student_number,))

    def _refuse_last_admin(self, user):
        """Inside the erasure's transaction (the write lock), so two admins removing
        each other at the same moment can't leave the system with none."""
        if is_admin(user) and self.users.count_admins(admin_emails()) <= 1:
            raise BookingError("This is the only admin account, so it can't be removed.",
                               codes.PERMISSION_DENIED)

    def delete_or_anonymise(self, user_id, actor_id=None):
        """Hard-delete someone with no history; anonymise anyone with bookings."""
        if self.users.booking_count(user_id):
            self.anonymise(user_id, actor_id)
            return "anonymised"
        with transaction(self.conn):
            user = self.users.get(user_id)
            self._refuse_last_admin(user)
            self.attempts.delete_for_email(user["email"])
            EmailRepository(self.conn).delete_to(user["email"])
            self.conn.execute("DELETE FROM verification_codes WHERE email = ?", (user["email"],))
            self._scrub_sign_ups(user["student_number"])
            no_shows = NoShowRepository(self.conn)
            no_shows.delete_for_identity(user_id)
            for role, key in (("student", user["student_number"]), ("staff", user["staff_id"])):
                if key:
                    AppealRepository(self.conn).delete_for_identity(role, key)
                    no_shows.delete_for_identity(user_id, role, key)
                    BookingService(self.conn, self.clock).apply_no_show_rule(None, role, key)
            self.users.delete(user_id)
            self.audit.add("deleted", "user", user_id, actor_id, {})
        log.info("User %s deleted (requested by %s)", user_id, actor_id)
        return "deleted"
