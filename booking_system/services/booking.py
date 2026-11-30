"""Business rules for bookings.

The BookingService is the one place where booking rules live, so the web
pages, the seed script, housekeeping and the tests all behave the same way.

Two kinds of rule are checked:
* hard rules apply to everyone: the resource exists and is active, it is open
  (campus or resource hours, closures), the group fits, no clash for the
  resource or the person;
* policy rules depend on the person's role: students and guests have the
  tightest limits, staff looser ones, admins none. Policy also covers
  suspensions and the no-show restriction.

Every action that writes runs inside one transaction (``BEGIN IMMEDIATE``), so
it checks and writes atomically, and records an audit event and any
notifications in the same transaction.
"""

import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..db import Status, transaction
from ..permissions import policy_role
from ..repositories import (AvailabilityRepository, BookingRepository, EventRepository,
                            ResourceRepository, SeriesRepository, SettingsRepository,
                            UserRepository, WaitlistRepository)
from ..validation import (from_minutes, iso, parse_date, parse_int, to_minutes,
                          validate_reason, validate_time_range)
from .notifications import Notifier

log = logging.getLogger("booking.service")


class BookingError(Exception):
    """A booking broke one or more rules. `problems` lists each one."""

    def __init__(self, problems):
        if isinstance(problems, str):
            problems = [problems]
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass
class BookingRequest:
    resource_id: int
    booking_date: date
    start_time: str
    end_time: str
    reason: str
    attendees: int = 1

    def __post_init__(self):
        """A request can't even be built with impossible values, so every
        caller (web pages, seed script, tests) gets the same checks."""
        self.resource_id = parse_int(self.resource_id, "Resource", 1)
        self.booking_date = parse_date(self.booking_date)
        self.start_time, self.end_time = validate_time_range(self.start_time, self.end_time)
        self.reason = validate_reason(self.reason)
        self.attendees = parse_int(self.attendees, "Number of people", 1, 500)

    @property
    def duration_minutes(self):
        return to_minutes(self.end_time) - to_minutes(self.start_time)


@contextmanager
def _overlap_as_booking_error():
    """The database trigger is the last line of defence against double booking."""
    try:
        yield
    except sqlite3.IntegrityError as err:
        if "booking_overlap" in str(err):
            raise BookingError("That space was booked by someone else a moment ago.") from None
        raise


def long_date(d):
    d = parse_date(d)
    return f"{d:%A} {d.day} {d:%B %Y}"


def short_slot(b):
    d = parse_date(b["booking_date"])
    return f"{d:%a} {d.day} {d:%b} {b['start_time']}-{b['end_time']}"


def _starts_at(b):
    return datetime.fromisoformat(f"{b['booking_date']}T{b['start_time']}")


def _ends_at(b):
    day = datetime.fromisoformat(f"{b['booking_date']}T00:00")
    return day + timedelta(minutes=to_minutes(b["end_time"]))


# Allowed status changes. Completed / No-show also need the booking to have started.
TRANSITIONS = {
    Status.CONFIRMED: {Status.CANCELLED, Status.COMPLETED, Status.NO_SHOW},
    Status.CANCELLED: {Status.CONFIRMED, Status.COMPLETED, Status.NO_SHOW},
    Status.COMPLETED: {Status.NO_SHOW, Status.CONFIRMED},
    Status.NO_SHOW: {Status.COMPLETED, Status.CONFIRMED},
}


class BookingService:
    def __init__(self, conn, clock=datetime.now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.bookings = BookingRepository(conn)
        self.resources = ResourceRepository(conn)
        self.availability = AvailabilityRepository(conn)
        self.settings = SettingsRepository(conn)
        self.events = EventRepository(conn)
        self.users = UserRepository(conn)
        self.waitlist = WaitlistRepository(conn)
        self.series = SeriesRepository(conn)
        self.notifier = Notifier(conn, base_url)

    # ================================================================ hours
    def opening_window(self, booking_date, resource_id=None):
        """Return (open, close) as HH:MM for that date and resource, or None if
        closed all day. A resource's own hours override the campus hours."""
        booking_date = parse_date(booking_date)
        dow = booking_date.weekday()
        hours = self.availability.resource_hours_for(resource_id, dow) if resource_id else None
        hours = hours or self.availability.hours_for(dow)
        if hours is None or hours["is_closed"]:
            return None
        if self.availability.closure_for(iso(booking_date), resource_id):
            return None
        return hours["open_time"], hours["close_time"]

    def part_day_closures(self, booking_date, resource_id):
        return self.availability.partial_closures(iso(booking_date), resource_id)

    def _closure_clash(self, booking_date, resource_id, start, end):
        for c in self.part_day_closures(booking_date, resource_id):
            if to_minutes(c["start_time"]) < to_minutes(end) and \
                    to_minutes(c["end_time"]) > to_minutes(start):
                return c
        return None

    def slots(self, resource_id, booking_date):
        """Every slot in the day for one resource, flagged free or taken."""
        window = self.opening_window(booking_date, resource_id)
        if window is None:
            return []
        step = self.settings.get_int("slot_minutes", 30)
        taken = self.bookings.for_resource_on(resource_id, iso(booking_date))
        closed = self.part_day_closures(booking_date, resource_id)
        now = self.clock()
        result = []
        for start in range(to_minutes(window[0]), to_minutes(window[1]), step):
            end = start + step
            busy = any(to_minutes(b["start_time"]) < end and to_minutes(b["end_time"]) > start
                       for b in taken)
            busy = busy or any(to_minutes(c["start_time"]) < end and
                               to_minutes(c["end_time"]) > start for c in closed)
            past = datetime.combine(booking_date, datetime.min.time()) + timedelta(minutes=start) <= now
            result.append({"start": from_minutes(start), "end": from_minutes(end),
                           "free": not busy and not past})
        return result

    # ================================================================ rules
    def limits(self, role):
        """Fair-use limits for 'student' (and guests) or 'staff'."""
        prefix = "staff_" if role == "staff" else ""
        defaults = (90, 30, 480) if role == "staff" else (14, 5, 180)
        return {"max_days": self.settings.get_int(f"{prefix}max_advance_days", defaults[0]),
                "max_active": self.settings.get_int(f"{prefix}max_active_bookings", defaults[1]),
                "max_minutes": self.settings.get_int(f"{prefix}max_duration_minutes", defaults[2])}

    def check(self, user_id, request, enforce_policy=True, exclude_id=None, role="student"):
        """Return a list of rule violations (empty list = booking is allowed)."""
        problems = []
        d = request.booking_date
        start, end = request.start_time, request.end_time

        resource = self.resources.get(request.resource_id)
        if resource is None:
            return ["That resource does not exist."]
        if not resource["active"]:
            problems.append(f"{resource['name']} is not currently available for booking.")

        window = self.opening_window(d, request.resource_id)
        if window is None:
            closure = self.availability.closure_for(iso(d), request.resource_id)
            why = f" ({closure['reason']})" if closure and closure["reason"] else ""
            problems.append(f"{resource['name']} is not available on {d:%A} {d.day} {d:%B %Y}{why}.")
        elif to_minutes(start) < to_minutes(window[0]) or to_minutes(end) > to_minutes(window[1]):
            problems.append(f"{resource['name']} can only be booked between {window[0]} and "
                            f"{window[1]} on that day.")
        else:
            closure = self._closure_clash(d, request.resource_id, start, end)
            if closure:
                problems.append(f"{resource['name']} is closed {closure['start_time']}-"
                                f"{closure['end_time']} that day"
                                + (f" ({closure['reason']})." if closure["reason"] else "."))

        if request.attendees > resource["capacity"]:
            problems.append(f"{resource['name']} holds at most {resource['capacity']} "
                            f"{'person' if resource['capacity'] == 1 else 'people'}.")

        if self.bookings.overlapping(request.resource_id, iso(d), start, end, exclude_id):
            problems.append(f"{resource['name']} is already booked during that time.")

        if self.bookings.user_overlapping(user_id, iso(d), start, end, exclude_id):
            problems.append("This person already has another booking at that time.")

        if enforce_policy:
            problems += self._policy_problems(user_id, request, exclude_id, role or "student")
        return problems

    def _policy_problems(self, user_id, request, exclude_id, role):
        problems = []
        now = self.clock()
        today = now.date()
        d = request.booking_date
        step = self.settings.get_int("slot_minutes", 30)
        limits = self.limits(role)

        starts_at = datetime.combine(d, datetime.min.time()) + timedelta(
            minutes=to_minutes(request.start_time))
        if starts_at <= now:
            problems.append("You cannot book a time that has already passed.")
        if d > today + timedelta(days=limits["max_days"]):
            problems.append(f"Bookings can be made up to {limits['max_days']} days in advance.")
        if request.duration_minutes > limits["max_minutes"]:
            m = limits["max_minutes"]
            problems.append(f"A single booking can be at most {m // 60}h"
                            f"{'' if m % 60 == 0 else f' {m % 60}m'}.")
        if to_minutes(request.start_time) % step or to_minutes(request.end_time) % step:
            problems.append(f"Times must be on {step}-minute boundaries.")
        upcoming = self.bookings.count_upcoming_for_user(user_id, iso(today),
                                                         now.strftime("%H:%M"), exclude_id)
        if upcoming >= limits["max_active"]:
            problems.append(f"You already have {upcoming} upcoming bookings "
                            f"(limit {limits['max_active']}). Cancel one to book another.")

        user = self.users.get(user_id) if user_id and user_id > 0 else None
        if user is not None:
            if user["suspended_until"] and user["suspended_until"] >= iso(today):
                why = f" ({user['suspension_reason']})" if user["suspension_reason"] else ""
                problems.append(f"Your account is suspended until "
                                f"{long_date(user['suspended_until'])}{why}. "
                                "Contact the Learning Resources team if this is a mistake.")
            status = self.no_show_status(user_id)
            if status["restricted_until"]:
                problems.append(
                    f"You have missed {status['count']} bookings in the last "
                    f"{status['window']} days, so new bookings are paused until "
                    f"{long_date(status['restricted_until'])}. Contact the Learning "
                    "Resources team if you had a good reason.")
        return problems

    def no_show_status(self, user_id, today=None):
        """How many recent no-shows count against this person, and whether
        (and until when) they are restricted from booking."""
        today = today or self.clock().date()
        window = self.settings.get_int("no_show_window_days", 30)
        limit = self.settings.get_int("max_no_shows", 3)
        user = self.users.get(user_id)
        if user is None:
            return {"count": 0, "max": limit, "window": window, "restricted_until": None,
                    "exempt": False}
        since = today - timedelta(days=window)
        dates = self.bookings.no_show_dates(user_id, iso(since), user["no_show_reset_at"])
        restricted = None
        if limit > 0 and len(dates) >= limit and not user["no_show_exempt"]:
            restricted = parse_date(dates[limit - 1]) + timedelta(days=window + 1)
        return {"count": len(dates), "max": limit, "window": window,
                "restricted_until": restricted, "exempt": bool(user["no_show_exempt"])}

    # ============================================================ create / change
    def create(self, user_id, request, enforce_policy=True, role="student", actor_id=None,
               notify=True):
        # BEGIN IMMEDIATE takes the write lock before checking, so no other
        # request can book the slot between our check and our insert.
        with transaction(self.conn), _overlap_as_booking_error():
            problems = self.check(user_id, request, enforce_policy, role=role)
            if problems:
                raise BookingError(problems)
            booking_id = self.bookings.create(user_id, request.resource_id,
                                              iso(request.booking_date), request.start_time,
                                              request.end_time, request.reason,
                                              request.attendees, created_by=actor_id or user_id)
            booking = self.bookings.get(booking_id)
            self.events.add(booking_id, actor_id or user_id, "created", short_slot(booking))
            if notify:
                self._notify_confirmed(booking)
        log.info("Booking #%s created for user %s (%s %s-%s, resource %s)", booking_id, user_id,
                 iso(request.booking_date), request.start_time, request.end_time,
                 request.resource_id)
        return booking_id

    def _manage_link(self, booking):
        if booking["is_guest"]:
            return f"/booking/{booking['manage_token']}"
        return "/account/"

    def _notify_confirmed(self, booking):
        body = (f"Your booking is confirmed: {booking['resource_name']} "
                f"({booking['location'] or 'location TBC'}) on {short_slot(booking)}, "
                f"reference #{booking['booking_id']}. Please check in when you arrive.")
        if booking["is_guest"]:
            body += " Use the link below to change or cancel it."
        self.notifier.notify(booking["user_id"], f"Booking confirmed: {booking['resource_name']}",
                             body, self._manage_link(booking))

    def reschedule(self, booking_id, request, enforce_policy=False, role="student",
                   actor_id=None, is_admin=False):
        """Move a confirmed booking that hasn't started to a new date/time.
        (Admins change other statuses through admin_update.)"""
        with transaction(self.conn), _overlap_as_booking_error():
            booking = self._get_or_fail(booking_id)
            if booking["status_id"] != Status.CONFIRMED:
                raise BookingError(f"Only confirmed bookings can be moved (this one is "
                                   f"{booking['status']}).")
            if not is_admin and _starts_at(booking) <= self.clock():
                raise BookingError("This booking has already started, so it can't be moved.")
            problems = self.check(booking["user_id"], request, enforce_policy,
                                  exclude_id=booking_id, role=role)
            if problems:
                raise BookingError(problems)
            self.bookings.update(booking_id, resource_id=request.resource_id,
                                 booking_date=iso(request.booking_date),
                                 start_time=request.start_time, end_time=request.end_time,
                                 reason=request.reason, attendees=request.attendees,
                                 checked_in_at=None, reminder_sent_at=None)
            moved = self.bookings.get(booking_id)
            actor = actor_id or booking["user_id"]
            self.events.add(booking_id, actor, "rescheduled",
                            f"{short_slot(booking)} -> {short_slot(moved)}")
            if actor != booking["user_id"]:
                self.notifier.notify(booking["user_id"], "Your booking was changed",
                                     f"The Learning Resources team moved booking "
                                     f"#{booking_id} from {short_slot(booking)} to "
                                     f"{short_slot(moved)} ({moved['resource_name']}).",
                                     self._manage_link(moved))
            self._offer_waitlist(booking["resource_id"], booking["booking_date"])

    def cancel(self, booking_id, actor_id=None, is_admin=False, reason=None):
        """Cancel a booking. People may only cancel their own future bookings."""
        with transaction(self.conn):
            booking = self._get_or_fail(booking_id)
            if not is_admin:
                if booking["user_id"] != actor_id:
                    raise BookingError("You can only cancel your own bookings.")
                if _starts_at(booking) <= self.clock():
                    raise BookingError("This booking has already started.")
            if booking["status_id"] != Status.CONFIRMED:
                raise BookingError(f"Only confirmed bookings can be cancelled "
                                   f"(this one is {booking['status']}).")
            self._cancel(booking, actor_id, reason)
        log.info("Booking #%s cancelled by user %s", booking_id, actor_id)

    def _cancel(self, booking, actor_id, reason=None):
        self.bookings.update(booking["booking_id"], status_id=Status.CANCELLED)
        self.events.add(booking["booking_id"], actor_id, "cancelled", reason or "")
        if actor_id != booking["user_id"]:
            why = f" Reason: {reason}." if reason else ""
            self.notifier.notify(booking["user_id"], "Your booking was cancelled",
                                 f"Booking #{booking['booking_id']} ({booking['resource_name']}, "
                                 f"{short_slot(booking)}) was cancelled by the Learning "
                                 f"Resources team.{why}", "/book")
        self._offer_waitlist(booking["resource_id"], booking["booking_date"])

    def _validate_transition(self, booking, new_status, slot=None):
        old = booking["status_id"]
        if new_status not in Status.NAMES:
            raise BookingError("Unknown booking status.")
        if new_status == old:
            return
        if new_status not in TRANSITIONS[old]:
            raise BookingError(f"A {Status.NAMES[old]} booking can't become "
                               f"{Status.NAMES[new_status]}.")
        slot = slot or booking
        now = self.clock()
        if new_status in (Status.COMPLETED, Status.NO_SHOW) and _starts_at(slot) > now:
            raise BookingError("This booking hasn't started yet, so it can't be marked "
                               f"{Status.NAMES[new_status]}.")
        if new_status == Status.CONFIRMED and _ends_at(slot) <= now:
            raise BookingError("This booking has already finished; mark it Completed or "
                               "No-show instead.")

    def set_status(self, booking_id, status_id, actor_id=None):
        with transaction(self.conn), _overlap_as_booking_error():
            booking = self._get_or_fail(booking_id)
            if status_id == booking["status_id"]:
                return
            self._validate_transition(booking, status_id)
            if status_id == Status.CANCELLED:
                self._cancel(booking, actor_id)
                return
            if booking["status_id"] == Status.CANCELLED:
                # Re-activating must pass every hard rule again (clash, person, hours...)
                problems = self.check(booking["user_id"], self._request_for(booking),
                                      enforce_policy=False, exclude_id=booking_id)
                if problems:
                    raise BookingError(problems)
            if status_id == Status.NO_SHOW:
                self._record_no_show(booking, actor_id)
                return
            self.bookings.update(booking_id, status_id=status_id)
            self.events.add(booking_id, actor_id, "status_changed",
                            f"{booking['status']} -> {Status.NAMES[status_id]}")

    def admin_update(self, booking_id, request, status_id, actor_id):
        """The admin edit form: slot, details and status change together or not at all."""
        with transaction(self.conn), _overlap_as_booking_error():
            booking = self._get_or_fail(booking_id)
            slot_changed = (request.resource_id != booking["resource_id"]
                            or iso(request.booking_date) != booking["booking_date"]
                            or request.start_time != booking["start_time"]
                            or request.end_time != booking["end_time"])
            details_changed = (request.reason != booking["reason"]
                               or request.attendees != booking["attendees"])
            if status_id == Status.CANCELLED:
                if slot_changed:
                    raise BookingError("Cancel the booking or move it - not both at once.")
                if booking["status_id"] != Status.CANCELLED:
                    self._validate_transition(booking, Status.CANCELLED)
                    self._cancel(booking, actor_id)
            else:
                slot = {"booking_date": iso(request.booking_date),
                        "start_time": request.start_time, "end_time": request.end_time}
                self._validate_transition(booking, status_id, slot)
                if slot_changed or details_changed or booking["status_id"] == Status.CANCELLED:
                    problems = self.check(booking["user_id"], request, enforce_policy=False,
                                          exclude_id=booking_id)
                    if problems:
                        raise BookingError(problems)
                if slot_changed:
                    self.bookings.update(booking_id, resource_id=request.resource_id,
                                         booking_date=iso(request.booking_date),
                                         start_time=request.start_time,
                                         end_time=request.end_time, reminder_sent_at=None)
                    moved = self.bookings.get(booking_id)
                    self.events.add(booking_id, actor_id, "rescheduled",
                                    f"{short_slot(booking)} -> {short_slot(moved)}")
                    self.notifier.notify(booking["user_id"], "Your booking was changed",
                                         f"The Learning Resources team moved booking "
                                         f"#{booking_id} to {short_slot(moved)} "
                                         f"({moved['resource_name']}).",
                                         self._manage_link(moved))
                if status_id != booking["status_id"]:
                    self.bookings.update(booking_id, status_id=status_id)
                    self.events.add(booking_id, actor_id, "status_changed",
                                    f"{booking['status']} -> {Status.NAMES[status_id]}")
                if slot_changed:
                    self._offer_waitlist(booking["resource_id"], booking["booking_date"])
            if details_changed:
                self.bookings.update(booking_id, reason=request.reason,
                                     attendees=request.attendees)
                self.events.add(booking_id, actor_id, "edited",
                                f"reason: {request.reason}, people: {request.attendees}")

    def delete(self, booking_id, actor_id):
        """Hard delete (admin). The audit trail keeps a record that it happened."""
        with transaction(self.conn):
            booking = self._get_or_fail(booking_id)
            self.events.add(booking_id, actor_id, "deleted",
                            f"{booking['resource_name']} {short_slot(booking)} for "
                            f"{booking['full_name']} ({booking['status']})")
            self.conn.execute("UPDATE waitlist SET booking_id = NULL WHERE booking_id = ?",
                              (booking_id,))
            self.bookings.delete(booking_id)
            if booking["status_id"] != Status.CANCELLED:
                self._offer_waitlist(booking["resource_id"], booking["booking_date"])
        log.info("Booking #%s deleted by user %s", booking_id, actor_id)

    # ============================================================ attendance
    def check_in(self, booking_id, actor_id):
        """The person says they've arrived (from 15 min before to 15 min after the start)."""
        with transaction(self.conn):
            booking = self._get_or_fail(booking_id)
            if booking["user_id"] != actor_id:
                raise BookingError("You can only check in to your own bookings.")
            if booking["status_id"] != Status.CONFIRMED:
                raise BookingError(f"This booking is {booking['status']}.")
            if booking["checked_in_at"]:
                raise BookingError("You've already checked in.")
            starts = _starts_at(booking)
            opens = starts - timedelta(minutes=self.settings.get_int("checkin_opens_minutes", 15))
            closes = starts + timedelta(minutes=self.settings.get_int("checkin_grace_minutes", 15))
            now = self.clock()
            if now < opens:
                raise BookingError(f"Check-in opens at {opens:%H:%M}.")
            if now > closes:
                raise BookingError(f"Check-in closed at {closes:%H:%M}.")
            self.bookings.update(booking_id, checked_in_at=now.isoformat(timespec="minutes"))
            self.events.add(booking_id, actor_id, "checked_in", f"at {now:%H:%M}")

    def mark_attendance(self, booking_id, attended, actor_id):
        """Staff or admins record whether someone turned up."""
        with transaction(self.conn):
            booking = self._get_or_fail(booking_id)
            now = self.clock()
            if _starts_at(booking) > now:
                raise BookingError("This booking hasn't started yet.")
            if booking["status_id"] == Status.CANCELLED:
                raise BookingError("This booking was cancelled.")
            if attended:
                if not booking["checked_in_at"]:
                    self.bookings.update(booking_id,
                                         checked_in_at=now.isoformat(timespec="minutes"))
                    self.events.add(booking_id, actor_id, "checked_in", "marked by staff")
                new = Status.COMPLETED if _ends_at(booking) <= now else Status.CONFIRMED
                if new != booking["status_id"]:
                    self.bookings.update(booking_id, status_id=new)
                    self.events.add(booking_id, actor_id, "status_changed",
                                    f"{booking['status']} -> {Status.NAMES[new]}")
            elif booking["status_id"] != Status.NO_SHOW:
                self._record_no_show(booking, actor_id)

    def _record_no_show(self, booking, actor_id):
        self.bookings.update(booking["booking_id"], status_id=Status.NO_SHOW)
        self.events.add(booking["booking_id"], actor_id, "status_changed",
                        f"{booking['status']} -> No-show")
        status = self.no_show_status(booking["user_id"])
        body = (f"You didn't check in to booking #{booking['booking_id']} "
                f"({booking['resource_name']}, {short_slot(booking)}), so it was recorded as "
                f"a no-show. This is {status['count']} of {status['max']} allowed in "
                f"{status['window']} days.")
        if status["restricted_until"]:
            body += (f" New bookings are paused until {long_date(status['restricted_until'])}.")
        self.notifier.notify(booking["user_id"], "You missed a booking", body, "/account/")

    # ============================================================ waiting list
    def join_waitlist(self, user_id, request, role="student"):
        resource = self.resources.get(request.resource_id)
        if resource is None:
            raise BookingError("That resource does not exist.")
        if request.attendees > resource["capacity"]:
            raise BookingError(f"{resource['name']} holds at most {resource['capacity']}.")
        if not self.settings.get_bool("waitlist_enabled"):
            raise BookingError("The waiting list is switched off.")
        if not self.bookings.overlapping(request.resource_id, iso(request.booking_date),
                                         request.start_time, request.end_time):
            raise BookingError("That time is free - book it now instead.")
        starts = datetime.combine(request.booking_date, datetime.min.time()) + timedelta(
            minutes=to_minutes(request.start_time))
        if starts <= self.clock():
            raise BookingError("That time has already passed.")
        with transaction(self.conn):
            try:
                return self.waitlist.add(user_id, request.resource_id, iso(request.booking_date),
                                         request.start_time, request.end_time, request.reason,
                                         request.attendees)
            except sqlite3.IntegrityError:
                raise BookingError("You're already on the waiting list for that time.") from None

    def leave_waitlist(self, waitlist_id, user_id):
        entry = self.waitlist.get(waitlist_id)
        if entry is None or entry["user_id"] != user_id or entry["status"] != "waiting":
            raise BookingError("That waiting-list entry can't be removed.")
        self.waitlist.set_status(waitlist_id, "left")

    def _offer_waitlist(self, resource_id, booking_date):
        """A slot freed up: book it for the first eligible person waiting."""
        if not self.settings.get_bool("waitlist_enabled"):
            return
        now = self.clock()
        for entry in self.waitlist.waiting_for(resource_id, booking_date):
            if _starts_at(entry) <= now:
                self.waitlist.set_status(entry["waitlist_id"], "expired")
                continue
            user = self.users.get(entry["user_id"])
            if user is None or user["anonymised_at"]:
                continue
            request = BookingRequest(entry["resource_id"], entry["booking_date"],
                                     entry["start_time"], entry["end_time"], entry["reason"],
                                     entry["attendees"])
            role = policy_role(user)
            if self.check(user["user_id"], request, enforce_policy=role is not None,
                          role=role or "student"):
                continue
            booking_id = self.bookings.create(user["user_id"], request.resource_id,
                                              entry["booking_date"], request.start_time,
                                              request.end_time, request.reason,
                                              request.attendees, created_by=None)
            self.waitlist.set_status(entry["waitlist_id"], "booked", booking_id)
            booking = self.bookings.get(booking_id)
            self.events.add(booking_id, None, "waitlist_booked", short_slot(booking))
            self.notifier.notify(user["user_id"], "A space you were waiting for is yours",
                                 f"{booking['resource_name']} became free, so we booked it for "
                                 f"you: {short_slot(booking)} (reference #{booking_id}). "
                                 "Cancel it from your account if you no longer need it.",
                                 "/account/")

    # ============================================================ recurring
    def create_series(self, user_id, resource_id, first_date, start_time, end_time, occurrences,
                      interval_weeks, reason, attendees, actor_id):
        """Weekly/fortnightly repeats. Hard rules apply to each date; dates that
        clash or are closed are skipped and reported. Fair-use limits don't apply."""
        first_date = parse_date(first_date)
        occurrences = parse_int(occurrences, "Number of dates", 2, 52)
        interval_weeks = parse_int(interval_weeks, "Repeat every", 1, 2)
        now = self.clock()
        created, skipped = [], []
        with transaction(self.conn), _overlap_as_booking_error():
            series_id = self.series.create(user_id, resource_id, actor_id, iso(first_date),
                                           start_time, end_time, occurrences, interval_weeks,
                                           reason)
            for i in range(occurrences):
                day = first_date + timedelta(weeks=i * interval_weeks)
                request = BookingRequest(resource_id, day, start_time, end_time, reason, attendees)
                if datetime.combine(day, datetime.min.time()) + timedelta(
                        minutes=to_minutes(start_time)) <= now:
                    skipped.append((day, "in the past"))
                    continue
                problems = self.check(user_id, request, enforce_policy=False)
                if problems:
                    skipped.append((day, problems[0]))
                    continue
                booking_id = self.bookings.create(user_id, resource_id, iso(day), start_time,
                                                  end_time, reason, request.attendees,
                                                  series_id=series_id, created_by=actor_id)
                self.events.add(booking_id, actor_id, "created",
                                f"{short_slot(self.bookings.get(booking_id))} (series #{series_id})")
                created.append(booking_id)
            if not created:
                raise BookingError(["None of those dates could be booked."]
                                   + [f"{d:%a} {d.day} {d:%b}: {why}" for d, why in skipped])
            self.events.add(None, actor_id, "series_created",
                            f"series #{series_id}: {len(created)} of {occurrences} booked")
            resource = self.resources.get(resource_id)
            self.notifier.notify(user_id, "Recurring booking created",
                                 f"{len(created)} of {occurrences} dates were booked for "
                                 f"{resource['name']} at {start_time}-{end_time}."
                                 + (" Skipped: " + "; ".join(f"{d:%a} {d.day} {d:%b} ({why})"
                                                            for d, why in skipped)
                                    if skipped else ""), "/account/")
        return {"series_id": series_id, "created": created, "skipped": skipped,
                "occurrences": occurrences}

    def cancel_series(self, series_id, from_date, actor_id):
        from_date = parse_date(from_date)
        count = 0
        with transaction(self.conn):
            rows, _ = self.bookings.search(series_id=series_id, status_id=Status.CONFIRMED,
                                           date_from=iso(from_date), limit=None, order="oldest")
            for booking in rows:
                self._cancel(booking, actor_id, "recurring series cancelled")
                count += 1
        return count

    # ============================================================ closures
    def add_closure(self, closure_date, resource_id=None, reason="", start_time=None,
                    end_time=None, cancel_affected=False, actor_id=None):
        closure_date = parse_date(closure_date, "Closure date")
        if closure_date < self.clock().date():
            raise BookingError("Closures can't be added in the past.")
        if bool(start_time) != bool(end_time):
            raise BookingError("Give both a start and an end time, or neither for the whole day.")
        if start_time:
            start_time, end_time = validate_time_range(start_time, end_time)
        if resource_id and self.resources.get(resource_id) is None:
            raise BookingError("Choose a resource from the list.")
        with transaction(self.conn):
            try:
                closure_id = self.availability.add_closure(iso(closure_date), reason, resource_id,
                                                           start_time, end_time)
            except sqlite3.IntegrityError:
                raise BookingError("There is already a closure for that date and resource."
                                   ) from None
            affected = self.bookings.confirmed_on(iso(closure_date), resource_id, start_time,
                                                  end_time)
            if cancel_affected:
                for booking in affected:
                    self._cancel(booking, actor_id, f"closure: {reason or 'unavailable'}")
        log.info("Closure %s added for %s (%d affected, cancelled=%s)", closure_id,
                 iso(closure_date), len(affected), cancel_affected)
        return {"closure_id": closure_id, "affected": len(affected),
                "cancelled": len(affected) if cancel_affected else 0}

    # ============================================================ search
    def reschedule_options(self, booking, booking_date, duration, enforce_policy=True,
                           role="student"):
        """Start times on `booking_date` the booking could move to, keeping its
        resource, reason and group size. Every rule is checked for each option,
        ignoring the booking's own current slot."""
        window = self.opening_window(booking_date, booking["resource_id"])
        if window is None:
            return []
        step = self.settings.get_int("slot_minutes", 30)
        options = []
        for start in range(to_minutes(window[0]), to_minutes(window[1]) - duration + 1, step):
            request = BookingRequest(booking["resource_id"], booking_date, from_minutes(start),
                                     from_minutes(start + duration), booking["reason"],
                                     booking["attendees"])
            if not self.check(booking["user_id"], request, enforce_policy,
                              exclude_id=booking["booking_id"], role=role):
                options.append(from_minutes(start))
        return options

    def _day(self, booking_date):
        """Everything needed to answer "is X open and free?" for one day, loaded
        with a handful of queries instead of several per resource (avoids N+1)."""
        booking_date = parse_date(booking_date)
        key = iso(booking_date)
        cache = getattr(self, "_day_cache", None)
        if cache and cache[0] == key:
            return cache[1]
        dow = booking_date.weekday()
        campus = self.availability.hours_for(dow)
        closures = self.availability.closures_between(key, key)
        taken = {}
        for b in self.bookings.active_on(key):
            taken.setdefault(b["resource_id"], []).append(
                (to_minutes(b["start_time"]), to_minutes(b["end_time"])))
        day = {"dow": dow, "campus": campus,
               "own_hours": {rid: row for (rid, d), row in
                             self.availability.all_resource_hours().items() if d == dow},
               "whole": {c["resource_id"] for c in closures if c["start_time"] is None},
               "part": [c for c in closures if c["start_time"] is not None],
               "taken": taken}
        self._day_cache = (key, day)
        return day

    def _open_for(self, resource_id, booking_date, start_time, end_time):
        day = self._day(booking_date)
        hours = day["own_hours"].get(resource_id) or day["campus"]
        if (hours is None or hours["is_closed"] or None in day["whole"]
                or resource_id in day["whole"]):
            return False
        s, e = to_minutes(start_time), to_minutes(end_time)
        if s < to_minutes(hours["open_time"]) or e > to_minutes(hours["close_time"]):
            return False
        return not any(c["resource_id"] in (None, resource_id)
                       and to_minutes(c["start_time"]) < e and to_minutes(c["end_time"]) > s
                       for c in day["part"])

    def _is_taken(self, resource_id, booking_date, start_time, end_time):
        s, e = to_minutes(start_time), to_minutes(end_time)
        return any(bs < e and be > s
                   for bs, be in self._day(booking_date)["taken"].get(resource_id, []))

    def find_available(self, booking_date, start_time, end_time, type_id=None,
                       min_capacity=None, accessible_only=False):
        """Resources that are open and free for the whole requested period."""
        self._day_cache = None          # always start from fresh data
        return [r for r in self.resources.list(type_id=type_id, active_only=True,
                                               accessible_only=accessible_only,
                                               min_capacity=min_capacity)
                if self._open_for(r["resource_id"], booking_date, start_time, end_time)
                and not self._is_taken(r["resource_id"], booking_date, start_time, end_time)]

    def find_available_cached(self, booking_date, start_time, end_time, **filters):
        """Like find_available but reuses the day's data (for trying many start times)."""
        return [r for r in self.resources.list(active_only=True, **filters)
                if self._open_for(r["resource_id"], booking_date, start_time, end_time)
                and not self._is_taken(r["resource_id"], booking_date, start_time, end_time)]

    def find_busy(self, booking_date, start_time, end_time, type_id=None, min_capacity=None,
                  accessible_only=False):
        """Resources that are open then but already booked (waiting-list candidates)."""
        self._day_cache = None
        return [r for r in self.resources.list(type_id=type_id, active_only=True,
                                               accessible_only=accessible_only,
                                               min_capacity=min_capacity)
                if self._open_for(r["resource_id"], booking_date, start_time, end_time)
                and self._is_taken(r["resource_id"], booking_date, start_time, end_time)]

    def _request_for(self, booking):
        return BookingRequest(booking["resource_id"], booking["booking_date"],
                              booking["start_time"], booking["end_time"], booking["reason"],
                              booking["attendees"])

    def _get_or_fail(self, booking_id):
        booking = self.bookings.get(booking_id)
        if booking is None:
            raise BookingError("Booking not found.")
        return booking
