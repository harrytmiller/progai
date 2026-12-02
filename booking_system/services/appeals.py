"""No-show appeals, forgiving no-shows and manual restrictions.

Policy used (nothing new is invented):
* A person with a verified university record can appeal their recorded
  no-shows, a restriction or an admin's suspension of their account, one
  pending appeal at a time (from their account page, or a guest from the page
  of one of their bookings).
* Only an admin decides. Approving forgives every counted no-show (the
  no_show_events rows are kept, marked forgiven, so the count goes back to 0)
  and lifts any restriction and suspension. Rejecting needs notes for the
  person and changes nothing else. Either way the person is told.
* An admin can restrict or un-restrict a record at any time, with a reason;
  the restriction applies whether the person books with an account or as a guest.
Every action is audited.
"""

import logging

from .. import codes
from ..db import transaction
from ..permissions import can
from ..repositories import (
    AppealRepository,
    AuditRepository,
    DirectoryRepository,
    NoShowRepository,
    UserRepository,
)
from ..timeutil import institution_now, utc_stamp
from ..validation import ValidationError
from .booking import BookingError, BookingService, identity
from .common import refuse_own
from .notifications import Notifier

log = logging.getLogger("booking.appeals")


def _home(user):
    """Where a person sees their record: the account page, or (a guest, who
    has no account) the booking page."""
    return "/book" if user["is_guest"] else "/account/"


class AppealService:
    def __init__(self, conn, clock=institution_now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.users = UserRepository(conn)
        self.directory = DirectoryRepository(conn)
        self.appeals = AppealRepository(conn)
        self.no_shows = NoShowRepository(conn)
        self.audit = AuditRepository(conn)
        self.notifier = Notifier(conn, base_url)
        self.bookings = BookingService(conn, clock, base_url)

    def _now(self):
        return utc_stamp(self.clock())          # a record-keeping timestamp (UTC, v12)

    def _verified_user(self, user_id):
        user = self.users.get(user_id)
        role, key = identity(user)
        if not key:
            raise BookingError("Appeals and restrictions apply to accounts linked to a "
                               "university record.", codes.IDENTITY_VERIFICATION_FAILED)
        return user, role, key

    def _require_admin(self, actor_id):
        actor = self.users.get(actor_id) if actor_id else None
        if not can(actor, "manage_bookings"):
            raise BookingError("Only an admin can do that.", codes.PERMISSION_DENIED)

    # ------------------------------------------------------------- appeals
    def submit(self, user_id, reason):
        reason = (reason or "").strip()
        if not 10 <= len(reason) <= 2000:
            raise ValidationError("Please explain in 10 to 2000 characters.")
        with transaction(self.conn):
            user, role, key = self._verified_user(user_id)
            record = self.directory.get(role, key)
            if not (record["no_show_count"] or record["is_restricted"]
                    or self._suspended(user)):
                raise BookingError("There are no no-shows, restrictions or suspensions to "
                                   "appeal.", codes.VALIDATION_FAILED)
            if any(a["status"] == "pending" for a in self.appeals.for_identity(role, key)):
                raise BookingError("You already have an appeal waiting for a decision.",
                                   codes.VALIDATION_FAILED)
            appeal_id = self.appeals.add(role, key, reason)
            self.audit.add("appeal_submitted", "appeal", appeal_id, user_id, {"role": role})
            self.notifier.notify(user_id, "Appeal received",
                                 f"We've received your appeal #{appeal_id}. The Learning "
                                 "Resources team will review it and tell you the decision.",
                                 _home(user), kind="appeal_submitted", appeal_id=appeal_id)
            self.notifier.notify_admins(
                "Appeal waiting for a decision",
                f"{user['full_name']} ({role} {key}) appealed"
                + (" their booking suspension" if record["is_restricted"] or self._suspended(user)
                   else f" {record['no_show_count']} recorded no-show(s)") + f". Why: {reason}",
                "/admin/requests", kind="admin_request", appeal_id=appeal_id,
                exclude_user=user_id)
        log.info("No-show appeal %s submitted by user %s", appeal_id, user_id)
        return appeal_id

    def decide(self, appeal_id, reviewer_id, approve, notes=""):
        notes = (notes or "").strip()[:1000] or None
        if not approve and not notes:
            raise ValidationError("Say why the appeal is rejected: the person is told.")
        with transaction(self.conn):
            self._require_admin(reviewer_id)
            appeal = self.appeals.get(appeal_id)
            if appeal is None:
                raise BookingError("That appeal doesn't exist.", codes.NOT_FOUND)
            user = self.users.get_by_identity(appeal["applicant_role"], appeal["institutional_id"])
            if user is not None:
                refuse_own(user["user_id"], reviewer_id, "appeal")
            status = "approved" if approve else "rejected"
            if not self.appeals.decide(appeal_id, status, notes, reviewer_id, self._now()):
                raise BookingError("This appeal has already been decided.",
                                   codes.INVALID_STATUS_TRANSITION)
            if approve and user is not None:
                self._forgive(user, reviewer_id, f"appeal #{appeal_id} approved")
                if user["suspended_until"]:
                    self.users.set_suspension(user["user_id"], None, None)
            if approve:
                self.directory.set_restricted(appeal["applicant_role"],
                                              appeal["institutional_id"], False)
            self.audit.add(f"appeal_{status}", "appeal", appeal_id, reviewer_id,
                           {"notes_given": bool(notes)})
            if user is not None:
                outcome = ("approved: your past no-shows no longer count and any restriction "
                           "or suspension is lifted" if approve else "not approved")
                self.notifier.notify(user["user_id"], f"Your appeal was {status}",
                                     f"Your appeal #{appeal_id} was {outcome}."
                                     + (f" Note from the team: {notes}" if notes else ""),
                                     _home(user), kind=f"appeal_{status}", appeal_id=appeal_id)

    # ----------------------------------------------- forgive / restrict (admin)
    def _forgive(self, user, actor_id, reason):
        """Every counted no-show stops counting (kept, marked forgiven); an
        automatic restriction goes with them."""
        role, key = identity(user)
        count = self.no_shows.forgive(user["user_id"], role, key)
        self.bookings.apply_no_show_rule(user)
        self.audit.add("no_shows_forgiven", "user", user["user_id"], actor_id,
                       {"reason": reason, "forgiven": count})

    def forgive_no_shows(self, user_id, actor_id, reason="admin"):
        with transaction(self.conn):
            self._require_admin(actor_id)
            user = self.users.get(user_id)
            if user is None:
                raise BookingError("That person doesn't exist.", codes.NOT_FOUND)
            self._forgive(user, actor_id, reason)

    def set_restriction(self, user_id, restricted, actor_id, reason=""):
        _user, role, key = self._verified_user(user_id)
        self.set_record_restriction(role, key, restricted, actor_id, reason)

    def set_record_restriction(self, role, key, restricted, actor_id, reason=""):
        """Restrict or lift a university record, whether or not the person has
        an account (it applies to their guest bookings too)."""
        reason = (reason or "").strip()[:200]
        if restricted and not reason:
            raise ValidationError("Give a reason for the restriction.")
        with transaction(self.conn):
            self._require_admin(actor_id)
            if role not in DirectoryRepository.TABLES or self.directory.get(role, key) is None:
                raise BookingError("That university record doesn't exist.", codes.NOT_FOUND)
            self.directory.set_restricted(role, key, restricted, by="admin")
            self.audit.add("restricted" if restricted else "restriction_lifted", "directory",
                           f"{role}:{key}", actor_id, {"reason": reason or None})
            user = self.users.get_by_identity(role, key)
            if user is None:
                return
            how, link = self.bookings.appeal_how(user)
            self.notifier.notify(user["user_id"],
                                 "Booking restricted" if restricted else "Restriction lifted",
                                 ("You can't make new bookings for now"
                                  + (f": {reason}" if reason else "")
                                  + f". If you think this is wrong, {how}.") if restricted
                                 else "You can make bookings again.",
                                 link if restricted else "/book",
                                 kind="restriction" if restricted else "restriction_lifted")

    def _suspended(self, user):
        """An admin's suspension of the account that hasn't ended."""
        return bool(user["suspended_until"]
                    and user["suspended_until"] >= self.clock().date().isoformat())

    def suspend(self, user_id, until, reason, actor_id):
        """Admin: no new bookings on this account until ``until`` (a date).
        Existing bookings are kept. The person is told, and can appeal."""
        with transaction(self.conn):
            self._require_admin(actor_id)
            user = self.users.get(user_id)
            if user is None:
                raise BookingError("That person doesn't exist.", codes.NOT_FOUND)
            refuse_own(user_id, actor_id, "suspension")
            self.users.set_suspension(user_id, until.isoformat(), reason or None)
            self.audit.add("suspended", "user", user_id, actor_id,
                           {"until": until.isoformat(), "reason": reason or None})
            how, link = self.bookings.appeal_how(user)
            self.notifier.notify(
                user_id, "Your booking access is suspended",
                f"You can't make new bookings until {until:%A} {until.day} {until:%B %Y}"
                + (f". Reason: {reason}" if reason else "") + ". Existing bookings are kept. "
                f"If you think this is wrong, {how}.", link, kind="restriction")

    def unsuspend(self, user_id, actor_id):
        with transaction(self.conn):
            self._require_admin(actor_id)
            user = self.users.get(user_id)
            if user is None:
                raise BookingError("That person doesn't exist.", codes.NOT_FOUND)
            self.users.set_suspension(user_id, None, None)
            self.audit.add("suspension_lifted", "user", user_id, actor_id, {})
            if user["suspended_until"]:
                self.notifier.notify(user_id, "Suspension lifted",
                                     "Your booking access is back: you can make bookings again.",
                                     "/book", kind="restriction_lifted")
