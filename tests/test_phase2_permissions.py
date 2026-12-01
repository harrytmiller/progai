"""Phase 2, role permission matrix (server side) and identity-level conflicts."""

import pytest

from booking_system import codes
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest
from booking_system.services.events import EventService

from .conftest import PASSWORD, THURSDAY


def req(resource_id, start="10:00", end="11:00", **kw):
    return BookingRequest(resource_id, THURSDAY, start, end, kw.pop("reason", "Other"), **kw)


def codes_for(service, user_id, request, **kw):
    return [p.code for p in service.check(user_id, request, **kw)]


@pytest.fixture
def kit(conn, data):
    resources = ResourceRepository(conn)
    return {"camera": resources.create("Cam 1", data["types"]["Camera"]),
            "laptop": resources.create("Laptop 1", data["types"]["Computer"]),
            "classroom": resources.create("Room C1", data["types"]["Classroom"], capacity=20)}


# role x resource: (student, staff, admin) may book? Admins are staff (ADMIN_EMAILS
# lists them), so they book exactly what staff book.
MATRIX = [("room", True, False, False), ("lab", False, True, True),
          ("classroom", False, True, True), ("camera", True, True, True),
          ("laptop", True, True, True)]


@pytest.mark.parametrize("name,student,staff,admin", MATRIX)
def test_the_permission_matrix(service, data, kit, name, student, staff, admin):
    rid = data.get(name) or kit[name]
    for who, allowed in (("alice", student), ("staff", staff), ("admin", admin)):
        problems = codes_for(service, data[who], req(rid))
        assert (codes.UNAUTHORISED_BOOKING_TYPE not in problems) is allowed, (name, who)


def test_staff_book_labs_privately_by_default(service, conn, data):
    bid = service.create(data["staff"], req(data["lab"]))
    assert BookingRepository(conn).get(bid)["booking_type"] == "staff_private"


def test_labs_cannot_be_booked_as_ordinary_bookings(service, data):
    assert codes.UNAUTHORISED_BOOKING_TYPE in codes_for(
        service, data["staff"], req(data["lab"], booking_type="standard"))


def test_staff_cannot_reschedule_into_a_study_room(service, conn, data):
    bid = service.create(data["staff"], req(data["lab"]))
    booking = BookingRepository(conn).get(bid)
    with pytest.raises(BookingError) as err:
        service.admin_update(bid, req(data["room"]), booking["status_id"], data["admin"])
    assert err.value.code == codes.UNAUTHORISED_BOOKING_TYPE


def test_guests_get_the_rules_of_their_verified_role(service, data):
    assert codes.UNAUTHORISED_BOOKING_TYPE in codes_for(service, -1, req(data["room"]),
                                                        role="staff")
    assert codes.UNAUTHORISED_BOOKING_TYPE not in codes_for(service, -1, req(data["room"]),
                                                            role="student")
    assert codes.UNAUTHORISED_BOOKING_TYPE in codes_for(service, -1, req(data["lab"]),
                                                        role="student")


def test_the_web_form_cannot_choose_a_role_or_a_booking_type(app, conn, data):
    client = app.test_client()
    client.post("/login", data={"email": "alice@uni.ac.uk", "password": PASSWORD})
    for extra in ({"booking_type": "staff_private"}, {"role": "staff"}, {"user_role": "staff"}):
        client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                                   "duration": "60", "attendees": "1",
                                   "resource_id": data["lab"], "reason": "Other", **extra})
    assert BookingRepository(conn).search()[1] == 0


def test_admins_book_as_the_staff_they_are(app, conn, data, service):
    client = app.test_client()
    client.post("/login", data={"email": "admin@uni.ac.uk", "password": PASSWORD})
    client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                               "duration": "60", "attendees": "1", "resource_id": data["gpu"],
                               "reason": "Other"})
    made = BookingRepository(conn).search()[0]
    assert [(b["user_id"], b["booker_role"]) for b in made] == [(data["admin"], "staff")]
    with pytest.raises(BookingError) as err:             # staff rules: no study rooms
        service.create(data["admin"], req(data["room"]))
    assert err.value.code == codes.UNAUTHORISED_BOOKING_TYPE


# ---------------------------------------------------------- identity conflicts
def test_a_device_loan_can_run_alongside_a_room(service, data, kit):
    service.create(data["alice"], req(data["room"]))
    assert service.create(data["alice"], req(kit["camera"]))


def test_rooms_still_cannot_overlap_for_one_person(service, data):
    service.create(data["alice"], req(data["room"]))
    with pytest.raises(BookingError) as err:
        service.create(data["alice"], req(data["room2"], "10:30", "11:30"))
    assert err.value.code == codes.BOOKING_CONFLICT


@pytest.fixture
def linked_student(conn, data):
    DirectoryRepository(conn).add("student", "0000555", "eve@uni.ac.uk", "Eve Ade", "")
    return UserRepository(conn).create("0000555", "Eve Ade", "eve@uni.ac.uk", "",
                                       student_number="0000555", verified_at="x")


def test_an_event_place_and_a_room_cannot_overlap(service, conn, clock, data,
                                                  linked_student):
    event = service.create(data["staff"], req(data["lab"], "10:00", "12:00",
                                              booking_type="staff_event", event_capacity=5,
                                              event_title="Workshop"))
    EventService(conn, clock).register(event, linked_student)
    with pytest.raises(BookingError) as err:
        service.create(linked_student, req(data["room"], "11:00", "12:00"))
    assert err.value.code == codes.BOOKING_CONFLICT


def test_a_room_booking_blocks_an_overlapping_event_place(service, conn, clock, data,
                                                          linked_student):
    service.create(linked_student, req(data["room"], "11:00", "12:00"))
    event = service.create(data["staff"], req(data["lab"], "10:00", "12:00",
                                              booking_type="staff_event", event_capacity=5,
                                              event_title="Workshop"))
    with pytest.raises(BookingError) as err:
        EventService(conn, clock).register(event, linked_student)
    assert err.value.code == codes.BOOKING_CONFLICT


def test_rooms_cross_midnight_only_where_open_overnight(service, data):
    overnight = BookingRequest(data["room"], THURSDAY, "22:00", "02:00", "Other",
                               end_date="2026-11-20")
    assert codes.OUTSIDE_OPENING_HOURS in codes_for(service, data["alice"], overnight,
                                                    enforce_policy=False)
    two_nights = BookingRequest(data["room"], THURSDAY, "22:00", "02:00", "Other",
                                end_date="2026-11-21")
    assert codes.INVALID_TIME_RANGE in codes_for(service, data["alice"], two_nights,
                                                 enforce_policy=False)
