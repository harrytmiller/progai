"""Staff events: students signing up to a staff_event booking of a lab or classroom.

This works alongside BookingService (it uses the same transactions, rules and
audit log). Capacity is checked inside a BEGIN IMMEDIATE transaction, and the
database trigger refuses an attendee beyond the event's capacity as a last
line of defence, so simultaneous sign-ups for the last place can never both
succeed. A student who cancels and signs up again reuses their record.
"""

import logging

from .. import codes
from ..db import Status, transaction
from ..permissions import can_record_attendance
from ..timeutil import institution_now
from .booking import BookingService
from .common import (
    BookingError,
    _ends_at,
    _starts_at,
    db_errors_as_booking_errors,
    short_slot,
)

log = logging.getLogger("booking.events")


class EventService:
    def __init__(self, conn, clock=institution_now, base_url=""):
        self.conn = conn
        self.clock = clock
        self.bookings = BookingService(conn, clock, base_url)

    def _event_or_fail(self, booking_id):
        event = self.bookings.bookings.get(booking_id)
        if event is None or event["booking_type"] != "staff_event":
            raise BookingError("That event doesn't exist.", codes.NOT_FOUND)
        return event

    def _student_or_fail(self, user_id):
        user = self.bookings.users.get(user_id)
        if user is None or user["role"] != "student":
            raise BookingError("Only students sign up to events.",
                               codes.UNAUTHORISED_BOOKING_TYPE)
        if not user["student_number"]:
            raise BookingError("Your account isn't linked to a university student record yet. "
                               "Contact the Learning Resources team.",
                               codes.IDENTITY_VERIFICATION_FAILED)
        return user

    def register(self, booking_id, user_id):
        """Sign a verified student up to an upcoming event. Returns the attendee id."""
        with transaction(self.conn), db_errors_as_booking_errors():
            event = self._event_or_fail(booking_id)
            user = self._student_or_fail(user_id)
            if event["status_id"] != Status.CONFIRMED:
                raise BookingError(f"This event is {event['status'].lower()}.",
                                   codes.INVALID_STATUS_TRANSITION)
            if _starts_at(event) <= self.clock():
                raise BookingError("This event has already started.",
                                   codes.INVALID_STATUS_TRANSITION)
            problems = self.bookings.restriction_problems(user)
            if problems:
                raise BookingError(problems)
            attendees = self.bookings.attendees
            existing = attendees.get(booking_id, user["student_number"])
            if existing is not None and existing["status"] == "confirmed":
                raise BookingError("You're already signed up to this event.",
                                   codes.BOOKING_CONFLICT)
            if self.bookings.person_busy(user_id, event["booking_date"], event["start_time"],
                                         event["end_time"],
                                         exclude_attendee=existing["attendee_id"] if existing
                                         else None):
                raise BookingError("You already have a booking or another event at that time.",
                                   codes.BOOKING_CONFLICT)
            if attendees.confirmed_count(booking_id) >= event["event_capacity"]:
                raise BookingError("Sorry, the event is full.", codes.CAPACITY_EXCEEDED)
            if existing is not None:              # signed up before and cancelled: reuse it
                attendees.set_status(existing["attendee_id"], "confirmed")
                attendee_id = existing["attendee_id"]
            else:
                attendee_id = attendees.add(booking_id, user["student_number"])
            self.bookings.events.audit.add("signed_up", "event_attendee", attendee_id, user_id,
                                           {"event": booking_id})
            self.bookings.notifier.notify(
                user_id, f"You're signed up: {event['event_title'] or event['resource_name']}",
                f"You have a place at event #{booking_id} in {event['resource_name']} "
                f"({event['location'] or 'location TBC'}), {short_slot(event)}.", "/events",
                kind="event_signup", booking_id=booking_id)
        return attendee_id

    def cancel(self, booking_id, user_id):
        """Give up a place before the event starts (it goes back to the pool)."""
        with transaction(self.conn):
            event = self._event_or_fail(booking_id)
            user = self._student_or_fail(user_id)
            existing = self.bookings.attendees.get(booking_id, user["student_number"])
            if existing is None or existing["status"] != "confirmed":
                raise BookingError("You aren't signed up to this event.", codes.NOT_FOUND)
            if _starts_at(event) <= self.clock():
                raise BookingError("This event has already started.",
                                   codes.INVALID_STATUS_TRANSITION)
            self.bookings.attendees.set_status(existing["attendee_id"], "cancelled")
            self.bookings.events.audit.add("sign_up_cancelled", "event_attendee",
                                           existing["attendee_id"], user_id,
                                           {"event": booking_id})
            self.bookings.notifier.notify(
                user_id, f"Place given up: {event['event_title'] or event['resource_name']}",
                f"You gave up your place at event #{booking_id} ({short_slot(event)}). "
                "Sign up again from the Events page if places are left.", "/events",
                kind="event_signup_cancelled", booking_id=booking_id)

    def mark_attendance(self, booking_id, attendee_id, attended, actor_id):
        """The host (or an admin) records, after the event, whether a student who
        took a place came. Absent counts as one no-show (once, no-show rule);
        changing it to attended corrects it."""
        with transaction(self.conn):
            event = self._event_or_fail(booking_id)
            actor = self.bookings.users.get(actor_id) if actor_id else None
            if not can_record_attendance(actor, event):
                raise BookingError("Only the event's host or an admin can record attendance.",
                                   codes.PERMISSION_DENIED)
            if event["status_id"] in Status.NON_BLOCKING:
                raise BookingError(f"This event is {event['status'].lower()}.",
                                   codes.INVALID_STATUS_TRANSITION)
            if _ends_at(event) > self.clock():
                raise BookingError("Attendance is recorded once the event has finished.",
                                   codes.INVALID_STATUS_TRANSITION)
            attendee = self.bookings.attendees.get_by_id(attendee_id)
            if attendee is None or attendee["booking_id"] != booking_id \
                    or attendee["status"] != "confirmed":
                raise BookingError("That student didn't have a place at this event.",
                                   codes.NOT_FOUND)
            if attendee["user_id"] is None:
                raise BookingError("That person's account was deleted, so nothing more is "
                                   "recorded about them.", codes.NOT_FOUND)
            outcome = "attended" if attended else "absent"
            if attendee["outcome"] == outcome:
                return
            self.bookings.attendees.set_outcome(attendee_id, outcome)
            if attended:
                self.bookings.void_penalty("attendee", attendee_id, attendee["user_id"])
            else:
                self.bookings.penalise(attendee["user_id"], "attendee", attendee_id,
                                       "absent from event")
            self.bookings.events.audit.add("attendance_marked", "event_attendee", attendee_id,
                                           actor_id, {"event": booking_id, "outcome": outcome})

    def upcoming(self, user=None):
        """Events still to come, each with places left and whether `user` is going."""
        today = self.clock().date().isoformat()
        mine = (self.bookings.attendees.events_for_student(user["student_number"])
                if user and user["student_number"] else {})
        now = self.clock()
        result = []
        for e in self.bookings.bookings.staff_events(today):
            if _starts_at(e) <= now:
                continue
            result.append({"event": e, "places_left": e["event_capacity"] - e["places_taken"],
                           "my_status": mine.get(e["booking_id"])})
        return result

    def my_places(self, user):
        """Upcoming confirmed places and the student's event history."""
        if not user or not user["student_number"]:
            return [], []
        now = self.clock()
        upcoming, history = [], []
        for event in self.bookings.attendees.places_for_student(user["student_number"]):
            if (event["place_status"] == "confirmed" and event["status_id"] == Status.CONFIRMED
                    and _starts_at(event) > now):
                upcoming.append(event)
            else:
                history.append(event)
        return upcoming[::-1], history
