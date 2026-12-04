"""What every part of the booking service shares: the request a booking is
made from, the error it is refused with, the state machine, and small
helpers for times and wording. No database access here."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .. import codes
from ..codes import Problem
from ..db import BOOKING_TYPES, Status
from ..validation import (
    ValidationError,
    iso,
    parse_date,
    parse_end_time,
    parse_int,
    parse_time,
    to_minutes,
    validate_reason,
    validate_time_range,
)


class BookingError(Exception):
    """A booking broke one or more rules.

    ``problems`` lists the messages (each is a ``Problem``: a str with a
    ``.code``); ``code`` is the first problem's code; ``status`` its HTTP status.
    """

    def __init__(self, problems, code=None):
        if isinstance(problems, str):
            problems = [problems]
        self.problems = [p if isinstance(p, Problem)
                         else Problem(code or codes.VALIDATION_FAILED, str(p)) for p in problems]
        self.codes = [p.code for p in self.problems]
        self.code = self.codes[0] if self.codes else (code or codes.VALIDATION_FAILED)
        super().__init__("; ".join(self.problems))

    @property
    def status(self):
        return codes.http_status(self.code)


def _p(code, message):
    return Problem(code, message)


@dataclass
class BookingRequest:
    resource_id: int
    booking_date: date
    start_time: str
    end_time: str
    reason: str
    attendees: int = 1
    booking_type: str = None          # None: decided by the resource (see default_type)
    event_capacity: int = None        # staff events only
    end_date: date = None             # device loans may end on a later day
    event_title: str = None           # staff events: what students see
    event_description: str = None

    def __post_init__(self):
        """A request can't even be built with impossible values, so every
        caller (web pages, seed script, tests) gets the same checks."""
        self.resource_id = parse_int(self.resource_id, "Resource", 1)
        self.booking_date = parse_date(self.booking_date)
        self.end_date = parse_date(self.end_date, "Return date") if self.end_date \
            else self.booking_date
        if self.end_date == self.booking_date:
            self.start_time, self.end_time = validate_time_range(self.start_time, self.end_time)
        elif self.end_date < self.booking_date:
            raise ValidationError("The return date must be on or after the start date.")
        else:
            self.start_time = parse_time(self.start_time, "Start time")
            self.end_time = parse_end_time(self.end_time, "Return time")
        self.reason = validate_reason(self.reason)
        self.attendees = parse_int(self.attendees, "Number of people", 1, 500)
        if self.booking_type is not None and self.booking_type not in BOOKING_TYPES:
            raise ValidationError("Choose a valid booking type.")
        if self.booking_type == "staff_event":
            self.event_capacity = parse_int(self.event_capacity, "Event places", 1, 500)
            self.attendees = self.event_capacity
            self.event_title = (self.event_title or "").strip()
            if not 1 <= len(self.event_title) <= 120:
                raise ValidationError("Give the event a title (up to 120 characters).")
            self.event_description = (self.event_description or "").strip() or None
            if self.event_description and len(self.event_description) > 2000:
                raise ValidationError("Keep the event description under 2000 characters.")
            return
        if self.event_capacity not in (None, ""):
            raise ValidationError("Only staff events have a number of places.")
        self.event_capacity = self.event_title = self.event_description = None

    @property
    def duration_minutes(self):
        return int((_at(self.end_date, self.end_time)
                    - _at(self.booking_date, self.start_time)).total_seconds() // 60)

    @property
    def span_days(self):
        """Calendar days the booking touches (1 = same day)."""
        return (self.end_date - self.booking_date).days + 1

    def fingerprint(self):
        """Canonical hash of what is being asked for (idempotency checks)."""
        body = json.dumps({"resource_id": self.resource_id, "date": iso(self.booking_date),
                           "end_date": iso(self.end_date),
                           "start": self.start_time, "end": self.end_time,
                           "reason": self.reason, "attendees": self.attendees,
                           "type": self.booking_type, "places": self.event_capacity,
                           "title": self.event_title,
                           "description": self.event_description},
                          sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()


# Database errors raised by triggers and unique indexes -> stable codes
_DB_ERRORS = {
    "booking_overlap": (codes.BOOKING_CONFLICT,
                        "That space was booked by someone else a moment ago."),
    "booking_type_category": (codes.UNAUTHORISED_BOOKING_TYPE,
                              "That kind of booking isn't possible for this resource."),
    "event_capacity_exceeds_room": (codes.CAPACITY_EXCEEDED,
                                    "The event has more places than the room holds."),
    "event_capacity_below_attendees": (codes.CAPACITY_EXCEEDED,
                                       "More people have signed up than that."),
    "event_full": (codes.CAPACITY_EXCEEDED, "Sorry, the event is now full."),
    "bookings.resource_id": (codes.DEVICE_UNAVAILABLE,
                             "That device is already out with someone."),
    "bookings.idempotency_key": (codes.IDEMPOTENCY_CONFLICT,
                                 "That form was already used. Reload the page and try again."),
}


@contextmanager
def db_errors_as_booking_errors():
    """The database is the last line of defence; its refusals become BookingErrors."""
    try:
        yield
    except sqlite3.IntegrityError as err:
        for marker, (code, message) in _DB_ERRORS.items():
            if marker in str(err):
                raise BookingError(message, code) from None
        raise


_overlap_as_booking_error = db_errors_as_booking_errors   # old name, kept for callers


RESOURCE_CHANGE_REASON = "Resource Closed / Hours Changed"


class _Preview(Exception):
    """Raised inside a transaction to roll a previewed change back."""


def event_places_problem(room_name, capacity, places):
    """The host is in the room too, so an event's places stay below the room's
    capacity: a full event fills the room exactly. None when the places fit."""
    if places is not None and places >= capacity:
        return (f"{room_name} holds {capacity} people and the host is one of them, so an "
                f"event there can have at most {capacity - 1} places.")
    return None


def refuse_own(owner_user_id, actor_id, what):
    """Admins don't decide about their own bookings, requests or appeals: they
    book as staff like anyone else, and another admin decides. ``what`` names
    the thing, e.g. "request"."""
    if actor_id is not None and owner_user_id == actor_id:
        raise BookingError(f"That's your own {what}, so another admin needs to decide it.",
                           codes.PERMISSION_DENIED)


def _required_reason(reason, what):
    reason = (reason or "").strip()[:200]
    if not reason:
        raise BookingError(f"Give a reason for {what}; the person is told.",
                           codes.VALIDATION_FAILED)
    return reason


def long_date(d):
    d = parse_date(d)
    return f"{d:%A} {d.day} {d:%B %Y}"


def _at(day, hhmm):
    """A local date + HH:MM (24:00 allowed) as a naive datetime."""
    return datetime.combine(parse_date(day), datetime.min.time()) + timedelta(
        minutes=to_minutes(hhmm))


def _end_date(b):
    """A booking row's end date (old dicts have none)."""
    try:
        return b["end_date"] or b["booking_date"]
    except (KeyError, IndexError):
        return b["booking_date"]


def short_slot(b):
    d = parse_date(b["booking_date"])
    if _end_date(b) == "9999-12-31":                   # an open-ended device loan
        return f"{d:%a} {d.day} {d:%b} {b['start_time']} onwards (open-ended)"
    end = parse_date(_end_date(b))
    if end != d:
        return f"{d:%a} {d.day} {d:%b} {b['start_time']} - {end:%a} {end.day} {end:%b} " \
               f"{b['end_time']}"
    return f"{d:%a} {d.day} {d:%b} {b['start_time']}-{b['end_time']}"


def _starts_at(b):
    return datetime.fromisoformat(f"{b['booking_date']}T{b['start_time']}")


def _ends_at(b):
    return _at(_end_date(b), b["end_time"])


def _local_text(moment):
    return moment.isoformat(timespec="minutes")


DEVICE_TYPES = ("device_loan", "computer_request")
APPROVAL_TYPES = ("computer_request", "equipment_request")
DEVICE_CATEGORY = "physical_device"
# Where availability comes from. Nothing is available until an admin sets it
# (a new database has no slots, no collection days and every opening day closed):
# * study rooms, labs and classrooms: only the slots an admin sets, all inside
#   ROOM_HOURS (the database refuses others);
# * devices: the weekdays an admin sets for each device; on those days it is
#   collected and returned at any time in DESK_HOURS;
# * everything else (specialist equipment, support sessions): the opening hours
#   an admin sets, for the campus or the resource.
# Closures apply to all of them.
SLOT_CATEGORIES = ("study_room", "lab_classroom")
ROOM_HOURS = ("08:00", "20:00")
DESK_HOURS = ("09:00", "16:00")
# Specialist equipment is collected from and dropped off at the office, open
# DESK_HOURS: the start and the end of its booking fall in those hours (its own
# opening hours still decide when it can be used in between).
OFFICE_HOURS_CATEGORIES = ("specialist_equipment",)


def office_hours(category, window):
    """The window a same-day booking can use: for specialist equipment,
    ``window`` cut to DESK_HOURS (None if nothing is left); otherwise unchanged."""
    if window is None or category not in OFFICE_HOURS_CATEGORIES:
        return window
    start, end = max(window[0], DESK_HOURS[0]), min(window[1], DESK_HOURS[1])
    return (start, end) if start < end else None


def office_moments_ok(category, start_time, end_time):
    """Collected at start_time and dropped off at end_time while the office is
    open (always True for categories that don't go through the office)."""
    return category not in OFFICE_HOURS_CATEGORIES or (
        in_window(DESK_HOURS, start_time) and in_window(DESK_HOURS, end_time))


def slots_cover(slots, start, end):
    """True when start-end is exactly one slot, or back-to-back slots, of
    ``slots`` (pairs or rows of start_time, end_time on one day)."""
    following = dict((s["start_time"], s["end_time"]) if hasattr(s, "keys") else s
                     for s in slots)
    at = start
    while at in following:
        at = following[at]
        if at == end:
            return True
    return False


def in_window(window, hhmm):
    """Is a time inside a (first, last) window, both ends included?"""
    return to_minutes(window[0]) <= to_minutes(hhmm) <= to_minutes(window[1])


DAY_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def day_list(days):
    """Weekdays as people read them: "Mon-Fri", "Mon, Wed, Sat", "every day"."""
    days = sorted(set(days))
    if len(days) == 7:
        return "every day"
    if len(days) > 2 and days == list(range(days[0], days[-1] + 1)):
        return f"{DAY_SHORT[days[0]]}-{DAY_SHORT[days[-1]]}"
    return ", ".join(DAY_SHORT[d] for d in days)
# An open-ended device loan (an approved extension) ends on this date
OPEN_END_DATE = "9999-12-31"


def identity(user):
    """(role, institutional id) of an account's university record, or (None, None)."""
    if user is not None and user["student_number"]:
        return "student", user["student_number"]
    if user is not None and user["staff_id"]:
        return "staff", user["staff_id"]
    return None, None


def _event_text(booking):
    """(title, description) to rebuild a staff event's request; events made before
    titles existed get a neutral one (it is only checked, never stored)."""
    if booking["booking_type"] != "staff_event":
        return None, None
    return booking["event_title"] or "Staff event", booking["event_description"]

# ------------------------------------------------------------- state machine
# Normal life of a booking, by kind. Anything not listed is refused
# (INVALID_STATUS_TRANSITION). Terminal: completed, no_show, cancelled (rooms);
# returned, released, rejected, cancelled (devices). A device is never a
# "no-show" or "completed": uncollected it is released (48 h), back it is returned.
_ROOM_FLOW = {
    # equipment and extra study-room requests wait for an admin
    Status.PENDING_APPROVAL: {Status.CONFIRMED, Status.REJECTED, Status.CANCELLED},
    Status.CONFIRMED: {Status.CANCELLED, Status.COMPLETED, Status.NO_SHOW},
}
_DEVICE_FLOW = {
    Status.PENDING_APPROVAL: {Status.CONFIRMED, Status.REJECTED, Status.CANCELLED,
                              Status.RELEASED},
    Status.CONFIRMED: {Status.CANCELLED, Status.CHECKED_OUT, Status.RELEASED},
    Status.CHECKED_OUT: {Status.RETURNED},
}
_EQUIPMENT_FLOW = {**_ROOM_FLOW, Status.CONFIRMED: _ROOM_FLOW[Status.CONFIRMED]
                   | {Status.PENDING_APPROVAL}}
TRANSITIONS = {"standard": _ROOM_FLOW, "staff_private": _ROOM_FLOW, "staff_event": _ROOM_FLOW,
               "equipment_request": _EQUIPMENT_FLOW,
               "device_loan": _DEVICE_FLOW, "computer_request": _DEVICE_FLOW}
# Admin corrections of an attendance record (rooms only), audited as such.
# A cancellation is final: the slot may have gone to someone else, so the
# person books again instead.
CORRECTIONS = {
    Status.NO_SHOW: {Status.COMPLETED},
    Status.COMPLETED: {Status.NO_SHOW},
}


# Device steps that have their own action (and checks): never set by hand.
LOAN_STEPS = (Status.CHECKED_OUT, Status.RETURNED, Status.RELEASED, Status.PENDING_APPROVAL,
              Status.REJECTED)


def _refuse_loan_steps(booking, status_id):
    if status_id in LOAN_STEPS or (booking["status_id"] in (Status.PENDING_APPROVAL,
                                                            Status.RELEASED)
                                   and status_id == Status.CONFIRMED):
        raise BookingError("Use the Requests page to approve or decline requests, and the "
                           "Loans page to record collections, returns, holds and releases.",
                           codes.INVALID_STATUS_TRANSITION)


# A device released (not collected, or by an admin) can be restored by an admin's
# hold while the unit is still free - only through DeviceService.hold_device.
DEVICE_CORRECTIONS = {Status.RELEASED: {Status.CONFIRMED}}


def allowed_transitions(booking_type, status_id, admin=False):
    allowed = set(TRANSITIONS.get(booking_type, _ROOM_FLOW).get(status_id, set()))
    if admin:
        allowed |= (DEVICE_CORRECTIONS if booking_type in DEVICE_TYPES
                    else CORRECTIONS).get(status_id, set())
    return allowed
