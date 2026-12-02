"""Recurring bookings: weekly or fortnightly repeats made by staff and admins."""

from datetime import datetime, timedelta

from .. import codes
from ..db import Status, transaction
from ..validation import (
    iso,
    parse_date,
    parse_int,
    to_minutes,
)
from .common import (
    APPROVAL_TYPES,
    BookingError,
    BookingRequest,
    _ends_at,
    db_errors_as_booking_errors,
    short_slot,
)


class SeriesMixin:
    """Part of BookingService (``self`` is the service)."""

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
        with transaction(self.conn), db_errors_as_booking_errors():
            resource = self.resources.get(resource_id)
            if resource is None:
                raise BookingError("That resource does not exist.", codes.RESOURCE_NOT_FOUND)
            owner = self.users.get(user_id)
            booking_type = self.default_type(resource, owner["role"] if owner else None)
            pending = booking_type in APPROVAL_TYPES
            if resource["category"] == "physical_device":
                # a series would skip the loan rules (devices at a time, requests)
                raise BookingError("Devices are lent one loan at a time, so they can't repeat: "
                                   "book each loan on the Book page.",
                                   codes.UNAUTHORISED_BOOKING_TYPE)
            series_id = self.series.create(user_id, resource_id, actor_id, iso(first_date),
                                           start_time, end_time, occurrences, interval_weeks,
                                           reason)
            user = self.users.get(user_id)
            booker_role = user["role"] if user and user["role"] in ("student", "staff") else None
            for i in range(occurrences):
                day = first_date + timedelta(weeks=i * interval_weeks)
                request = BookingRequest(resource_id, day, start_time, end_time, reason, attendees,
                                         booking_type)
                if datetime.combine(day, datetime.min.time()) + timedelta(
                        minutes=to_minutes(start_time)) <= now:
                    skipped.append((day, "in the past"))
                    continue
                problems = self.check(user_id, request, enforce_policy=False)
                if problems:
                    skipped.append((day, problems[0]))
                    continue
                booking_id = self.bookings.create(
                    user_id, resource_id, iso(day), start_time, end_time, reason,
                    request.attendees, series_id=series_id, created_by=actor_id,
                    status_id=Status.PENDING_APPROVAL if pending else Status.CONFIRMED,
                    booking_type=booking_type, booker_role=booker_role)
                booking = self.bookings.get(booking_id)
                self.events.add(booking_id, actor_id, "created",
                                f"{short_slot(booking)} (series #{series_id})")
                if pending:
                    self._notify_request_received(booking)
                created.append(booking_id)
            if not created:
                raise BookingError(["None of those dates could be booked."]
                                   + [f"{d:%a} {d.day} {d:%b}: {why}" for d, why in skipped],
                                   codes.BOOKING_CONFLICT)
            self.events.add(None, actor_id, "series_created",
                            f"series #{series_id}: {len(created)} of {occurrences} booked")
            self.notifier.notify(user_id, "Recurring request received" if pending
                                 else "Recurring booking created",
                                 f"{len(created)} of {occurrences} dates "
                                 f"{'are waiting for approval' if pending else 'were booked'} for "
                                 f"{resource['name']} at {start_time}-{end_time}."
                                 + (" Skipped: " + "; ".join(f"{d:%a} {d.day} {d:%b} ({why})"
                                                            for d, why in skipped)
                                    if skipped else ""), "/account/", kind="series_created")
        return {"series_id": series_id, "created": created, "skipped": skipped,
                "occurrences": occurrences, "pending": pending}

    def cancel_series(self, series_id, from_date, actor_id):
        from_date = parse_date(from_date)
        count = 0
        with transaction(self.conn):
            rows, _ = self.bookings.search(series_id=series_id,
                                           date_from=iso(from_date), limit=None, order="oldest")
            for booking in rows:
                if booking["status_id"] not in Status.UPCOMING or _ends_at(booking) <= self.clock():
                    continue                       # already happened: history stays
                self._cancel(booking, actor_id, "recurring series cancelled")
                count += 1
        return count
