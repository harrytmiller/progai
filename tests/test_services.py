"""Booking rules: clash detection, opening hours, fairness limits, cancel/reschedule."""

from datetime import date, timedelta

import pytest

from booking_system.db import Status
from booking_system.services import BookingError
from booking_system.validation import ValidationError

from .conftest import SUNDAY, THURSDAY, TODAY


def problems(service, user, req, **kw):
    return service.check(user, req, **kw)


def test_valid_booking_is_created(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    assert service.bookings.get(bid)["status"] == "Confirmed"


def test_clash_on_same_resource_is_rejected(service, data, make_request):
    service.create(data["alice"], make_request(data["room"], start="10:00", end="12:00"))
    with pytest.raises(BookingError) as err:
        service.create(data["bob"], make_request(data["room"], start="11:00", end="13:00"))
    assert "already booked" in str(err.value)


def test_back_to_back_bookings_are_allowed(service, data, make_request):
    service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    service.create(data["bob"], make_request(data["room"], start="11:00", end="12:00"))


def test_cancelled_booking_frees_the_slot(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    service.cancel(bid, actor_id=data["alice"])
    service.create(data["bob"], make_request(data["room"]))


def test_person_cannot_be_in_two_places_at_once(service, data, make_request):
    service.create(data["alice"], make_request(data["room"]))
    with pytest.raises(BookingError) as err:
        service.create(data["alice"], make_request(data["room2"], start="10:30", end="11:30"))
    assert "already has a booking" in str(err.value)


def test_outside_opening_hours(service, data, make_request):
    # Default weekday hours are 08:00-21:00
    assert problems(service, data["alice"], make_request(data["room"], start="07:00", end="08:00"))
    assert problems(service, data["alice"], make_request(data["room"], start="20:30", end="21:30"))


def test_closed_day_is_rejected(service, data, make_request):
    p = problems(service, data["alice"], make_request(data["room"], day=SUNDAY))
    assert any("not available" in x for x in p)


def test_resource_closure(service, data, make_request):
    service.availability.add_closure(THURSDAY.isoformat(), "Maintenance", data["room"])
    p = problems(service, data["alice"], make_request(data["room"]))
    assert any("Maintenance" in x for x in p)
    # other resources are unaffected
    assert not problems(service, data["alice"], make_request(data["room2"]))


def test_capacity(service, data, make_request):
    p = problems(service, data["alice"], make_request(data["gpu"], attendees=2))
    assert any("at most 1" in x for x in p)


def test_inactive_resource(service, data, make_request, conn):
    conn.execute("UPDATE resources SET active = 0 WHERE resource_id = ?", (data["room"],))
    assert problems(service, data["alice"], make_request(data["room"]))


def test_end_must_follow_start(make_request, data):
    """Checked when the request is built, before any rule runs."""
    with pytest.raises(ValidationError, match="after start"):
        make_request(data["room"], start="11:00", end="10:00")


# ---- student policy rules
def test_cannot_book_the_past(service, data, make_request):
    p = problems(service, data["alice"], make_request(data["room"], day=TODAY, start="08:00",
                                                      end="09:00"))
    assert any("already passed" in x for x in p)


def test_advance_booking_window(service, data, make_request):
    too_far = TODAY + timedelta(days=15)
    while too_far.weekday() == 6:
        too_far += timedelta(days=1)
    p = problems(service, data["alice"], make_request(data["room"], day=too_far))
    assert any("in advance" in x for x in p)


def test_maximum_duration(service, data, make_request):
    p = problems(service, data["alice"], make_request(data["room"], start="09:00", end="12:30"))
    assert any("at most 3h" in x for x in p)


def test_slot_boundaries(service, data, make_request):
    p = problems(service, data["alice"], make_request(data["room"], start="10:15", end="11:15"))
    assert any("30-minute" in x for x in p)


def test_fair_use_limit_on_upcoming_bookings(service, data, make_request):
    service.settings.set("max_active_bookings", 2)
    service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    service.create(data["alice"], make_request(data["room"], start="12:00", end="13:00"))
    with pytest.raises(BookingError) as err:
        service.create(data["alice"], make_request(data["room"], start="14:00", end="15:00"))
    assert "limit 2" in str(err.value)


def test_admin_can_bypass_policy_but_not_clashes(service, data, make_request):
    long_past = make_request(data["room"], day=date(2026, 11, 2), start="09:00", end="15:00")
    service.create(data["bob"], long_past, enforce_policy=False)
    with pytest.raises(BookingError):
        service.create(data["alice"], long_past, enforce_policy=False)


# ---- reschedule / cancel / status
def test_reschedule_ignores_its_own_slot(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    service.reschedule(bid, make_request(data["room"], start="10:30", end="11:30"))
    assert service.bookings.get(bid)["start_time"] == "10:30"


def test_reschedule_into_a_clash_fails(service, data, make_request):
    service.create(data["bob"], make_request(data["room"], start="12:00", end="13:00"))
    bid = service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    with pytest.raises(BookingError):
        service.reschedule(bid, make_request(data["room"], start="12:00", end="13:00"))
    assert service.bookings.get(bid)["start_time"] == "10:00"  # unchanged


def test_students_can_only_cancel_their_own(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    with pytest.raises(BookingError):
        service.cancel(bid, actor_id=data["bob"])
    service.cancel(bid, is_admin=True)
    assert service.bookings.get(bid)["status_id"] == Status.CANCELLED


def test_cannot_cancel_twice(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    service.cancel(bid, actor_id=data["alice"])
    with pytest.raises(BookingError):
        service.cancel(bid, actor_id=data["alice"])


def test_reactivating_a_cancelled_booking_checks_for_clash(service, data, make_request):
    first = service.create(data["alice"], make_request(data["room"]))
    service.cancel(first, actor_id=data["alice"])
    service.create(data["bob"], make_request(data["room"]))
    with pytest.raises(BookingError):
        service.set_status(first, Status.CONFIRMED)


# ---- finding space
def test_find_available_excludes_booked_and_small_resources(service, data, make_request):
    service.create(data["alice"], make_request(data["room"]))
    free = service.find_available(THURSDAY, "10:00", "11:00")
    assert {r["name"] for r in free} == {"Lab 1", "GPU 1", "Study Room 2"}
    free = service.find_available(THURSDAY, "10:00", "11:00", min_capacity=5)
    assert {r["name"] for r in free} == {"Lab 1"}
    assert service.find_available(SUNDAY, "10:00", "11:00") == []


def test_slots_mark_taken_and_past_times(service, data, make_request):
    service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    slots = {s["start"]: s["free"] for s in service.slots(data["room"], THURSDAY)}
    assert slots["09:30"] and not slots["10:00"] and not slots["10:30"] and slots["11:00"]
    today_slots = {s["start"]: s["free"] for s in service.slots(data["room"], TODAY)}
    assert not today_slots["08:30"] and today_slots["09:30"]


def test_reschedule_options_skip_clashes_and_keep_own_slot(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    service.create(data["bob"], make_request(data["room"], start="12:00", end="13:00"))
    booking = service.bookings.get(bid)
    options = service.reschedule_options(booking, THURSDAY, 60)
    assert "10:00" in options                 # its own slot is still valid
    assert "11:30" not in options and "12:00" not in options and "12:30" not in options
    assert "11:00" in options and "13:00" in options
    assert options[-1] == "19:00"             # the room's last slot ends at 20:00
    assert service.reschedule_options(booking, SUNDAY, 60) == []
