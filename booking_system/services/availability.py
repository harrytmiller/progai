"""Read-only availability: is a resource open, and free, for a period?

Nothing here writes. BookingService uses it for its rules and keeps one-line
delegates, so pages that ask "what is free?" call the same code as the rules.
Where availability comes from depends on the kind of resource (see
services/common.py): room slots, a device's collection days (in the desk
hours), or opening hours.
"""

from datetime import datetime, timedelta

from ..repositories import (
    AvailabilityRepository,
    BookingRepository,
    ResourceRepository,
    SettingsRepository,
)
from ..timeutil import institution_now
from ..validation import from_minutes, iso, parse_date, to_minutes
from .common import DESK_HOURS, DEVICE_CATEGORY, SLOT_CATEGORIES, in_window, slots_cover


class AvailabilityService:
    def __init__(self, conn, clock=institution_now):
        self.conn = conn
        self.clock = clock
        self.availability = AvailabilityRepository(conn)
        self.bookings = BookingRepository(conn)
        self.resources = ResourceRepository(conn)
        self.settings = SettingsRepository(conn)

    # ---------------------------------------------------------------- hours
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

    def window_for(self, resource, booking_date):
        """(first, last) time a resource can be used that day, or None: a room's
        slots that day, the desk hours on a device's collection days, or the
        opening hours."""
        booking_date = parse_date(booking_date)
        rid = resource["resource_id"]
        if resource["category"] == DEVICE_CATEGORY:
            if booking_date.weekday() not in self.availability.device_days(rid):
                return None
            return None if self.availability.closure_for(iso(booking_date), rid) else DESK_HOURS
        if resource["category"] in SLOT_CATEGORIES:
            if self.availability.closure_for(iso(booking_date), rid):
                return None
            slots = self.availability.slots(rid, booking_date.weekday())
            return (slots[0]["start_time"], max(s["end_time"] for s in slots)) if slots else None
        return self.opening_window(booking_date, rid)

    def day_window(self, booking_date):
        """The earliest and latest time anything can be used that day (rooms'
        slots, opening hours and the device desk), or None if nothing can."""
        booking_date = parse_date(booking_date)
        if self.availability.closure_for(iso(booking_date), None):
            return None
        dow = booking_date.weekday()
        windows = [DESK_HOURS if self.availability.devices_on_day(dow) else None,
                   self.opening_window(booking_date),
                   self.availability.latest_close_any_resource(dow)]
        windows += [pair for slots in self.availability.slots_on_day(dow).values()
                    for pair in slots]
        windows = [w for w in windows if w]
        return (min(w[0] for w in windows), max(w[1] for w in windows)) if windows else None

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
        resource = self.resources.get(resource_id)
        window = self.window_for(resource, booking_date) if resource else None
        if window is None:
            return []
        step = self.settings.get_int("slot_minutes", 30)
        taken = self.bookings.active_on(iso(booking_date), resource_id)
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

    # ---------------------------------------------------------------- search
    def _day(self, booking_date):
        """Everything needed to answer "is X open and free?" for one day, loaded
        with a handful of queries instead of several per resource (avoids N+1)."""
        booking_date = parse_date(booking_date)
        key = iso(booking_date)
        cache = getattr(self, "_day_cache", None)
        if cache is None:
            cache = self._day_cache = {}
        if key in cache:
            return cache[key]
        dow = booking_date.weekday()
        campus = self.availability.hours_for(dow)
        closures = self.availability.closures_between(key, key)
        taken = {}
        for b in self.bookings.active_on(key):
            taken.setdefault(b["resource_id"], []).append(
                (to_minutes(b["start_time"]), to_minutes(b["end_time"])))
        now = self.clock()
        day = {"dow": dow, "campus": campus,
               "own_hours": {rid: row for (rid, d), row in
                             self.availability.all_resource_hours().items() if d == dow},
               "slots": self.availability.slots_on_day(dow),
               "devices": self.availability.devices_on_day(dow),
               "whole": {c["resource_id"] for c in closures if c["start_time"] is None},
               "part": [c for c in closures if c["start_time"] is not None],
               "taken": taken,
               "overdue": self.bookings.overdue_devices(now.date().isoformat(),
                                                        now.strftime("%H:%M"))}
        cache[key] = day
        return day

    def _closed(self, day, resource_id, s, e):
        """Closed all day, or a part-day closure overlapping [s, e) - or, for a
        moment (s == e), a closure that is on at that moment."""
        if None in day["whole"] or resource_id in day["whole"]:
            return True
        for c in day["part"]:
            if c["resource_id"] not in (None, resource_id):
                continue
            first, last = to_minutes(c["start_time"]), to_minutes(c["end_time"])
            if (first <= s < last) if s == e else (first < e and last > s):
                return True
        return False

    def _open_for(self, resource, booking_date, start_time, end_time, end_date=None):
        rid, category = resource["resource_id"], resource["category"]
        multi_day = end_date and parse_date(end_date) != parse_date(booking_date)
        if category == DEVICE_CATEGORY:     # collected, and returned, on its days in desk hours
            moments = [(booking_date, start_time), (end_date if multi_day else booking_date,
                                                    end_time)]
            return all(in_window(DESK_HOURS, at) and rid in self._day(on)["devices"]
                       and not self._closed(self._day(on), rid, to_minutes(at), to_minutes(at))
                       for on, at in moments)
        if multi_day:                       # past midnight: never a room (slots don't)
            return category not in SLOT_CATEGORIES and (
                self._open_for(resource, booking_date, start_time, "24:00")
                and self._open_for(resource, end_date, "00:00", end_time))
        day = self._day(booking_date)
        s, e = to_minutes(start_time), to_minutes(end_time)
        if category in SLOT_CATEGORIES:
            if not slots_cover(day["slots"].get(rid, ()), start_time, end_time):
                return False
        else:
            hours = day["own_hours"].get(rid) or day["campus"]
            if hours is None or hours["is_closed"]:
                return False
            if s < to_minutes(hours["open_time"]) or e > to_minutes(hours["close_time"]):
                return False
        return not self._closed(day, rid, s, e)

    def _is_taken(self, resource_id, booking_date, start_time, end_time, end_date=None):
        first, last = parse_date(booking_date), parse_date(end_date or booking_date)
        if last != first:      # overnight, or a loan over several days: every day it covers
            day = first
            while day <= last:
                if self._is_taken(resource_id, day, start_time if day == first else "00:00",
                                  end_time if day == last else "24:00"):
                    return True
                day += timedelta(days=1)
            return False
        s, e = to_minutes(start_time), to_minutes(end_time)
        day = self._day(booking_date)
        if resource_id in day["overdue"]:
            return True
        return any(bs < e and be > s for bs, be in day["taken"].get(resource_id, []))

    def find_available(self, booking_date, start_time, end_time, type_id=None,
                       min_capacity=None, accessible_only=False, end_date=None):
        """Resources that are open and free for the whole requested period."""
        self._day_cache = {}          # always start from fresh data
        return [r for r in self.resources.list(type_id=type_id, active_only=True,
                                               accessible_only=accessible_only,
                                               min_capacity=min_capacity)
                if self._open_for(r, booking_date, start_time, end_time, end_date)
                and not self._is_taken(r["resource_id"], booking_date, start_time, end_time,
                                       end_date)]

    def find_available_cached(self, booking_date, start_time, end_time, **filters):
        """Like find_available but reuses the day's data (for trying many start times)."""
        return [r for r in self.resources.list(active_only=True, **filters)
                if self._open_for(r, booking_date, start_time, end_time)
                and not self._is_taken(r["resource_id"], booking_date, start_time, end_time)]

    def find_busy(self, booking_date, start_time, end_time, type_id=None, min_capacity=None,
                  accessible_only=False, end_date=None):
        """Resources that are open then but already booked (waiting-list candidates)."""
        self._day_cache = {}
        return [r for r in self.resources.list(type_id=type_id, active_only=True,
                                               accessible_only=accessible_only,
                                               min_capacity=min_capacity)
                if self._open_for(r, booking_date, start_time, end_time, end_date)
                and self._is_taken(r["resource_id"], booking_date, start_time, end_time,
                                   end_date)]
