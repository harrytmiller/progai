"""The waiting list for a resource and time that is already taken."""

import sqlite3
from datetime import datetime, timedelta

from .. import codes
from ..db import Status, transaction
from ..permissions import policy_role
from ..validation import (
    iso,
    to_minutes,
)
from .common import (
    APPROVAL_TYPES,
    BookingError,
    BookingRequest,
    _starts_at,
    short_slot,
)


class WaitlistMixin:
    """Part of BookingService (``self`` is the service)."""

    # ============================================================ waiting list
    def join_waitlist(self, user_id, request, role="student"):
        """Wait for a taken time. Only for something the person could book then
        (their kind of resource, its slots or hours, their allowances): the one
        thing in the way must be that someone else has it."""
        resource = self.resources.get(request.resource_id)
        if resource is None:
            raise BookingError("That resource does not exist.", codes.RESOURCE_NOT_FOUND)
        if resource["category"] == "physical_device":
            raise BookingError("Devices have no waiting list: choose another unit or time.",
                               codes.VALIDATION_FAILED)
        if request.attendees > resource["capacity"]:
            raise BookingError(f"{resource['name']} holds at most {resource['capacity']}.",
                               codes.CAPACITY_EXCEEDED)
        if not self.settings.get_bool("waitlist_enabled"):
            raise BookingError("The waiting list is switched off.", codes.POLICY_LIMIT)
        starts = datetime.combine(request.booking_date, datetime.min.time()) + timedelta(
            minutes=to_minutes(request.start_time))
        if starts <= self.clock():
            raise BookingError("That time has already passed.", codes.INVALID_TIME_RANGE)
        with transaction(self.conn):
            if not self.bookings.overlapping(request.resource_id, iso(request.booking_date),
                                             request.start_time, request.end_time):
                raise BookingError("That time is free - book it now instead.",
                                   codes.VALIDATION_FAILED)
            taken = f"{resource['name']} is already booked during that time."
            problems = [p for p in self.check(user_id, request, role=role) if p != taken]
            if problems:
                raise BookingError(problems)
            try:
                return self.waitlist.add(user_id, request.resource_id, iso(request.booking_date),
                                         request.start_time, request.end_time, request.reason,
                                         request.attendees)
            except sqlite3.IntegrityError:
                raise BookingError("You're already on the waiting list for that time.",
                                   codes.BOOKING_CONFLICT) from None

    def leave_waitlist(self, waitlist_id, user_id):
        with transaction(self.conn):
            entry = self.waitlist.get(waitlist_id)
            if entry is None or entry["user_id"] != user_id or entry["status"] != "waiting":
                raise BookingError("That waiting-list entry can't be removed.",
                                   codes.NOT_FOUND)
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
            resource = self.resources.get(entry["resource_id"])
            booking_type = self.default_type(resource, user["role"])
            if booking_type == "computer_request":
                continue       # requests need an admin's approval; never offered automatically
            request = BookingRequest(entry["resource_id"], entry["booking_date"],
                                     entry["start_time"], entry["end_time"], entry["reason"],
                                     entry["attendees"])
            role = policy_role(user)
            if self.check(user["user_id"], request, enforce_policy=role is not None,
                          role=role or "student"):
                continue
            pending = booking_type in APPROVAL_TYPES
            booking_id = self.bookings.create(
                user["user_id"], request.resource_id, entry["booking_date"], request.start_time,
                request.end_time, request.reason, request.attendees, created_by=None,
                status_id=Status.PENDING_APPROVAL if pending else Status.CONFIRMED,
                booking_type=booking_type,
                booker_role=user["role"] if user["role"] in ("student", "staff") else None)
            self.waitlist.set_status(entry["waitlist_id"], "booked", booking_id)
            booking = self.bookings.get(booking_id)
            if pending:
                self.events.add(booking_id, None, "waitlist_requested", short_slot(booking))
                self._notify_request_received(booking)
                continue
            self.events.add(booking_id, None, "waitlist_booked", short_slot(booking))
            self.notifier.notify(user["user_id"], "A space you were waiting for is yours",
                                 f"{booking['resource_name']} became free, so we booked it for "
                                 f"you: {short_slot(booking)} (reference #{booking_id}). "
                                 "Cancel it from your account if you no longer need it.",
                                 "/account/", kind="waitlist_booked")
