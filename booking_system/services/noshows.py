"""The no-show rule: counting missed bookings, warnings, temporary
suspensions and restrictions."""

from datetime import date, timedelta

from .. import codes
from ..timeutil import utc_text_to_local
from ..validation import iso
from .common import (
    DEVICE_TYPES,
    _local_text,
    _p,
    identity,
    long_date,
    short_slot,
)


class NoShowRulesMixin:
    """Part of BookingService (``self`` is the service): who is restricted, and
    what happens when someone misses a booking or an event place."""

    def restriction_problems(self, user):
        """Suspension, and a restriction on the person's university record (the
        automatic no-show suspension or an admin's). They apply whether the person
        books with an account or as a guest, on every booking path."""
        problems = []
        if user is None:
            return problems
        today = self.clock().date()
        if user["suspended_until"] and user["suspended_until"] >= iso(today):
            why = f" ({user['suspension_reason']})" if user["suspension_reason"] else ""
            problems.append(_p(codes.BOOKER_RESTRICTED,
                               f"Your account is suspended until "
                               f"{long_date(user['suspended_until'])}{why}. Contact the Learning "
                               "Resources team if this is a mistake."))
        status = self.no_show_status(user["user_id"])
        if status["restricted"] and status["restricted_by"] == "no_show_rule":
            # appeals need a university record; an older account without one can't appeal
            how = (f"You can {self.appeal_how(user)[0]}, or contact the Learning Resources "
                   "team." if self.directory_record(user) is not None else
                   "Contact the Learning Resources team to have them reviewed.")
            until = (f" until {long_date(status['until'])}" if status["until"] else "")
            problems.append(_p(codes.BOOKER_RESTRICTED,
                               f"You missed bookings on two different days, so booking is "
                               f"suspended{until}. {how}"))
        elif status["restricted"]:
            problems.append(_p(codes.BOOKER_RESTRICTED,
                               "Booking is restricted for your university record. Contact the "
                               f"Learning Resources team, or {self.appeal_how(user)[0]}."))
        return problems

    def appeal_how(self, user, source=None):
        """How, and where, a person appeals: from their account page - or, for a
        guest (no account), from the page of one of their bookings (every booking
        email links to one), or by registering, which keeps their guest bookings."""
        if not user["is_guest"]:
            return "appeal from your account page", "/account/"
        booking = self.bookings.get(source[1]) if source and source[0] == "booking" else None
        if booking is not None and booking["user_id"] == user["user_id"]:
            return "appeal from your booking's page (link below)", self.manage_link(booking)
        return ("appeal from the page of any of your bookings (linked in its emails), or "
                "register with your university details and appeal from your account"), "/register"

    def directory_record(self, user):
        if user is None:
            return None
        if user["student_number"]:
            return self.directory.get("student", user["student_number"])
        if user["staff_id"]:
            return self.directory.get("staff", user["staff_id"])
        return None

    def no_show_status(self, user_id):
        """The person's counted no-shows (not voided by a correction or forgiven),
        on how many different days they fell, and whether booking is restricted.
        The university record holds the restriction; an account without a record
        gets the same rule through its own no-shows (a suspension on the account).
        An automatic restriction whose end date has passed no longer counts."""
        ban_days = self.settings.get_int("no_show_ban_days", 14)
        user = self.users.get(user_id) if user_id else None
        role, key = identity(user)
        status = {"count": 0, "days": 0, "ban_days": ban_days, "max": 2,
                  "restricted": False, "restricted_by": None, "until": None,
                  "exempt": bool(user and user["no_show_exempt"])}
        if user is None:
            return status
        status["days"] = self.no_shows.active_days(user_id, role, key)
        record = self.directory_record(user)
        if record is not None:
            today = iso(self.clock().date())
            expired = record["restricted_until"] is not None and record["restricted_until"] < today
            status.update(count=record["no_show_count"],
                          restricted=bool(record["is_restricted"]) and not expired,
                          restricted_by=record["restricted_by"] if record["is_restricted"]
                          and not expired else None,
                          until=record["restricted_until"] if not expired else None)
        else:   # no record to hold a restriction: worked out from the no-shows themselves
            status["count"] = self.no_shows.active_for_user(user_id)
            latest = self.no_shows.latest_active_at(user_id)
            if ban_days and status["days"] >= 2 and latest and not status["exempt"]:
                # (recorded in UTC: the ban counts from the local day it was recorded)
                until = date.fromisoformat(utc_text_to_local(latest)[:10]) + \
                    timedelta(days=ban_days)
                if until >= self.clock().date():
                    status.update(restricted=True, restricted_by="no_show_rule",
                                  until=iso(until))
        return status

    # ============================================================ no-show penalties
    def penalise(self, user_id, source_type, source_id, reason=""):
        """Record ONE no-show for a missed booking or event place (a repeat is a
        no-op; a corrected one marked absent again counts again), then apply the
        no-show rule."""
        user = self.users.get(user_id) if user_id else None
        role, key = identity(user)
        if not (self.no_shows.add(user_id, role, key, source_type, source_id, reason)
                or self.no_shows.unvoid(source_type, source_id)):
            return False
        self.apply_no_show_rule(user, may_restrict=True, source=(source_type, source_id))
        return True

    def void_penalty(self, source_type, source_id, user_id):
        """A corrected outcome: that no-show stops counting (the row is kept)."""
        if self.no_shows.void(source_type, source_id):
            self.apply_no_show_rule(self.users.get(user_id) if user_id else None)

    def _missed_text(self, source):
        if source is None:
            return "a booking"
        kind, source_id = source
        if kind == "booking":
            b = self.bookings.get(source_id)
            if b is not None:
                return (f"booking #{b['booking_id']} ({b['resource_name']}, {short_slot(b)})"
                        + (" - the device wasn't collected"
                           if b["booking_type"] in DEVICE_TYPES else ""))
        a = self.attendees.get_by_id(source_id) if kind == "attendee" else None
        if a is not None:
            e = self.bookings.get(a["booking_id"])
            return f"your place at {e['event_title'] or 'an event'} ({short_slot(e)})"
        return "a booking"

    def apply_no_show_rule(self, user, role=None, key=None, may_restrict=False, source=None):
        """The no-show rule. Only a NEW no-show (``may_restrict``) acts:
          * no-shows on one day only (one, or several that day): a warning email;
          * no-shows on two different days: booking is suspended for
            ``no_show_ban_days`` days (0 = never), every upcoming booking and event
            place is cancelled, and the person is told how to appeal.
        A correction that brings the count back under the rule lifts an automatic
        suspension. A restriction an admin set is never lifted here."""
        if user is not None:
            role, key = identity(user)
        if user is None and not key:
            return
        status = self.no_show_status(user["user_id"]) if user is not None else None
        days = status["days"] if status else self.no_shows.active_days(None, role, key)
        ban_days = self.settings.get_int("no_show_ban_days", 14)
        exempt = bool(user and user["no_show_exempt"])
        record = self.directory.get(role, key) if key else None
        restricted = bool(record and record["is_restricted"])
        auto = bool(record and record["restricted_by"] == "no_show_rule")
        target = f"{role}:{key}" if key else f"user:{user['user_id']}"
        if may_restrict and not exempt and not restricted:
            if ban_days and days >= 2:
                self._ban(user, role, key, ban_days, target, days, source)
            elif user is not None:
                rule = (f" If you miss a booking on another day, booking will be suspended for "
                        f"{ban_days} days and your upcoming bookings cancelled."
                        if ban_days else "")
                how, link = self.appeal_how(user, source)
                self.notifier.notify(
                    user["user_id"], "You missed a booking",
                    f"Warning: {self._missed_text(source)} was recorded as a no-show "
                    "because you didn't check in or cancel it." + rule
                    + " Please cancel bookings you can't make so someone else can use them. "
                    f"If this is wrong, {how}, or contact the Learning Resources team.", link,
                    kind="no_show",
                    dedup_key=f"no_show:{source[0]}:{source[1]}" if source else None,
                    booking_id=source[1] if source and source[0] == "booking" else None)
        elif restricted and auto and (exempt or days < 2):
            self.directory.set_restricted(role, key, False)
            self.events.audit.add("restriction_lifted", "directory", target, None,
                                  {"by": "no_show_rule", "days": days})
            if user is not None:
                self.notifier.notify(user["user_id"], "Restriction lifted",
                                     "Your no-show record was reviewed, so you can make "
                                     "bookings again.", "/book", kind="restriction_lifted")

    def _ban(self, user, role, key, ban_days, target, days, source=None):
        """Suspend booking for ``ban_days`` days and cancel what the person holds."""
        until = self.clock().date() + timedelta(days=ban_days)
        if key:   # (an account without a record: no_show_status works it out)
            self.directory.set_restricted(role, key, True, by="no_show_rule", until=iso(until))
        self.events.audit.add("restricted", "directory" if key else "user", target, None,
                              {"by": "no_show_rule", "days": days, "until": iso(until)})
        if user is None:
            return
        cancelled = self._cancel_everything_upcoming(user)
        how, link = self.appeal_how(user, source)
        self.notifier.notify(
            user["user_id"], "Booking suspended after missed bookings",
            f"You have missed bookings on two different days, so you can't make bookings "
            f"until {until:%A %d %B %Y}."
            + (f" Your {cancelled} upcoming booking(s) and event place(s) were cancelled."
               if cancelled else "")
            + f" If you had a good reason, {how}: an administrator reviews it, and if it is "
            "approved the suspension is lifted straight away.", link,
            kind="restriction_notice")

    def _cancel_everything_upcoming(self, user):
        """A no-show suspension: the person's bookings and requests that haven't
        started, and their confirmed places at events that haven't started."""
        now = self.clock()
        count = 0
        for b in self.bookings.upcoming_for_user(user["user_id"], _local_text(now)):
            self._cancel(b, None, "booking suspended after missed bookings", source="system")
            count += 1
        for a in self.attendees.upcoming_places(user["student_number"], _local_text(now)):
            self.attendees.set_status(a["attendee_id"], "cancelled")
            self.events.audit.add("event_place_cancelled", "event_attendee", a["attendee_id"],
                                  None, {"reason": "no-show suspension"})
            count += 1
        return count

    def lift_expired_restrictions(self):
        """Housekeeping: automatic suspensions whose end date has passed are lifted
        and the no-shows behind them stop counting (a fresh start)."""
        lifted = 0
        for role, key in self.directory.expired_restrictions(iso(self.clock().date())):
            record = self.directory.get(role, key)
            if record["restricted_by"] != "no_show_rule":
                continue
            self.directory.set_restricted(role, key, False)
            self.no_shows.forgive(None, role, key)
            self.events.audit.add("restriction_lifted", "directory", f"{role}:{key}", None,
                                  {"by": "no_show_rule", "reason": "suspension ended"})
            user = self.users.get_by_identity(role, key)
            if user is not None:
                self.notifier.notify(user["user_id"], "You can book again",
                                     "Your booking suspension has ended, so you can make "
                                     "bookings again. Please check in to bookings, or cancel "
                                     "them if you can't come.", "/book",
                                     kind="restriction_lifted")
            lifted += 1
        return lifted
