"""Business rules for bookings: the one authoritative BookingService.

Every change to a booking - by a student, staff member, guest, admin, the
waiting list or the housekeeping job - goes through this class, so the rules
are written once. Routes only parse input and show results; repositories only
run SQL; the database's constraints and triggers are the last line of defence.

Validation pipeline (``check``), in order, each rule with a stable error code
from ``codes.py``:
  resource exists (RESOURCE_NOT_FOUND) and is active (RESOURCE_INACTIVE) ->
  booking type suits the resource and the person (UNAUTHORISED_BOOKING_TYPE) ->
  time is real on that day, incl. clock changes (INVALID_TIME_RANGE) ->
  opening hours and closures (OUTSIDE_OPENING_HOURS) ->
  capacity / event capacity (CAPACITY_EXCEEDED) ->
  no overlap for the resource or the person (BOOKING_CONFLICT) ->
  device not still out with someone (DEVICE_UNAVAILABLE) ->
  policy: fair-use limits (POLICY_LIMIT), suspension and a restriction on the
  person's university record - the no-show rule's or an admin's (BOOKER_RESTRICTED).

State machine (``TRANSITIONS``): every status change goes through
``_transition``, which validates the move, writes it, records or voids the
no-show penalty (``no_show_events``, one per missed booking) and applies the
no-show rule, audits it (from, to, reason) and notifies - inside the
caller's transaction. docs/BOOKING_STATE_MACHINE.md has the diagram. Writes run in ``BEGIN IMMEDIATE`` transactions (SQLite's
write lock), so the final availability check and the insert can't be split by
another request.
"""

import logging
from datetime import datetime, timedelta

from .. import codes
from ..db import Status, transaction
from ..permissions import can_record_attendance, role_can
from ..repositories import (
    AttendeeRepository,
    AvailabilityRepository,
    BookingRepository,
    DirectoryRepository,
    EventRepository,
    NoShowRepository,
    ResourceRepository,
    SeriesRepository,
    SettingsRepository,
    UserRepository,
    WaitlistRepository,
)
from ..timeutil import institution_now, local_time_problem, utc_stamp
from ..validation import (
    from_minutes,
    iso,
    parse_int,
    to_minutes,
)
from .availability import AvailabilityService
from .common import (  # the shared parts
    APPROVAL_TYPES,
    DESK_HOURS,
    DEVICE_CATEGORY,
    DEVICE_TYPES,
    OPEN_END_DATE,
    RESOURCE_CHANGE_REASON,
    SLOT_CATEGORIES,
    TRANSITIONS,
    BookingError,
    BookingRequest,
    _ends_at,
    _event_text,
    _local_text,
    _p,
    _refuse_loan_steps,
    _starts_at,
    allowed_transitions,
    day_list,
    db_errors_as_booking_errors,
    event_places_problem,
    identity,
    in_window,
    long_date,
    refuse_own,
    short_slot,
    slots_cover,
)
from .devices import DeviceService
from .noshows import NoShowRulesMixin
from .notifications import Notifier
from .resource_changes import ResourceChangesMixin
from .series import SeriesMixin
from .waitlist import WaitlistMixin

log = logging.getLogger("booking.service")

# Names other modules (and tests) import from here
__all__ = ["DEVICE_TYPES", "OPEN_END_DATE", "RESOURCE_CHANGE_REASON", "SLOT_CATEGORIES",
           "BookingError", "BookingRequest", "BookingService", "allowed_transitions",
           "db_errors_as_booking_errors", "identity", "long_date", "short_slot"]


class BookingService(NoShowRulesMixin, ResourceChangesMixin, WaitlistMixin, SeriesMixin):
    """The one booking service. Its parts live in their own modules (mixins):
    the no-show rule (noshows.py), changes to resources and availability
    (resource_changes.py), the waiting list (waitlist.py) and recurring series
    (series.py); device loans are DeviceService (devices.py)."""

    def __init__(self, conn, clock=institution_now, base_url=""):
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
        self.directory = DirectoryRepository(conn)
        self.attendees = AttendeeRepository(conn)
        self.no_shows = NoShowRepository(conn)
        self.notifier = Notifier(conn, base_url)
        self.available = AvailabilityService(conn, clock)
        self.devices = DeviceService(self)

    # ================================================================ hours
    # Read-only availability lives in services/availability.py.
    def opening_window(self, booking_date, resource_id=None):
        return self.available.opening_window(booking_date, resource_id)

    def part_day_closures(self, booking_date, resource_id):
        return self.available.part_day_closures(booking_date, resource_id)

    def _closure_clash(self, booking_date, resource_id, start, end):
        return self.available._closure_clash(booking_date, resource_id, start, end)

    def slots(self, resource_id, booking_date):
        return self.available.slots(resource_id, booking_date)

    # ================================================================ rules
    def limits(self, role):
        """Fair-use limits for 'student' (and guests) or 'staff'."""
        prefix = "staff_" if role == "staff" else ""
        defaults = (90, 30, 480) if role == "staff" else (14, 5, 180)
        return {"max_days": self.settings.get_int(f"{prefix}max_advance_days", defaults[0]),
                "max_active": self.settings.get_int(f"{prefix}max_active_bookings", defaults[1]),
                "max_minutes": self.settings.get_int(f"{prefix}max_duration_minutes", defaults[2])}

    @staticmethod
    def default_type(resource, booker_role=None):
        """The booking type a resource implies when the person doesn't choose one."""
        if resource["category"] == "physical_device":
            return "computer_request" if resource["sub_type"] == "Computer" else "device_loan"
        if resource["category"] == "specialist_equipment":
            return "equipment_request"
        if resource["category"] == "lab_classroom" and booker_role == "staff":
            return "staff_private"
        return "standard"

    def _type_problems(self, resource, booking_type, booker_role):
        """The role permission matrix (docs/SECURITY_AUDIT.md): who may book what.
        `booker_role` is the person the booking is for - from their account or
        verified guest identity, never from the form."""
        category = resource["category"]
        if not role_can(booker_role, "book"):        # permissions.py owns this rule
            return [_p(codes.UNAUTHORISED_BOOKING_TYPE,
                       "Bookings are made by students and staff (admins book as staff).")]
        if category == "study_room" and booker_role != "student":
            return [_p(codes.UNAUTHORISED_BOOKING_TYPE, "Study rooms are for students.")]
        if category == "lab_classroom" and booker_role != "staff":
            return [_p(codes.UNAUTHORISED_BOOKING_TYPE,
                       "Labs and classrooms are booked by staff, privately or as an event "
                       "students can sign up to (see Events).")]
        fits = {"standard": category in ("study_room", "support_session"),
                "equipment_request": category == "specialist_equipment",
                "staff_private": category == "lab_classroom",
                "staff_event": category == "lab_classroom",
                "device_loan": category == "physical_device"
                and resource["sub_type"] != "Computer",
                "computer_request": category == "physical_device"
                and resource["sub_type"] == "Computer"}
        if not fits.get(booking_type):
            label = booking_type.replace("_", " ")
            return [_p(codes.UNAUTHORISED_BOOKING_TYPE,
                       f"A {label} booking isn't possible for {resource['name']}.")]
        return []

    def check(self, user_id, request, enforce_policy=True, exclude_id=None, role="student",
              over_limit_request=False):
        """Return a list of rule violations (empty list = booking is allowed).
        Each violation is a Problem: its text for people, ``.code`` for code.
        ``over_limit_request``: a request beyond an allowance - an extra study-room
        appointment, or (staff) another device at once - so that allowance is not
        applied: an admin decides."""
        problems = []
        d = request.booking_date
        start, end = request.start_time, request.end_time

        resource = self.resources.get(request.resource_id)
        if resource is None:
            return [_p(codes.RESOURCE_NOT_FOUND, "That resource does not exist.")]
        if not resource["active"]:
            problems.append(_p(codes.RESOURCE_INACTIVE,
                               f"{resource['name']} is not currently available for booking."))

        user = self.users.get(user_id) if user_id and user_id > 0 else None
        booker_role = user["role"] if user else (role or "student")
        booking_type = request.booking_type or self.default_type(resource, booker_role)
        problems += self._type_problems(resource, booking_type, booker_role)
        if request.end_date != d and booking_type not in DEVICE_TYPES and (
                request.span_days > 2 or request.duration_minutes > 24 * 60):
            problems.append(_p(codes.INVALID_TIME_RANGE, "A room booking can only continue "
                                                         "into the next morning."))

        for day, hhmm in ((d, start), (request.end_date, end)):
            why = local_time_problem(day, hhmm)
            if why:
                problems.append(_p(codes.INVALID_TIME_RANGE, why))

        problems += self._hours_problems(resource, request, booking_type)
        problems += self.slot_problems(resource, request)

        if booking_type == "staff_event" and request.event_capacity is not None:
            too_many = event_places_problem(resource["name"], resource["capacity"],
                                            request.event_capacity)
            if too_many:
                problems.append(_p(codes.CAPACITY_EXCEEDED, too_many))
        elif request.attendees > resource["capacity"]:
            problems.append(_p(codes.CAPACITY_EXCEEDED,
                               f"{resource['name']} holds at most {resource['capacity']} "
                               f"{'person' if resource['capacity'] == 1 else 'people'}."))

        if self.bookings.overlapping(request.resource_id, iso(d), start, end, exclude_id,
                                     iso(request.end_date)):
            problems.append(_p(codes.BOOKING_CONFLICT,
                               f"{resource['name']} is already booked during that time."))

        if booking_type not in DEVICE_TYPES and self.person_busy(
                user_id, d, start, end, exclude_id, end_date=request.end_date):
            problems.append(_p(codes.BOOKING_CONFLICT,
                               "This person already has a booking or an event place at that "
                               "time."))

        if resource["category"] == "physical_device":
            problems += self._device_problems(resource, exclude_id)

        if enforce_policy:
            problems += self._policy_problems(user_id, request, exclude_id, role or "student",
                                              booking_type)
            if resource["category"] == "study_room" and booker_role == "student":
                problems += self.study_room_problems(user_id, request, exclude_id,
                                                     over_limit_request)
        else:   # restrictions hold on every path (admin on-behalf, series, waiting list)
            problems += self.restriction_problems(user)
        # Devices at a time. The students' limit is firm: it holds on every path,
        # an admin booking, moving or approving for them included. The staff limit
        # is fair use: staff ask for more, and an admin can go past it.
        if booking_type in DEVICE_TYPES and (enforce_policy or booker_role == "student"):
            problems += self.device_allowance_problems(
                user_id, request, exclude_id,
                "student" if booker_role == "student" else role or "student",
                over_limit_request)
        return problems

    def person_busy(self, user_id, day, start, end, exclude_id=None, exclude_attendee=None,
                    end_date=None):
        """Does this person (account or verified guest record, which are the same
        row) already have a room / lab / classroom booking or an event place then?
        Device loans don't count: someone can hold a camera while in a room.
        An overnight period is checked on both days."""
        if not user_id or user_id < 0:
            return False
        end_date = end_date or day
        if self.bookings.user_overlapping(user_id, iso(day), start, end, exclude_id,
                                          iso(end_date), rooms_only=True):
            return True
        parts = [(day, start, end)] if end_date == day else \
            [(day, start, "24:00"), (end_date, "00:00", end)]
        return any(self.attendees.overlapping(user_id, iso(p_day), p_start, p_end,
                                              exclude_attendee)
                   for p_day, p_start, p_end in parts)

    def _hours_problems(self, resource, request, booking_type):
        """When the resource can be used (see services/common.py). Study rooms,
        labs and classrooms: only in their slots (slot_problems) - never past
        midnight. Devices: collected, and returned, between 09:00 and 16:00 on the
        days an admin set for the device. Everything else: inside that day's
        opening hours (a booking past midnight only where it is open continuously
        across it). Closures apply to all of them."""
        d, end_date = request.booking_date, request.end_date
        start, end = request.start_time, request.end_time
        rid, name = resource["resource_id"], resource["name"]
        room = resource["category"] in SLOT_CATEGORIES
        overnight = end_date != d
        if booking_type in DEVICE_TYPES:    # the two moments someone is at the desk
            problems = self.device_moment_problems(resource, d, start, "collected")
            if iso(end_date) != OPEN_END_DATE:  # an open-ended loan has no return time
                problems = problems or self.device_moment_problems(resource, end_date, end,
                                                                   "returned")
            return problems
        if end_date == d:
            spans = [(d, start, end)]
        else:
            spans = [(d, start, "24:00"), (end_date, "00:00", end)]
        for day, s, e in spans:
            closure = self.availability.closure_for(iso(day), rid)
            if closure:
                why = f" ({closure['reason']})" if closure["reason"] else ""
                return [_p(codes.OUTSIDE_OPENING_HOURS,
                           f"{name} is not available on {day:%A} {day.day} {day:%B %Y}{why}.")]
            if not room:
                window = self.opening_window(day, rid)
                if window is None:
                    return [_p(codes.OUTSIDE_OPENING_HOURS,
                               f"{name} is not available on {day:%A} {day.day} {day:%B %Y}.")]
                if to_minutes(s) < to_minutes(window[0]) or to_minutes(e) > to_minutes(window[1]):
                    if overnight:
                        return [_p(codes.OUTSIDE_OPENING_HOURS,
                                   f"{name} isn't open through the night then, so a booking "
                                   "can't continue past midnight.")]
                    return [_p(codes.OUTSIDE_OPENING_HOURS,
                               f"{name} can only be booked between {window[0]} and {window[1]} "
                               "on " + ("that day." if end_date == d
                                        else f"{day:%A} {day.day} {day:%B}."))]
            closure = self._closure_clash(day, rid, s, e)
            if closure:
                return [_p(codes.OUTSIDE_OPENING_HOURS,
                           f"{name} is closed {closure['start_time']}-{closure['end_time']} on "
                           f"{day:%A} {day.day} {day:%B}"
                           + (f" ({closure['reason']})." if closure["reason"] else "."))]
        return []

    def device_moment_problems(self, resource, day, hhmm, verb="collected"):
        """Can someone collect (or return) this device then? Only on the days an
        admin set for it, between 09:00 and 16:00, and not during a closure."""
        rid, name = resource["resource_id"], resource["name"]
        days = self.availability.device_days(rid)
        closure = self.availability.closure_for(iso(day), rid)
        if closure:
            why = f" ({closure['reason']})" if closure["reason"] else ""
            return [_p(codes.OUTSIDE_OPENING_HOURS,
                       f"{name} is not available on {day:%A} {day.day} {day:%B %Y}{why}.")]
        if not days:
            return [_p(codes.OUTSIDE_OPENING_HOURS,
                       f"{name} has no collection days set yet, so it can't be booked.")]
        if day.weekday() not in days:
            return [_p(codes.OUTSIDE_OPENING_HOURS,
                       f"{name} can't be {verb} on a {day:%A}: it is collected and returned on "
                       f"{day_list(days)}, {DESK_HOURS[0]}-{DESK_HOURS[1]}.")]
        if not in_window(DESK_HOURS, hhmm):
            return [_p(codes.OUTSIDE_OPENING_HOURS,
                       f"Devices are collected and returned between {DESK_HOURS[0]} and "
                       f"{DESK_HOURS[1]} ({hhmm} is outside that).")]
        closure = self._closure_clash(day, rid, hhmm, from_minutes(to_minutes(hhmm) + 1))
        if closure:
            return [_p(codes.OUTSIDE_OPENING_HOURS,
                       f"{name} is closed {closure['start_time']}-{closure['end_time']} on "
                       f"{day:%A} {day.day} {day:%B}"
                       + (f" ({closure['reason']})." if closure["reason"] else "."))]
        return []

    def slot_problems(self, resource, request):
        """Study rooms, labs and classrooms are booked only in the availability
        slots an admin sets: one slot, or back-to-back slots, on one day. A room
        with no slots that day can't be booked then."""
        if resource["category"] not in SLOT_CATEGORIES:
            return []
        day = request.booking_date
        slots = self.availability.slots(resource["resource_id"], day.weekday())
        if request.end_date == day and slots_cover(slots, request.start_time, request.end_time):
            return []
        if not slots:
            return [_p(codes.OUTSIDE_OPENING_HOURS,
                       f"{resource['name']} is not available on {day:%A}s."
                       if self.availability.has_slots(resource["resource_id"])
                       else f"{resource['name']} has no availability set yet.")]
        listed = ", ".join(f"{s['start_time']}-{s['end_time']}" for s in slots[:12])
        return [_p(codes.OUTSIDE_OPENING_HOURS,
                   f"{resource['name']} is booked in set slots; on {day:%A}s they are {listed}.")]

    def study_room_usage(self, user_id, day, exclude_id=None):
        """Minutes of study-room bookings the person holds (or has asked for) on
        that day and in its week (Monday-Sunday)."""
        monday = day - timedelta(days=day.weekday())
        return (self.bookings.study_room_minutes(user_id, iso(day), iso(day), exclude_id),
                self.bookings.study_room_minutes(user_id, iso(monday),
                                                 iso(monday + timedelta(days=6)), exclude_id))

    def study_room_problems(self, user_id, request, exclude_id=None, over_limit_request=False):
        """Students: a study-room booking is 1 or 2 hours; at most 2 hours a day
        (two 1-hour bookings, back to back if they like, or one of 2 hours) and
        7 hours a week. Going over is a request an admin approves."""
        longest = self.settings.get_int("study_room_max_booking_minutes", 120)
        daily = self.settings.get_int("study_room_daily_minutes", 120)
        weekly = self.settings.get_int("study_room_weekly_minutes", 420)
        minutes = request.duration_minutes
        if minutes % 60 or not 60 <= minutes <= longest:
            return [_p(codes.POLICY_LIMIT, "Study rooms are booked for 1 hour"
                       + (f" or up to {longest // 60} hours in one booking." if longest >= 120
                          else "."))]
        if over_limit_request or not user_id or user_id < 0:
            return []
        today, week = self.study_room_usage(user_id, request.booking_date, exclude_id)
        problems = []
        if today + minutes > daily:
            problems.append(_p(codes.STUDY_ROOM_ALLOWANCE,
                               f"You can book study rooms for {daily // 60} hours a day and "
                               f"already have {today // 60}h {today % 60:02d}m on "
                               f"{request.booking_date:%A %d %B}. You can ask for an extra "
                               "appointment instead - an administrator decides."))
        if week + minutes > weekly:
            problems.append(_p(codes.STUDY_ROOM_ALLOWANCE,
                               f"You can book study rooms for {weekly // 60} hours a week and "
                               f"already have {week // 60}h {week % 60:02d}m that week. You can "
                               "ask for an extra appointment instead - an administrator "
                               "decides."))
        return problems

    def device_limit(self, role):
        """How many devices someone can have at once: students 1, staff 3."""
        if role == "staff":
            return self.settings.get_int("staff_max_devices", 3)
        return self.settings.get_int("student_max_devices", 1)

    def devices_held(self, user_id, request, exclude_id=None):
        """The person's device bookings and requests that overlap the request's
        loan period (and any device they have out that is overdue)."""
        if not user_id or user_id < 0:
            return []
        return self.bookings.devices_held(
            user_id, f"{iso(request.booking_date)}T{request.start_time}",
            f"{iso(request.end_date)}T{request.end_time}", _local_text(self.clock()),
            exclude_id)

    def device_allowance_problems(self, user_id, request, exclude_id=None, role="student",
                                  over_limit_request=False):
        """Devices at once: loans and requests whose dates overlap this one, and
        anything still out and overdue (one loan next week and another the week
        after is fine). Students one - firm, with no request. Staff three, and more
        is a request an admin approves (DEVICE_ALLOWANCE). Guests follow the rules
        of their role."""
        held = self.devices_held(user_id, request, exclude_id)
        limit = self.device_limit(role)
        if len(held) < limit:
            return []
        first = held[0]
        overdue = first["status_id"] == Status.CHECKED_OUT and _ends_at(first) <= self.clock()
        what = (f"{first['resource_name']} (#{first['booking_id']}, "
                + ("still out and overdue" if overdue else short_slot(first)) + ")")
        if role == "staff":
            if over_limit_request:
                return []
            return [_p(codes.DEVICE_ALLOWANCE,
                       f"Staff can have up to {limit} device{'s' if limit != 1 else ''} at a "
                       f"time, and you already have {len(held)} then, including {what}. You "
                       "can ask for another one instead - an administrator decides.")]
        return [_p(codes.POLICY_LIMIT,
                   f"Students can have {'one device' if limit == 1 else f'{limit} devices'} at "
                   f"a time, and {what} is already booked for them then. "
                   + ("It has to be returned first." if overdue else
                      "Choose a time after it, or cancel it first."))]

    def _device_problems(self, resource, exclude_id):
        """A device still out after its loan ended blocks every new booking of
        that unit until it is returned: nobody knows when it will be back."""
        out = self.bookings.outstanding_checkout(resource["resource_id"], exclude_id)
        if out is not None and _ends_at(out) <= self.clock():
            return [_p(codes.DEVICE_UNAVAILABLE,
                       f"{resource['name']} hasn't been returned from an earlier loan yet.")]
        return []

    def _policy_problems(self, user_id, request, exclude_id, role, booking_type=None):
        problems = []
        now = self.clock()
        today = now.date()
        d = request.booking_date
        step = self.settings.get_int("slot_minutes", 30)
        limits = self.limits(role)

        starts_at = datetime.combine(d, datetime.min.time()) + timedelta(
            minutes=to_minutes(request.start_time))
        if starts_at <= now:
            problems.append(_p(codes.INVALID_TIME_RANGE,
                               "You cannot book a time that has already passed."))
        if d > today + timedelta(days=limits["max_days"]):
            problems.append(_p(codes.POLICY_LIMIT,
                               f"Bookings can be made up to {limits['max_days']} days in advance."))
        loan_days = self.settings.get_int("max_loan_days", 7)
        if booking_type in DEVICE_TYPES:            # a loan: the loan limit, not a length
            if (request.end_date - request.booking_date).days > loan_days:
                problems.append(_p(codes.POLICY_LIMIT,
                                   "Devices must be returned the same day." if loan_days < 1
                                   else f"A device must be returned within {loan_days} days "
                                   "of collecting it. Once you have it, you can ask for an "
                                   "extension."))
        elif request.duration_minutes > limits["max_minutes"]:
            m = limits["max_minutes"]
            problems.append(_p(codes.POLICY_LIMIT,
                               f"A single booking can be at most {m // 60}h"
                               f"{'' if m % 60 == 0 else f' {m % 60}m'}."))
        if to_minutes(request.start_time) % step or to_minutes(request.end_time) % step:
            problems.append(_p(codes.POLICY_LIMIT, f"Times must be on {step}-minute boundaries."))
        upcoming = self.bookings.count_upcoming_for_user(user_id, iso(today),
                                                         now.strftime("%H:%M"), exclude_id)
        if upcoming >= limits["max_active"]:
            problems.append(_p(codes.POLICY_LIMIT,
                               f"You already have {upcoming} upcoming bookings "
                               f"(limit {limits['max_active']}). Cancel one to book another."))
        user = self.users.get(user_id) if user_id and user_id > 0 else None
        problems += self.restriction_problems(user)
        return problems

    # ============================================================ transitions
    def transition(self, booking, new_status, actor_id, reason="", *, admin=False,
                    system=False, fields=None, penalty=False):
        """The ONE place a booking's status changes. Must run inside a transaction.

        Validates the move against the state machine (``admin`` also allows the
        admin corrections; ``system`` is housekeeping), writes it with any extra
        fields, records the no-show penalty (a no-show, or a release with
        ``penalty``) or voids it (a corrected no-show), records the audit entry
        and sends notifications.
        """
        old = booking["status_id"]
        if new_status not in Status.NAMES:
            raise BookingError("Unknown booking status.", codes.INVALID_STATUS_TRANSITION)
        if new_status == old:
            raise BookingError(f"This booking is already {booking['status']}.",
                               codes.INVALID_STATUS_TRANSITION)
        normal = TRANSITIONS[booking["booking_type"]].get(old, set())
        allowed = allowed_transitions(booking["booking_type"], old, admin=admin)
        if new_status not in allowed and not (system and new_status in normal):
            raise BookingError(f"A {Status.NAMES[old]} booking can't become "
                               f"{Status.NAMES[new_status]}.", codes.INVALID_STATUS_TRANSITION)
        self.bookings.update(booking["booking_id"], status_id=new_status, **(fields or {}))
        if booking["booking_type"] in DEVICE_TYPES and new_status in (
                Status.RETURNED, Status.CANCELLED, Status.RELEASED, Status.REJECTED):
            self.devices.extensions.withdraw(booking["booking_id"])   # nothing left to extend
        cancelled = new_status == Status.CANCELLED
        self.events.add(booking["booking_id"], actor_id,
                        "cancelled" if cancelled else "status_changed",
                        reason if cancelled else f"{Status.NAMES[old]} -> "
                        f"{Status.NAMES[new_status]}" + (f" ({reason})" if reason else ""),
                        **{"from": Status.CODES[old], "to": Status.CODES[new_status],
                           "reason": reason or None,
                           "correction": (new_status not in normal) or None,
                           "penalty": penalty or None,
                           "booking_type": booking["booking_type"]})
        if new_status == Status.NO_SHOW or (new_status == Status.RELEASED and penalty):
            self.penalise(booking["user_id"], "booking", booking["booking_id"], reason)
        elif old in (Status.NO_SHOW, Status.RELEASED):   # corrected / restored: no penalty
            self.void_penalty("booking", booking["booking_id"], booking["user_id"])
        if new_status in Status.NON_BLOCKING and old not in Status.NON_BLOCKING:
            if booking["booking_type"] == "staff_event":
                self._cancel_event_attendees(booking, reason)
            self._offer_waitlist(booking["resource_id"], booking["booking_date"])
        return self.bookings.get(booking["booking_id"])

    # ============================================================ create / change
    def create(self, user_id, request, enforce_policy=True, role="student", actor_id=None,
               notify=True, idempotency_key=None, guest=False, request_note=None):
        """Create a booking. Returns its id.

        ``idempotency_key``: the same key for the same person and request returns
        the booking it already created; reused for anything else it is refused
        (IDEMPOTENCY_CONFLICT). The key is UNIQUE in the database as well.
        ``guest``: made by a verified guest (not logged in).
        ``request_note``: why it is needed, for a request beyond an allowance - an
        extra study-room appointment past the daily / weekly allowance, or (staff)
        another device at once. It waits for an admin. Within the allowance after
        all, it is simply booked.
        """
        # BEGIN IMMEDIATE takes the write lock before checking, so no other
        # request can book the slot between our check and our insert.
        with transaction(self.conn), db_errors_as_booking_errors():
            if idempotency_key:
                earlier = self.bookings.get_by_idempotency_key(idempotency_key)
                if earlier is not None:
                    if (earlier["user_id"] == user_id
                            and self.request_for(earlier).fingerprint()
                            == self._normalised(request, earlier).fingerprint()):
                        return earlier["booking_id"]
                    raise BookingError("That form was already used for a different booking. "
                                       "Reload the page and try again.",
                                       codes.IDEMPOTENCY_CONFLICT)
            extra = request_note is not None
            if extra:
                request_note = (request_note or "").strip()
                if not 10 <= len(request_note) <= 1000:
                    raise BookingError("Say why you need it (10 to 1000 characters).",
                                       codes.VALIDATION_FAILED)
                wanted = self.resources.get(request.resource_id)
                if wanted is not None and wanted["category"] not in ("study_room",
                                                                     DEVICE_CATEGORY):
                    raise BookingError("Only study-room appointments and devices can be "
                                       "requested beyond an allowance.",
                                       codes.VALIDATION_FAILED)
            problems = self.check(user_id, request, enforce_policy, role=role)
            if extra and enforce_policy:
                if not problems:            # within the allowance: an ordinary booking
                    extra, request_note = False, None
                elif all(p.code in codes.ALLOWANCE for p in problems):
                    problems = self.check(user_id, request, enforce_policy, role=role,
                                          over_limit_request=True)
            if problems:
                log.info("Booking refused for user %s (resource %s): %s", user_id,
                         request.resource_id, ", ".join(sorted({p.code for p in problems})))
                raise BookingError(problems)
            resource = self.resources.get(request.resource_id)
            user = self.users.get(user_id)
            booking_type = request.booking_type or self.default_type(
                resource, user["role"] if user else role)
            booker_role = user["role"] if user and user["role"] in ("student", "staff") else None
            pending = booking_type in APPROVAL_TYPES or extra
            # A pending request reserves its slot like a booking until an admin
            # decides (released unanswered only if computer_request_auto_release).
            booking_id = self.bookings.create(
                user_id, request.resource_id, iso(request.booking_date), request.start_time,
                request.end_time, request.reason, request.attendees,
                status_id=Status.PENDING_APPROVAL if pending else Status.CONFIRMED,
                created_by=actor_id or user_id, booking_type=booking_type,
                booker_role=booker_role, idempotency_key=idempotency_key, guest=guest,
                event_capacity=request.event_capacity, end_date=iso(request.end_date),
                event_title=request.event_title, event_description=request.event_description,
                request_note=request_note)
            booking = self.bookings.get(booking_id)
            self.events.add(booking_id, actor_id or user_id, "created", short_slot(booking),
                            booking_type=booking_type, status=Status.CODES[booking["status_id"]],
                            on_behalf=bool(actor_id and actor_id != user_id) or None,
                            guest=bool(guest) or None)
            if notify:
                if pending:
                    self._notify_request_received(booking)
                else:
                    self.notify_confirmed(booking)
        log.info("Booking #%s created for user %s (%s %s-%s, resource %s, %s)", booking_id,
                 user_id, iso(request.booking_date), request.start_time, request.end_time,
                 request.resource_id, booking_type)
        return booking_id

    def _normalised(self, request, booking):
        """The request as it would be stored (type and event details filled in)."""
        booking_type = request.booking_type or booking["booking_type"]
        event = booking_type == "staff_event"
        title, description = _event_text(booking)
        return BookingRequest(request.resource_id, request.booking_date, request.start_time,
                              request.end_time, request.reason, request.attendees,
                              booking_type,
                              (request.event_capacity or booking["event_capacity"]) if event
                              else None,
                              request.end_date,
                              (request.event_title or title) if event else None,
                              (request.event_description or description) if event else None)

    def manage_link(self, booking):
        if booking["is_guest"]:
            return f"/booking/{booking['manage_token']}"
        return "/account/"

    def notify_confirmed(self, booking, kind="booking_confirmed"):
        body = (f"Your booking is confirmed: {booking['resource_name']} "
                f"({booking['location'] or 'location TBC'}) on {short_slot(booking)}, "
                f"reference #{booking['booking_id']}.")
        if booking["booking_type"] in DEVICE_TYPES:
            body += " Collect it from the desk at the start time; it is due back at the end."
        else:
            body += " Please check in when you arrive."
        if booking["is_guest"]:
            body += " Use the link below to change or cancel it."
        subject = ("Request approved" if kind == "request_approved" else "Booking confirmed")
        self.notifier.notify(booking["user_id"], f"{subject}: {booking['resource_name']}",
                             body, self.manage_link(booking), kind=kind,
                             booking_id=booking["booking_id"])

    def _notify_request_received(self, booking):
        thing, what = {
            "computer_request": ("computer", "a computer"),
            "device_loan": ("device", "another device"),
            "equipment_request": ("equipment", "specialist equipment"),
        }.get(booking["booking_type"], ("room", "an extra study-room appointment"))
        self.notifier.notify(
            booking["user_id"], f"Request received: {booking['resource_name']}",
            f"We've received your request for {booking['resource_name']} on "
            f"{short_slot(booking)} (reference #{booking['booking_id']}). The Learning "
            f"Resources team will approve or decline it; the {thing} is reserved for you "
            "while they do.", self.manage_link(booking), kind="request_received",
            booking_id=booking["booking_id"])
        self.notifier.notify_admins(
            f"Request waiting: {booking['resource_name']}",
            f"{booking['full_name']} asked for {what}: {booking['resource_name']}, "
            f"{short_slot(booking)} (#{booking['booking_id']})."
            + (f" Why: {booking['request_note']}" if booking["request_note"] else ""),
            "/admin/requests", kind="admin_request", booking_id=booking["booking_id"],
            exclude_user=booking["user_id"])

    def reschedule(self, booking_id, request, enforce_policy=False, role="student",
                   actor_id=None, is_admin=False):
        """Move a confirmed booking that hasn't started to a new date/time.
        (Admins change other statuses through admin_update.)"""
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.get_or_fail(booking_id)
            if booking["status_id"] != Status.CONFIRMED:
                raise BookingError(f"Only confirmed bookings can be moved (this one is "
                                   f"{booking['status']}).", codes.INVALID_STATUS_TRANSITION)
            self._refuse_history(booking, "moved")
            if not is_admin and _starts_at(booking) <= self.clock():
                raise BookingError("This booking has already started, so it can't be moved.",
                                   codes.INVALID_STATUS_TRANSITION)
            if not is_admin and (booking["booking_type"] == "computer_request"
                                 or booking["request_note"]):
                # the approval was for that time: a new time needs a new request
                raise BookingError("This was approved as a request for that time, so it can't "
                                   "be moved. Cancel it and send a new request for the new "
                                   "time.", codes.INVALID_STATUS_TRANSITION)
            if booking["booking_type"] == "staff_event":
                request.event_capacity = booking["event_capacity"]
            request = self._normalised(request, booking)
            problems = self.check(booking["user_id"], request, enforce_policy,
                                  exclude_id=booking_id, role=role)
            if problems:
                raise BookingError(problems)
            self._move(booking, request)
            moved = self.bookings.get(booking_id)
            actor = actor_id or booking["user_id"]
            self.events.add(booking_id, actor, "rescheduled",
                            f"{short_slot(booking)} -> {short_slot(moved)}")
            if moved["booking_type"] == "equipment_request" and not is_admin and (
                    moved["resource_id"] != booking["resource_id"]
                    or short_slot(moved) != short_slot(booking)):
                moved = self.transition(moved, Status.PENDING_APPROVAL, actor, "slot changed")
                self._notify_request_received(moved)
            else:
                self._notify_moved(booking, moved, by_team=actor != booking["user_id"])
            self._offer_waitlist(booking["resource_id"], booking["booking_date"])
            return moved

    def _notify_moved(self, booking, moved, by_team):
        who = "The Learning Resources team moved" if by_team else "You moved"
        self.notifier.notify(booking["user_id"], f"Booking moved: {moved['resource_name']}",
                             f"{who} booking #{booking['booking_id']} from "
                             f"{short_slot(booking)} to {short_slot(moved)} "
                             f"({moved['resource_name']}). Calendar entries you added update "
                             "when you download the file again.", self.manage_link(moved),
                             kind="booking_rescheduled", booking_id=booking["booking_id"])

    def host_event(self, booking_id, actor_id, places, title, description=None):
        """Staff: turn their own private lab or classroom booking that hasn't
        started into an event students can sign up to, with up to the room's
        capacity in places."""
        title = (title or "").strip()
        if not 1 <= len(title) <= 120:
            raise BookingError("Give the event a title (up to 120 characters).",
                               codes.VALIDATION_FAILED)
        description = (description or "").strip() or None
        if description and len(description) > 2000:
            raise BookingError("Keep the event description under 2000 characters.",
                               codes.VALIDATION_FAILED)
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.get_or_fail(booking_id)
            places = parse_int(places, "Event places", 1, 500)
            if booking["user_id"] != actor_id:
                raise BookingError("You can only host an event in your own booking.",
                                   codes.PERMISSION_DENIED)
            if booking["booking_type"] != "staff_private" \
                    or booking["status_id"] != Status.CONFIRMED:
                raise BookingError("Only a confirmed private lab or classroom booking can "
                                   "become an event.", codes.INVALID_STATUS_TRANSITION)
            if _starts_at(booking) <= self.clock():
                raise BookingError("This booking has already started.",
                                   codes.INVALID_STATUS_TRANSITION)
            too_many = event_places_problem(booking["resource_name"], booking["capacity"],
                                            places)
            if too_many:
                raise BookingError(too_many, codes.CAPACITY_EXCEEDED)
            self.bookings.update(booking_id, booking_type="staff_event", event_capacity=places,
                                 attendees=places, event_title=title,
                                 event_description=description)
            self.events.add(booking_id, actor_id, "event_hosted",
                            f"{title}: {places} places", places=places)
        log.info("Booking #%s became an event (%s places)", booking_id, places)

    def _move(self, booking, request):
        """Write a new slot. ``sequence`` goes up so calendar files update the
        same event; a moved staff event releases its places (people re-register)."""
        fields = {"resource_id": request.resource_id, "booking_date": iso(request.booking_date),
                  "end_date": iso(request.end_date),
                  "start_time": request.start_time, "end_time": request.end_time,
                  "reason": request.reason, "attendees": request.attendees,
                  "checked_in_at": None, "reminder_sent_at": None,
                  "sequence": (booking["sequence"] or 0) + 1}
        self.bookings.update(booking["booking_id"], **fields)
        if booking["booking_type"] == "staff_event":
            moved = self.bookings.get(booking["booking_id"])
            self._cancel_event_attendees(
                booking, message=f"The event has moved to {short_slot(moved)} "
                                 f"({moved['resource_name']}), so your place was released. "
                                 "Sign up again on the Events page if you can still come.")

    def _refuse_history(self, booking, verb):
        """A booking that has ended is part of the record: it can be given its
        outcome, but not moved, cancelled, edited or deleted."""
        if _ends_at(booking) <= self.clock():
            raise BookingError(f"This booking has already finished, so it can't be {verb}.",
                               codes.INVALID_STATUS_TRANSITION)

    def cancel(self, booking_id, actor_id=None, is_admin=False, reason=None):
        """Cancel a booking (or withdraw a pending request). People may only
        cancel their own bookings that haven't started; admins any upcoming one."""
        with transaction(self.conn):
            booking = self.get_or_fail(booking_id)
            if not is_admin:
                if booking["user_id"] != actor_id:
                    raise BookingError("You can only cancel your own bookings.",
                                       codes.PERMISSION_DENIED)
                if _starts_at(booking) <= self.clock():
                    raise BookingError("This booking has already started.",
                                       codes.INVALID_STATUS_TRANSITION)
            if booking["status_id"] not in Status.UPCOMING:
                raise BookingError(f"Only confirmed bookings can be cancelled "
                                   f"(this one is {booking['status']}).",
                                   codes.INVALID_STATUS_TRANSITION)
            self._cancel(booking, actor_id, reason)
        log.info("Booking #%s cancelled by user %s", booking_id, actor_id)

    def cancel_for_account_closure(self, booking, actor_id):
        """Account erasure (AccountService.anonymise): cancel one of the person's
        bookings that is still to come, inside the caller's transaction, so the
        erasure, the cancellation, its audit entry and any outbox rows (event
        attendees are told) commit or roll back together. Finished bookings stay
        as anonymous history. Returns True if it cancelled."""
        assert self.conn.in_transaction, "call inside the erasure transaction"
        if booking["status_id"] not in Status.UPCOMING or _ends_at(booking) <= self.clock():
            return False
        self._cancel(booking, actor_id, "account deleted")
        return True

    def _cancel(self, booking, actor_id, reason=None, source=None, notify=True):
        """Every cancellation comes here (so a finished booking never can be).
        source (kept for analytics): user, admin, closure or system. The booker
        is always told (a closure says so: resource_closure)."""
        self._refuse_history(booking, "cancelled")
        source = source or ("system" if actor_id is None
                            else "user" if actor_id == booking["user_id"] else "admin")
        self.transition(booking, Status.CANCELLED, actor_id, reason or "", admin=True,
                         fields={"hold_until": None, "cancel_source": source})
        if not notify:
            return
        what = (f"booking #{booking['booking_id']} ({booking['resource_name']}, "
                f"{short_slot(booking)})")
        why = f" Reason: {reason}." if reason else ""
        if source == "user":
            body = f"You cancelled {what}. The space is free for others now."
        elif source == "closure":
            body = (f"We're sorry: {what} was cancelled because the resource is closed or its "
                    f"opening hours changed.{why} This doesn't count against you. You can book "
                    "another time or space.")
        else:
            body = f"The Learning Resources team cancelled {what}.{why}"
        self.notifier.notify(booking["user_id"], "Booking cancelled", body, "/book",
                             kind="resource_closure" if source == "closure"
                             else "booking_cancelled", booking_id=booking["booking_id"])

    def _validate_timing(self, booking, new_status, slot=None):
        """Attendance outcomes need the booking to have started."""
        slot = slot or booking
        if new_status in (Status.COMPLETED, Status.NO_SHOW) and _starts_at(slot) > self.clock():
            raise BookingError("This booking hasn't started yet, so it can't be marked "
                               f"{Status.NAMES[new_status]}.", codes.INVALID_STATUS_TRANSITION)

    def set_status(self, booking_id, status_id, actor_id=None, reason=""):
        """Admin status change (the admin pages and tests)."""
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.get_or_fail(booking_id)
            if status_id == booking["status_id"]:
                return
            _refuse_loan_steps(booking, status_id)
            if status_id not in allowed_transitions(booking["booking_type"],
                                                    booking["status_id"], admin=True):
                raise BookingError(f"A {booking['status']} booking can't become "
                                   f"{Status.NAMES.get(status_id, 'that')}.",
                                   codes.INVALID_STATUS_TRANSITION)
            self._validate_timing(booking, status_id)
            if status_id == Status.CANCELLED:
                self._cancel(booking, actor_id, reason)
                return
            self.transition(booking, status_id, actor_id, reason or "admin", admin=True)

    def admin_update(self, booking_id, request, status_id, actor_id):
        """The admin edit form: slot, details and status change together or not at all."""
        with transaction(self.conn), db_errors_as_booking_errors():
            booking = self.get_or_fail(booking_id)
            refuse_own(booking["user_id"], actor_id, "booking")
            if booking["booking_type"] == "staff_event" and request.event_capacity is None:
                request.event_capacity = booking["event_capacity"]
            request = self._normalised(request, booking)
            slot_changed = (request.resource_id != booking["resource_id"]
                            or iso(request.booking_date) != booking["booking_date"]
                            or iso(request.end_date) != booking["end_date"]
                            or request.start_time != booking["start_time"]
                            or request.end_time != booking["end_time"])
            details_changed = (request.reason != booking["reason"]
                               or request.attendees != booking["attendees"])
            if slot_changed or details_changed:
                self._refuse_history(booking, "changed")
            if status_id == Status.CANCELLED:
                if slot_changed:
                    raise BookingError("Cancel the booking or move it - not both at once.",
                                       codes.INVALID_STATUS_TRANSITION)
                if booking["status_id"] != Status.CANCELLED:
                    if Status.CANCELLED not in allowed_transitions(
                            booking["booking_type"], booking["status_id"], admin=True):
                        raise BookingError(f"A {booking['status']} booking can't be cancelled.",
                                           codes.INVALID_STATUS_TRANSITION)
                    self._cancel(booking, actor_id)
            else:
                slot = {"booking_date": iso(request.booking_date),
                        "end_date": iso(request.end_date),
                        "start_time": request.start_time, "end_time": request.end_time}
                if status_id != booking["status_id"]:
                    _refuse_loan_steps(booking, status_id)
                    if status_id not in allowed_transitions(booking["booking_type"],
                                                            booking["status_id"], admin=True):
                        raise BookingError(f"A {booking['status']} booking can't become "
                                           f"{Status.NAMES.get(status_id, 'that')}.",
                                           codes.INVALID_STATUS_TRANSITION)
                    self._validate_timing(booking, status_id, slot)
                if slot_changed or details_changed:
                    problems = self.check(booking["user_id"], request, enforce_policy=False,
                                          exclude_id=booking_id)
                    if problems:
                        raise BookingError(problems)
                if slot_changed:
                    self._move(booking, request)
                    moved = self.bookings.get(booking_id)
                    self.events.add(booking_id, actor_id, "rescheduled",
                                    f"{short_slot(booking)} -> {short_slot(moved)}")
                    self._notify_moved(booking, moved, by_team=True)
                if status_id != booking["status_id"]:
                    self.transition(self.bookings.get(booking_id), status_id, actor_id,
                                     "admin edit", admin=True)
                if slot_changed:
                    self._offer_waitlist(booking["resource_id"], booking["booking_date"])
            if details_changed:
                self.bookings.update(booking_id, reason=request.reason,
                                     attendees=request.attendees)
                self.events.add(booking_id, actor_id, "edited",
                                f"reason: {request.reason}, people: {request.attendees}")

    def delete(self, booking_id, actor_id):
        """Hard delete (admin). The audit log keeps a record that it happened
        (without the person's name)."""
        with transaction(self.conn):
            booking = self.get_or_fail(booking_id)
            if _starts_at(booking) <= self.clock():
                raise BookingError("Bookings that have started are part of the record and "
                                   "can't be deleted. Cancel it or record its outcome instead.",
                                   codes.INVALID_STATUS_TRANSITION)
            self.events.add(booking_id, actor_id, "deleted",
                            f"{booking['resource_name']} {short_slot(booking)} "
                            f"({booking['status']})", status=booking["status_code"])
            self.conn.execute("UPDATE waitlist SET booking_id = NULL WHERE booking_id = ?",
                              (booking_id,))
            self.bookings.delete(booking_id)
            if booking["status_id"] not in Status.NON_BLOCKING:
                self._offer_waitlist(booking["resource_id"], booking["booking_date"])
        log.info("Booking #%s deleted by user %s", booking_id, actor_id)

    # ============================================================ attendance
    def check_in(self, booking_id, actor_id):
        """The person says they've arrived (from 15 min before to 15 min after the start)."""
        with transaction(self.conn):
            booking = self.get_or_fail(booking_id)
            if booking["user_id"] != actor_id:
                raise BookingError("You can only check in to your own bookings.",
                                   codes.PERMISSION_DENIED)
            if booking["booking_type"] in DEVICE_TYPES:
                raise BookingError("Devices are checked out at the desk when you collect them.",
                                   codes.INVALID_STATUS_TRANSITION)
            if booking["status_id"] != Status.CONFIRMED:
                raise BookingError(f"This booking is {booking['status']}.",
                                   codes.INVALID_STATUS_TRANSITION)
            if booking["checked_in_at"]:
                raise BookingError("You've already checked in.", codes.INVALID_STATUS_TRANSITION)
            opens, closes = self.checkin_window(booking)
            now = self.clock()
            if now < opens:
                raise BookingError(f"Check-in opens at {opens:%H:%M}.",
                                   codes.INVALID_STATUS_TRANSITION)
            if now > closes:
                raise BookingError(f"Check-in closed at {closes:%H:%M}.",
                                   codes.INVALID_STATUS_TRANSITION)
            self.bookings.update(booking_id, checked_in_at=now.isoformat(timespec="minutes"))
            self.events.add(booking_id, actor_id, "checked_in", f"at {now:%H:%M}")

    def checkin_window(self, booking):
        starts = _starts_at(booking)
        return (starts - timedelta(minutes=self.settings.get_int("checkin_opens_minutes", 15)),
                starts + timedelta(minutes=self.settings.get_int("checkin_grace_minutes", 15)))

    def mark_attendance(self, booking_id, attended, actor_id):
        """Staff (for their department's resources) or admins record whether
        someone turned up (permissions.can_record_attendance)."""
        with transaction(self.conn):
            booking = self.get_or_fail(booking_id)
            if actor_id is not None and booking["user_id"] == actor_id:
                raise BookingError("Someone else records whether you came to your own "
                                   "booking.", codes.PERMISSION_DENIED)
            if not can_record_attendance(self.users.get(actor_id) if actor_id else None,
                                         booking):
                raise BookingError("Only staff of the resource's department or an admin can "
                                   "record attendance.", codes.PERMISSION_DENIED)
            now = self.clock()
            if booking["booking_type"] in DEVICE_TYPES:
                raise BookingError("Use Check out / Returned for device loans.",
                                   codes.INVALID_STATUS_TRANSITION)
            if _starts_at(booking) > now:
                raise BookingError("This booking hasn't started yet.",
                                   codes.INVALID_STATUS_TRANSITION)
            if booking["status_id"] == Status.CANCELLED:
                raise BookingError("This booking was cancelled.", codes.INVALID_STATUS_TRANSITION)
            if attended:
                if not booking["checked_in_at"]:
                    self.bookings.update(booking_id,
                                         checked_in_at=now.isoformat(timespec="minutes"))
                    self.events.add(booking_id, actor_id, "checked_in", "marked by staff")
                if booking["status_id"] == Status.NO_SHOW and _ends_at(booking) > now:
                    raise BookingError("A no-show can only be corrected after the booking ends.",
                                       codes.INVALID_STATUS_TRANSITION)
                if _ends_at(booking) <= now and booking["status_id"] != Status.COMPLETED:
                    self.transition(self.bookings.get(booking_id), Status.COMPLETED, actor_id,
                                     "marked attended", admin=True)
            elif booking["status_id"] != Status.NO_SHOW:
                self.transition(booking, Status.NO_SHOW, actor_id, "marked absent", admin=True)

    def complete(self, booking, actor_id=None):
        """Housekeeping: a booking that ended with the person present."""
        return self.transition(booking, Status.COMPLETED, actor_id, "ended", system=True)

    def record_no_show(self, booking, actor_id=None, reason="did not check in"):
        return self.transition(booking, Status.NO_SHOW, actor_id, reason, system=True)

    def mark_reminded(self, booking_id):
        self.bookings.update(booking_id,
                             reminder_sent_at=utc_stamp(self.clock()))

    # ============================================================ devices
    # Device circulation lives in services/devices.py.
    def check_out(self, booking_id, actor_id):
        return self.devices.check_out(booking_id, actor_id)

    def return_device(self, booking_id, actor_id):
        return self.devices.return_device(booking_id, actor_id)

    def hold_device(self, booking_id, days, reason, actor_id):
        return self.devices.hold_device(booking_id, days, reason, actor_id)

    def release_device(self, booking_id, actor_id, reason, counts_as_no_show=False):
        return self.devices.release_device(booking_id, actor_id, reason, counts_as_no_show)

    def collection_checks(self):
        return self.devices.collection_checks()

    def return_checks(self):
        return self.devices.return_checks()

    def approve(self, booking_id, actor_id):
        return self.devices.approve(booking_id, actor_id)

    def reject(self, booking_id, actor_id, reason=""):
        return self.devices.reject(booking_id, actor_id, reason)

    def request_extension(self, booking_id, user_id, kind, reason, until=None,
                          end_condition=None):
        return self.devices.request_extension(booking_id, user_id, kind, reason, until,
                                              end_condition)

    def decide_extension(self, extension_id, actor_id, approve, notes=""):
        return self.devices.decide_extension(extension_id, actor_id, approve, notes)

    def expire_requests(self):
        """Decline unanswered equipment and allowance requests at their start.
        (Computer requests wait for a decision unless computer_request_auto_release.)"""
        expired = 0
        for b in self.bookings.unanswered_requests(_local_text(self.clock())):
            if b["booking_type"] not in ("standard", "device_loan", "equipment_request"):
                continue
            self.transition(b, Status.REJECTED, None, "not decided before it started",
                            system=True)
            self.notifier.notify(b["user_id"], f"Request not decided in time: "
                                 f"{b['resource_name']}",
                                 f"Your request for {b['resource_name']} "
                                 f"({short_slot(b)}) wasn't decided before it started, so it has "
                                 "been withdrawn. It doesn't count against you.", "/book",
                                 kind="request_rejected", booking_id=b["booking_id"])
            expired += 1
        return expired

    def release_expired_holds(self):
        return self.devices.release_expired_holds()

    # ============================================================ staff events
    def _cancel_event_attendees(self, booking, reason="", message=None):
        self._notify_event_attendees(booking, message or "The event has been cancelled"
                                     + (f" ({reason})." if reason else "."))
        count = self.attendees.cancel_all_for_event(booking["booking_id"])
        if count:
            self.events.add(booking["booking_id"], None, "attendees_cancelled",
                            f"{count} sign-up(s) cancelled with the event", count=count)

    def _notify_event_attendees(self, booking, message):
        if booking["booking_type"] != "staff_event":
            return
        for a in self.attendees.for_event(booking["booking_id"]):
            if a["status"] == "confirmed" and a["user_id"]:
                self.notifier.notify(a["user_id"], f"Event update: "
                                     f"{booking['event_title'] or booking['resource_name']}",
                                     f"{message} (event #{booking['booking_id']}, originally "
                                     f"{short_slot(booking)}).", "/events", kind="event_update")

    # ============================================================ search
    def reschedule_options(self, booking, booking_date, duration, enforce_policy=True,
                           role="student"):
        """Start times on `booking_date` the booking could move to, keeping its
        resource, reason and group size. Every rule is checked for each option,
        ignoring the booking's own current slot."""
        resource = self.resources.get(booking["resource_id"])
        window = self.available.window_for(resource, booking_date) if resource else None
        if window is None:
            return []
        step = self.settings.get_int("slot_minutes", 30)
        options = []
        for start in range(to_minutes(window[0]), to_minutes(window[1]) - duration + 1, step):
            request = BookingRequest(booking["resource_id"], booking_date, from_minutes(start),
                                     from_minutes(start + duration), booking["reason"],
                                     booking["attendees"], booking["booking_type"],
                                     booking["event_capacity"], None, *_event_text(booking))
            if not self.check(booking["user_id"], request, enforce_policy,
                              exclude_id=booking["booking_id"], role=role):
                options.append(from_minutes(start))
        return options

    def find_available(self, booking_date, start_time, end_time, type_id=None,
                       min_capacity=None, accessible_only=False, end_date=None):
        return self.available.find_available(booking_date, start_time, end_time, type_id,
                                             min_capacity, accessible_only, end_date)

    def find_available_cached(self, booking_date, start_time, end_time, **filters):
        return self.available.find_available_cached(booking_date, start_time, end_time,
                                                    **filters)

    def find_busy(self, booking_date, start_time, end_time, type_id=None, min_capacity=None,
                  accessible_only=False, end_date=None):
        return self.available.find_busy(booking_date, start_time, end_time, type_id,
                                        min_capacity, accessible_only, end_date)

    def request_for(self, booking):
        return BookingRequest(booking["resource_id"], booking["booking_date"],
                              booking["start_time"], booking["end_time"], booking["reason"],
                              booking["attendees"], booking["booking_type"],
                              booking["event_capacity"], booking["end_date"],
                              *_event_text(booking))

    def get_or_fail(self, booking_id):
        booking = self.bookings.get(booking_id)
        if booking is None:
            raise BookingError("Booking not found.", codes.NOT_FOUND)
        return booking
