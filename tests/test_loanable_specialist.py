"""Specialist equipment that can be lent out (phone recording kits) is a numbered
device with the same rules as cameras and audio kits; equipment used in place
(GPU workstations, the 3D printer) still cannot be lent. New resources start
without step-free access ticked."""

from datetime import timedelta

import pytest

from booking_system import codes
from booking_system.db import Status
from booking_system.repositories import BookingRepository, ResourceRepository
from booking_system.services import BookingError, BookingRequest

from .conftest import THURSDAY


def loan(rid, day=THURSDAY, start="10:00", end_day=None, end="12:00", **kw):
    return BookingRequest(rid, day, start, end, "Other", end_date=end_day or day, **kw)


@pytest.fixture
def kits(conn, data):
    repo = ResourceRepository(conn)
    return [repo.create(f"Phone Kit {n}", data["types"]["Phone recording kit"], device_number=n)
            for n in range(1, 5)]


@pytest.fixture
def cam(conn, data):
    return ResourceRepository(conn).create("Cam 1", data["types"]["Camera"], device_number=1)


def test_a_phone_kit_is_lent_like_any_device(service, conn, data, kits):
    bid = service.create(data["alice"], loan(kits[0]))
    booking = BookingRepository(conn).get(bid)
    assert booking["booking_type"] == "device_loan" and booking["status_id"] == Status.CONFIRMED


def test_a_phone_kit_is_listed_as_specialist_equipment(client, login, data, kits):
    login("admin@uni.ac.uk")
    page = client.get("/admin/resources").get_data(as_text=True)
    assert "Specialist equipment · Phone recording kit" in page


def test_students_have_one_device_in_total_specialist_or_not(service, data, kits, cam):
    service.create(data["alice"], loan(cam))
    with pytest.raises(BookingError) as err:
        service.create(data["alice"], loan(kits[0]))
    assert err.value.code == codes.POLICY_LIMIT


def test_staff_have_three_in_total_and_ask_for_a_fourth(service, conn, data, kits, cam):
    service.create(data["staff"], loan(cam), role="staff")
    for kit in kits[:2]:
        service.create(data["staff"], loan(kit), role="staff")
    with pytest.raises(BookingError) as err:
        service.create(data["staff"], loan(kits[2]), role="staff")
    assert err.value.code == codes.DEVICE_ALLOWANCE
    bid = service.create(data["staff"], loan(kits[2]), role="staff",
                         request_note="A workshop with four groups.")
    assert BookingRepository(conn).get(bid)["status_id"] == Status.PENDING_APPROVAL


def test_a_kit_loan_lasts_up_to_seven_days(service, data, kits):
    assert not service.check(data["alice"], loan(kits[0], end_day=THURSDAY + timedelta(days=7)))
    problems = service.check(data["alice"], loan(kits[0], end_day=THURSDAY + timedelta(days=8)))
    assert codes.POLICY_LIMIT in {p.code for p in problems}


@pytest.mark.parametrize("start,end", [("08:30", "12:00"), ("10:00", "16:30")])
def test_a_kit_is_collected_and_returned_between_9_and_16(service, data, kits, start, end):
    assert service.check(data["alice"], loan(kits[0], start=start, end=end))


def test_equipment_used_in_place_cannot_be_lent(service, data):
    problems = service.check(data["alice"], loan(data["gpu"], booking_type="device_loan"))
    assert codes.UNAUTHORISED_BOOKING_TYPE in {p.code for p in problems}


def test_a_new_resource_starts_without_step_free_access(client, login, data):
    login("admin@uni.ac.uk")
    page = client.get("/admin/resources/new").get_data(as_text=True)
    box = page.split('name="accessible"')[1].split(">")[0]
    assert "checked" not in box
