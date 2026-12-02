"""An attack that tries to book as many appointments as possible. These tests
only try the limits that are already in the code; they change none of them."""

from datetime import datetime, timedelta

import pytest

from booking_system.db import Status
from booking_system.repositories import BookingRepository, DirectoryRepository, UserRepository
from booking_system.services import BookingError, BookingRequest

from .conftest import TODAY            # Wednesday 18 Nov 2026

STUDY_ROOMS = ("room", "room2")


def _hammer(service, user, rooms, days=20, role="student"):
    """Try every hour of every day for the next `days` days in every room.
    Returns the bookings that were accepted and how many were refused."""
    accepted, refused = [], 0
    for offset in range(days):
        day = TODAY + timedelta(days=offset)
        for hour in range(9, 17):
            for room in rooms:
                request = BookingRequest(room, day, f"{hour:02d}:00", f"{hour + 1:02d}:00",
                                         "Individual study", 1)
                try:
                    accepted.append((service.create(user, request, role=role), day))
                except BookingError:
                    refused += 1
    return accepted, refused


def _minutes(conn, user, monday):
    return BookingRepository(conn).study_room_minutes(
        user, monday.isoformat(), (monday + timedelta(days=6)).isoformat())


def test_a_student_hammering_the_booking_form_stays_inside_every_limit(conn, data, service):
    rooms = [data[k] for k in STUDY_ROOMS]
    accepted, refused = _hammer(service, data["alice"], rooms)
    assert accepted and refused > 100                      # most attempts were refused
    assert len(accepted) <= 5                              # 5 upcoming bookings at once
    assert max(d for _, d in accepted) <= TODAY + timedelta(days=14)     # 14 days ahead
    per_day = {}
    for bid, day in accepted:
        row = BookingRepository(conn).get(bid)
        per_day[day] = per_day.get(day, 0) + 60
        assert row["status_id"] == Status.CONFIRMED
    assert max(per_day.values()) <= 120                    # 2 hours a day
    for monday in {d - timedelta(days=d.weekday()) for d in per_day}:
        assert _minutes(conn, data["alice"], monday) <= 420        # 7 hours a week


def test_a_guest_cannot_get_more_than_a_student(conn, data, service):
    """A verified guest books under their own record, with the same limits."""
    DirectoryRepository(conn).add("student", "4444444", "gus@uni.ac.uk", "Gus Guest", "MSc AI")
    guest = UserRepository(conn).create("4444444", "Gus Guest", "gus@uni.ac.uk", "",
                                        role="student", is_guest=True, department_id=data["wmg"],
                                        student_number="4444444", verified_at="2026-11-01T09:00:00")
    accepted, _ = _hammer(service, guest, [data["room"], data["room2"]])
    assert 0 < len(accepted) <= 5
    for monday in {d - timedelta(days=d.weekday()) for _, d in accepted}:
        assert _minutes(conn, guest, monday) <= 420


def test_seven_hours_a_week_counts_bookings_that_already_happened(conn, data, service, clock):
    """Hours already used (completed or missed) still count towards the week."""
    monday = TODAY - timedelta(days=TODAY.weekday())
    used = [(monday, "09:00", Status.COMPLETED), (monday + timedelta(days=1), "09:00", Status.NO_SHOW)]
    for day, start, status in used:
        bid = service.create(data["alice"], BookingRequest(data["room"], day, start,
                             f"{int(start[:2]) + 2:02d}:00", "Individual study", 1),
                             enforce_policy=False)
        BookingRepository(conn).set_status(bid, status) if hasattr(
            BookingRepository(conn), "set_status") else conn.execute(
            "UPDATE bookings SET status_id = ? WHERE booking_id = ?", (int(status), bid))
    assert _minutes(conn, data["alice"], monday) == 240          # 4 hours already used
    accepted, _ = _hammer(service, data["alice"], [data["room"], data["room2"]], days=5)
    assert _minutes(conn, data["alice"], monday) <= 420          # never past 7 hours
    assert sum(1 for _, d in accepted if d >= TODAY and d < monday + timedelta(days=7)) <= 3


def test_cancelled_bookings_do_not_use_up_the_week(conn, data, service):
    monday = TODAY - timedelta(days=TODAY.weekday())
    first = service.create(data["alice"], BookingRequest(data["room"], TODAY + timedelta(days=1),
                           "10:00", "12:00", "Individual study", 1))
    service.cancel(first, actor_id=data["alice"])
    assert _minutes(conn, data["alice"], monday) == 0


def test_a_ban_removes_every_upcoming_booking(conn, data, service, clock):
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "")
    kai = UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                      student_number="0000901", verified_at="x")
    later = [service.create(kai, BookingRequest(data["room2"], TODAY + timedelta(days=n),
             "10:00", "11:00", "Individual study", 1)) for n in (2, 6, 7, 8, 9)]   # weekdays only
    for day, start in ((TODAY, "09:00"), (TODAY, "11:00"), (TODAY + timedelta(days=1), "13:00")):
        bid = service.create(kai, BookingRequest(data["room"], day, start,
                             f"{int(start[:2]) + 1:02d}:00", "Individual study", 1),
                             enforce_policy=False)
        clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
        service.set_status(bid, Status.NO_SHOW)         # no-shows on two different days
        clock.now = datetime(2026, 11, 18, 9, 0)
    assert DirectoryRepository(conn).get("student", "0000901")["is_restricted"] == 1
    for bid in later:
        assert BookingRepository(conn).get(bid)["status_id"] == Status.CANCELLED
    with pytest.raises(BookingError):
        service.create(kai, BookingRequest(data["room2"], TODAY + timedelta(days=2),
                       "10:00", "11:00", "Individual study", 1))
