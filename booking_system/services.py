"""Business rules for bookings.

The BookingService is the one place where booking rules live, so the web
pages, the seed script and the tests all behave the same way.

Two kinds of rule are checked:
* hard rules apply to everyone (no clashes, within opening hours, capacity);
* policy rules apply to students only (how far ahead, how long, how many),
  so staff can still enter bookings on someone's behalf or retrospectively.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .db import Status
from .repositories import (AvailabilityRepository, BookingRepository,
                           ResourceRepository, SettingsRepository)
from .validation import from_minutes, iso, to_minutes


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

    @property
    def duration_minutes(self):
        return to_minutes(self.end_time) - to_minutes(self.start_time)


class BookingService:
    def __init__(self, conn, clock=datetime.now):
        self.conn = conn
        self.clock = clock
        self.bookings = BookingRepository(conn)
        self.resources = ResourceRepository(conn)
        self.availability = AvailabilityRepository(conn)
        self.settings = SettingsRepository(conn)

    # ------------------------------------------------------------------ hours
    def opening_window(self, booking_date, resource_id=None):
        """Return (open, close) as HH:MM for that date, or None if closed."""
        hours = self.availability.hours_for(booking_date.weekday())
        if hours is None or hours["is_closed"]:
            return None
        if self.availability.closure_for(iso(booking_date), resource_id):
            return None
        return hours["open_time"], hours["close_time"]

    def slots(self, resource_id, booking_date):
        """Every slot in the day for one resource, flagged free or taken."""
        window = self.opening_window(booking_date, resource_id)
        if window is None:
            return []
        step = self.settings.get_int("slot_minutes", 30)
        taken = self.bookings.for_resource_on(resource_id, iso(booking_date))
        now = self.clock()
        result = []
        for start in range(to_minutes(window[0]), to_minutes(window[1]), step):
            end = start + step
            busy = any(to_minutes(b["start_time"]) < end and to_minutes(b["end_time"]) > start
                       for b in taken)
            past = datetime.combine(booking_date, datetime.min.time()) + timedelta(minutes=start) <= now
            result.append({"start": from_minutes(start), "end": from_minutes(end),
                           "free": not busy and not past})
        return result

    # ------------------------------------------------------------------ rules
    def check(self, user_id, request, enforce_policy=True, exclude_id=None):
        """Return a list of rule violations (empty list = booking is allowed)."""
        problems = []
        d = request.booking_date
        start, end = request.start_time, request.end_time

        resource = self.resources.get(request.resource_id)
        if resource is None:
            return ["That resource does not exist."]
        if not resource["active"]:
            problems.append(f"{resource['name']} is not currently available for booking.")

        if to_minutes(end) <= to_minutes(start):
            problems.append("End time must be after start time.")
            return problems

        window = self.opening_window(d, request.resource_id)
        if window is None:
            closure = self.availability.closure_for(iso(d), request.resource_id)
            why = f" ({closure['reason']})" if closure and closure["reason"] else ""
            problems.append(f"Bookings are not available on {d:%A %d %B %Y}{why}.")
        elif start < window[0] or end > window[1]:
            problems.append(f"Bookings on that day must be between {window[0]} and {window[1]}.")

        if request.attendees > resource["capacity"]:
            problems.append(f"{resource['name']} holds at most {resource['capacity']} "
                            f"{'person' if resource['capacity'] == 1 else 'people'}.")

        if self.bookings.overlapping(request.resource_id, iso(d), start, end, exclude_id):
            problems.append(f"{resource['name']} is already booked during that time.")

        if self.bookings.user_overlapping(user_id, iso(d), start, end, exclude_id):
            problems.append("This person already has another booking at that time.")

        if enforce_policy:
            problems += self._policy_problems(user_id, request, exclude_id)
        return problems

    def _policy_problems(self, user_id, request, exclude_id):
        problems = []
        now = self.clock()
        today = now.date()
        d = request.booking_date
        step = self.settings.get_int("slot_minutes", 30)
        max_days = self.settings.get_int("max_advance_days", 14)
        max_minutes = self.settings.get_int("max_duration_minutes", 180)
        max_active = self.settings.get_int("max_active_bookings", 5)

        starts_at = datetime.combine(d, datetime.min.time()) + timedelta(
            minutes=to_minutes(request.start_time))
        if starts_at <= now:
            problems.append("You cannot book a time that has already passed.")
        if d > today + timedelta(days=max_days):
            problems.append(f"Bookings can be made up to {max_days} days in advance.")
        if request.duration_minutes > max_minutes:
            problems.append(f"A single booking can be at most {max_minutes // 60}h"
                            f"{'' if max_minutes % 60 == 0 else f' {max_minutes % 60}m'}.")
        if to_minutes(request.start_time) % step or to_minutes(request.end_time) % step:
            problems.append(f"Times must be on {step}-minute boundaries.")
        upcoming = self.bookings.count_upcoming_for_user(user_id, iso(today), exclude_id)
        if upcoming >= max_active:
            problems.append(f"You already have {upcoming} upcoming bookings "
                            f"(limit {max_active}). Cancel one to book another.")
        return problems

    # ---------------------------------------------------------------- actions
    def create(self, user_id, request, enforce_policy=True):
        problems = self.check(user_id, request, enforce_policy)
        if problems:
            raise BookingError(problems)
        return self.bookings.create(user_id, request.resource_id, iso(request.booking_date),
                                    request.start_time, request.end_time,
                                    request.reason, request.attendees)

    def reschedule(self, booking_id, request, enforce_policy=False):
        """Move a booking to a new resource/date/time (or change reason/attendees)."""
        booking = self._get_or_fail(booking_id)
        if booking["status_id"] == Status.CANCELLED:
            raise BookingError("A cancelled booking cannot be rescheduled.")
        problems = self.check(booking["user_id"], request, enforce_policy, exclude_id=booking_id)
        if problems:
            raise BookingError(problems)
        self.bookings.update(booking_id, resource_id=request.resource_id,
                             booking_date=iso(request.booking_date),
                             start_time=request.start_time, end_time=request.end_time,
                             reason=request.reason, attendees=request.attendees)

    def cancel(self, booking_id, actor_id=None, is_admin=False):
        """Cancel a booking. Students may only cancel their own future bookings."""
        booking = self._get_or_fail(booking_id)
        if not is_admin:
            if booking["user_id"] != actor_id:
                raise BookingError("You can only cancel your own bookings.")
            starts_at = datetime.fromisoformat(f"{booking['booking_date']}T{booking['start_time']}")
            if starts_at <= self.clock():
                raise BookingError("This booking has already started.")
        if booking["status_id"] != Status.CONFIRMED:
            raise BookingError(f"Only confirmed bookings can be cancelled "
                               f"(this one is {booking['status']}).")
        self.bookings.update(booking_id, status_id=Status.CANCELLED)

    def set_status(self, booking_id, status_id):
        booking = self._get_or_fail(booking_id)
        if status_id not in Status.NAMES:
            raise BookingError("Unknown booking status.")
        if status_id != Status.CANCELLED and booking["status_id"] == Status.CANCELLED:
            # Re-activating a cancelled booking must not create a clash.
            clash = self.bookings.overlapping(booking["resource_id"], booking["booking_date"],
                                              booking["start_time"], booking["end_time"],
                                              exclude_id=booking_id)
            if clash:
                raise BookingError("That slot has since been booked by someone else.")
        self.bookings.update(booking_id, status_id=status_id)

    def reschedule_options(self, booking, booking_date, duration, enforce_policy=True):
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
                              exclude_id=booking["booking_id"]):
                options.append(from_minutes(start))
        return options

    def find_available(self, booking_date, start_time, end_time, type_id=None,
                       min_capacity=None, accessible_only=False):
        """Resources that are open and free for the whole requested period."""
        window = self.opening_window(booking_date)
        if window is None or start_time < window[0] or end_time > window[1]:
            return []
        free = []
        for r in self.resources.list(type_id=type_id, active_only=True,
                                     accessible_only=accessible_only,
                                     min_capacity=min_capacity):
            if self.availability.closure_for(iso(booking_date), r["resource_id"]):
                continue
            if not self.bookings.overlapping(r["resource_id"], iso(booking_date),
                                             start_time, end_time):
                free.append(r)
        return free

    def _get_or_fail(self, booking_id):
        booking = self.bookings.get(booking_id)
        if booking is None:
            raise BookingError("Booking not found.")
        return booking
