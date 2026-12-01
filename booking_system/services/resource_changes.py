"""Changes to what can be booked: closures, opening hours, availability
slots, device collection days, deactivating or editing a resource - and the
bookings they affect."""

import itertools
import logging
import sqlite3

from .. import codes
from ..db import Status, transaction
from ..validation import (
    iso,
    parse_date,
    to_minutes,
    validate_time_range,
)
from .common import (
    DESK_HOURS,
    DEVICE_CATEGORY,
    RESOURCE_CHANGE_REASON,
    ROOM_HOURS,
    SLOT_CATEGORIES,
    BookingError,
    _local_text,
    _Preview,
    _starts_at,
    db_errors_as_booking_errors,
    short_slot,
)

log = logging.getLogger("booking.service")


class ResourceChangesMixin:
    """Part of BookingService (``self`` is the service). Every change previews
    the bookings it would break, then cancels them only when confirmed."""

    # ============================================================ closures
    def add_closure(self, closure_date, resource_id=None, reason="", start_time=None,
                    end_time=None, actor_id=None, confirm=False):
        """Close a resource (or everything, resource_id None) for a day or part of
        one. Goes through change_availability: a preview unless ``confirm``, and
        what it breaks is cancelled in the same transaction."""
        closure_date = parse_date(closure_date, "Closure date")
        if closure_date < self.clock().date():
            raise BookingError("Closures can't be added in the past.", codes.VALIDATION_FAILED)
        if bool(start_time) != bool(end_time):
            raise BookingError("Give both a start and an end time, or neither for the whole day.",
                               codes.VALIDATION_FAILED)
        if start_time:
            start_time, end_time = validate_time_range(start_time, end_time)
        if resource_id and self.resources.get(resource_id) is None:
            raise BookingError("Choose a resource from the list.", codes.RESOURCE_NOT_FOUND)
        added = {}

        def apply():
            try:
                added["closure_id"] = self.availability.add_closure(
                    iso(closure_date), reason, resource_id, start_time, end_time)
            except sqlite3.IntegrityError:
                raise BookingError("There is already a closure for that date and resource.",
                                   codes.BOOKING_CONFLICT) from None
        impact = self.change_availability(
            apply, [resource_id] if resource_id else None, actor_id, confirm,
            {"change": "closure", "date": iso(closure_date), "part_day": bool(start_time),
             "reason": reason or None}, detail=reason)
        impact["closure_id"] = added.get("closure_id") if impact["applied"] else None
        log.info("Closure for %s (resource %s): %s", iso(closure_date), resource_id,
                 "applied" if impact["applied"] else "previewed")
        return impact

    def update_resource(self, resource_id, fields, actor_id, confirm=False):
        """Edit a resource (name, type, capacity, description, specs, unit number,
        active...). Refused while it is in use; a change that breaks upcoming
        bookings (deactivation, less capacity, another type) is previewed first."""
        def apply():
            try:
                self.resources.update(resource_id, **fields)
            except sqlite3.IntegrityError as err:
                if "device_number" in str(err) or "idx_resources_device_unit" in str(err):
                    raise BookingError(f"That device type already has unit "
                                       f"#{fields.get('device_number')}.",
                                       codes.VALIDATION_FAILED) from None
                if "resources.name" in str(err):
                    raise BookingError("A resource with that name already exists.",
                                       codes.VALIDATION_FAILED) from None
                raise
        return self.change_availability(apply, [resource_id], actor_id, confirm,
                                        {"change": "resource_updated", "active": fields.get(
                                            "active")}, strict=True)

    def set_campus_hours(self, hours, actor_id, confirm=False):
        """hours: {weekday: (open, close, closed)}. Narrowing them cancels what no
        longer fits (after a preview); resources with their own hours are unaffected."""
        def apply():
            for dow, (open_t, close_t, closed) in hours.items():
                self.availability.set_hours(dow, open_t, close_t, closed)
        return self.change_availability(apply, None, actor_id, confirm,
                                        {"change": "opening_hours", "scope": "campus"})

    def set_resource_hours(self, resource_id, hours, actor_id, confirm=False):
        """hours: {weekday: (open, close, closed) or None for the campus hours}.
        Only for resources that use opening hours: rooms use their slots and
        devices their collection days (in the desk hours)."""
        resource = self.resources.get(resource_id)
        if resource is None or resource["category"] in (*SLOT_CATEGORIES, DEVICE_CATEGORY):
            raise BookingError("Study rooms, labs and classrooms are available in the slots "
                               "you set, and devices on the collection days you set (between "
                               f"{DESK_HOURS[0]} and {DESK_HOURS[1]}): opening hours don't "
                               "apply to them.", codes.VALIDATION_FAILED)

        def apply():
            for dow, value in hours.items():
                if value is None:
                    self.availability.clear_resource_hours(resource_id, dow)
                else:
                    self.availability.set_resource_hours(resource_id, dow, *value)
        return self.change_availability(apply, [resource_id], actor_id, confirm,
                                        {"change": "opening_hours", "scope": "resource"},
                                        strict=True)

    def set_resource_slots(self, resource_id, days, slots, actor_id, confirm=False,
                           replace=True):
        """Admin: the availability slots of a lab, classroom or study room.
        ``days``: weekdays (0 = Monday) the change is for; ``slots``: the
        (start, end) times to give each of those days (``replace``: instead of
        what they had; otherwise added). An empty list with replace clears them.
        Bookings the new slots no longer allow are previewed, then cancelled with
        the people told (the same as an opening-hours change)."""
        resource = self.resources.get(resource_id)
        if resource is None or resource["category"] not in SLOT_CATEGORIES:
            raise BookingError("Only labs, classrooms and study rooms have availability "
                               "slots.", codes.VALIDATION_FAILED)
        cleaned = sorted({(validate_time_range(s, e)) for s, e in slots})
        first, last = ROOM_HOURS
        outside = [f"{s}-{e}" for s, e in cleaned
                   if to_minutes(s) < to_minutes(first) or to_minutes(e) > to_minutes(last)]
        if outside:
            raise BookingError(f"Study rooms, labs and classrooms are available between {first} "
                               f"and {last} only ({', '.join(outside[:4])} is outside that).",
                               codes.VALIDATION_FAILED)
        for (s1, e1), (s2, _e2) in itertools.pairwise(cleaned):
            if s2 < e1:
                raise BookingError(f"Slots {s1}-{e1} and {s2} overlap.", codes.VALIDATION_FAILED)
        if not days:
            raise BookingError("Choose at least one day.", codes.VALIDATION_FAILED)

        def apply():
            for dow in sorted(set(days)):
                if replace:
                    self.availability.clear_slots(resource_id, dow)
                for start, end in cleaned:
                    try:
                        self.availability.add_slot(resource_id, dow, start, end)
                    except sqlite3.IntegrityError:
                        raise BookingError(f"{start}-{end} overlaps a slot "
                                           f"{resource['name']} already has.",
                                           codes.VALIDATION_FAILED) from None
        return self.change_availability(apply, [resource_id], actor_id, confirm,
                                        {"change": "slots", "days": sorted(set(days)),
                                         "slots": [f"{s}-{e}" for s, e in cleaned],
                                         "replace": replace})

    def set_device_days(self, resource_id, days, actor_id, confirm=False, same_type=False):
        """Admin: the weekdays a device can be collected and returned on (at any
        time in the desk hours on those days). ``same_type``: every unit of this
        kind of device gets the same days. Bookings that no longer fit are
        previewed, then cancelled with the people told (like any availability
        change)."""
        resource = self.resources.get(resource_id)
        if resource is None or resource["category"] != DEVICE_CATEGORY:
            raise BookingError("Only devices have collection days.", codes.VALIDATION_FAILED)
        days = sorted(set(days))
        if any(d not in range(7) for d in days):
            raise BookingError("Choose days from Monday to Sunday.", codes.VALIDATION_FAILED)
        ids = ([r["resource_id"] for r in self.resources.list(type_id=resource["type_id"])]
               if same_type else [resource_id])

        def apply():
            for rid in ids:
                self.availability.set_device_days(rid, days)
        return self.change_availability(apply, ids, actor_id, confirm,
                                        {"change": "device_days", "days": days,
                                         "units": len(ids)})

    def delete_resource_slot(self, resource_id, slot_id, actor_id, confirm=False):
        def apply():
            if not self.availability.delete_slot(resource_id, slot_id):
                raise BookingError("That slot no longer exists.", codes.NOT_FOUND)
        return self.change_availability(apply, [resource_id], actor_id, confirm,
                                        {"change": "slot_removed", "slot": slot_id})

    def resource_in_use(self, resource_id):
        """The booking that makes a resource untouchable now: its device out on
        loan, or a booking of it in progress (start <= now <= end). Or None."""
        return self.bookings.in_use(resource_id, _local_text(self.clock()))

    # Bookings an availability change can make impossible, by the rule they now break
    _BROKEN_BY_CHANGE = (codes.OUTSIDE_OPENING_HOURS, codes.RESOURCE_INACTIVE,
                         codes.CAPACITY_EXCEEDED, codes.UNAUTHORISED_BOOKING_TYPE)

    def _broken(self, resource_ids):
        """Bookings not finished that the hard rules now refuse (closures, hours,
        inactive, capacity, type) - the same checks a new booking gets."""
        broken = {}
        for b in self.bookings.not_finished(_local_text(self.clock()), resource_ids):
            problems = self.check(b["user_id"], self.request_for(b), enforce_policy=False,
                                  exclude_id=b["booking_id"])
            if any(p.code in self._BROKEN_BY_CHANGE for p in problems):
                broken[b["booking_id"]] = b
        return broken

    def change_availability(self, apply, resource_ids, actor_id, confirm, audit, strict=False,
                            detail=None):
        """THE way availability changes (closure, hours, deactivation, resource
        edit). In one BEGIN IMMEDIATE transaction: make the change, then find the
        upcoming bookings it breaks (those the rules refuse now but didn't before,
        so unrelated bookings are never touched).

        Breaks nothing: applied at once. Otherwise, without ``confirm``, a preview:
        the impact is returned and everything rolled back. With ``confirm`` the
        impact is worked out again inside the transaction (never a stale preview),
        refused if any broken booking is in progress or a device is out, else each
        is cancelled (reason RESOURCE_CHANGE_REASON, cancel_source 'closure', no
        no-show), with its event places, notifications and audit, all or nothing.
        ``strict``: the resource itself must not be in use at all (edits).
        ``detail``: added to the reason people are told (a closure's own reason)."""
        impact = {}
        try:
            with transaction(self.conn), db_errors_as_booking_errors():
                if strict:
                    for rid in resource_ids:
                        busy = self.resource_in_use(rid)
                        if busy is not None:
                            raise BookingError(
                                f"{busy['resource_name']} is in use right now (booking "
                                f"#{busy['booking_id']}, {short_slot(busy)}), so it can't be "
                                "changed until that ends.", codes.RESOURCE_IN_USE)
                before = self._broken(resource_ids)
                apply()
                after = self._broken(resource_ids)
                hit = [b for bid, b in after.items() if bid not in before]
                now = self.clock()
                busy = [b for b in hit if b["status_id"] == Status.CHECKED_OUT
                        or _starts_at(b) <= now]
                events = [b for b in hit if b["booking_type"] == "staff_event"]
                impact = {"applied": False, "count": len(hit), "bookings": hit,
                          "dates": sorted({b["booking_date"] for b in hit}),
                          "resources": sorted({b["resource_name"] for b in hit}),
                          "events": len(events),
                          "attendees": sum(self.attendees.confirmed_count(e["booking_id"])
                                           for e in events),
                          "pending_requests": sum(b["status_id"] == Status.PENDING_APPROVAL
                                                  for b in hit),
                          "in_use": busy}
                if busy:
                    first = busy[0]
                    raise BookingError(f"{first['resource_name']} is in use (booking "
                                       f"#{first['booking_id']}, {short_slot(first)}), so this "
                                       "change can't be made until it ends.",
                                       codes.RESOURCE_IN_USE)
                if hit and not confirm:
                    raise _Preview
                why = f"{RESOURCE_CHANGE_REASON} ({detail})" if detail else RESOURCE_CHANGE_REASON
                for b in hit:
                    self._cancel(b, actor_id, why, source="closure")
                self.events.audit.add("availability_changed", "resource",
                                      resource_ids[0] if resource_ids else None, actor_id,
                                      {**audit, "cancelled": len(hit),
                                       "bookings": [b["booking_id"] for b in hit][:200]})
                impact["applied"] = True
        except _Preview:
            pass
        return impact
