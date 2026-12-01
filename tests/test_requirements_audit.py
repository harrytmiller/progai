"""Independent checks written against the requirements document, one or more
per requirement, so a regression in any of them is caught by name."""

import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from booking_system.db import Status, connect
from booking_system.repositories import (
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingRequest, BookingService
from booking_system.services.booking import BookingError
from booking_system.services.events import EventService

from .conftest import PW_HASH, STRONG, THURSDAY, code_from_email, set_active


def req(rid, day=THURSDAY, start="10:00", end="11:00", reason="Individual study", **kw):
    return BookingRequest(rid, day, start, end, reason, **kw)


def lab_req(rid, **kw):
    return req(rid, reason="Coursework or assignment", **kw)


def linked(conn, number, email):
    return UserRepository(conn).create(number, "X Y", email, PW_HASH, student_number=number,
                                       verified_at="2026-11-01T00:00:00Z")


def count_bookings(conn):
    return conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]


# --------------------------------------------- who may book what (any path)
def test_student_cannot_book_lab(service, data):
    with pytest.raises(BookingError):
        service.create(data["alice"], lab_req(data["lab"]))


def test_staff_cannot_book_study_room(service, data):
    with pytest.raises(BookingError):
        service.create(data["staff"], req(data["room"]), role="staff")


def test_admins_book_only_what_staff_book(service, data):
    with pytest.raises(BookingError):                      # study rooms are for students
        service.create(data["admin"], lab_req(data["room"]))
    assert service.create(data["admin"], lab_req(data["lab"]), role="staff")
    gpu = service.create(data["admin"], lab_req(data["gpu"], start="14:00", end="15:00"))
    assert service.bookings.get(gpu)["booker_role"] == "staff"


def test_staff_book_labs_privately_or_as_events(service, data):
    a = service.create(data["staff"], lab_req(data["lab"]), role="staff")
    b = service.create(data["staff"], lab_req(data["lab"], start="12:00", end="13:00",
                                              booking_type="staff_event", event_capacity=2,
                                              event_title="Workshop"), role="staff")
    assert service.bookings.get(a)["booking_type"] == "staff_private"
    assert service.bookings.get(b)["booking_type"] == "staff_event"


def test_reschedule_cannot_move_a_student_into_a_lab(service, data):
    bid = service.create(data["alice"], req(data["room"]))
    with pytest.raises(BookingError):
        service.reschedule(bid, lab_req(data["lab"]), enforce_policy=True, role="student")
    assert service.bookings.get(bid)["resource_id"] == data["room"]


def test_admin_edit_cannot_move_a_student_into_a_lab(service, data):
    bid = service.create(data["alice"], req(data["room"]))
    with pytest.raises(BookingError):
        service.admin_update(bid, lab_req(data["lab"]), Status.CONFIRMED, data["admin"])
    assert service.bookings.get(bid)["resource_id"] == data["room"]


# ------------------------------------------- status is always true everywhere
def test_failed_admin_update_leaves_the_status(service, data):
    a = service.create(data["alice"], req(data["room"]))
    service.create(data["bob"], req(data["room"], start="12:00", end="13:00"))
    with pytest.raises(BookingError):
        service.admin_update(a, req(data["room"], start="12:00", end="13:00"),
                             Status.CANCELLED, data["admin"])
    b = service.bookings.get(a)
    assert b["status_id"] == Status.CONFIRMED and b["start_time"] == "10:00"


def test_past_bookings_are_locked_for_students(service, data, clock):
    bid = service.create(data["alice"], req(data["room"]))
    clock.now = datetime.combine(THURSDAY, datetime.min.time()) + timedelta(hours=12)
    with pytest.raises(BookingError):
        service.cancel(bid, data["alice"])
    with pytest.raises(BookingError):
        service.reschedule(bid, req(data["room"], day=THURSDAY + timedelta(days=1)),
                           enforce_policy=True, role="student")


def test_a_booking_in_progress_cannot_be_moved(service, data, clock):
    bid = service.create(data["alice"], req(data["room"]))
    clock.now = datetime.combine(THURSDAY, datetime.min.time()) + timedelta(hours=10, minutes=30)
    with pytest.raises(BookingError):
        service.reschedule(bid, req(data["room"], day=THURSDAY + timedelta(days=1)),
                           enforce_policy=True, role="student")


# ------------------------------------------------------ no double bookings
def test_a_person_cannot_hold_two_rooms_at_once(service, data):
    service.create(data["alice"], req(data["room"]))
    with pytest.raises(BookingError):
        service.create(data["alice"], req(data["room2"]))


def test_simultaneous_bookings_one_wins(db_path, data, clock):
    results = []
    barrier = threading.Barrier(8)

    def worker(uid):
        c = connect(db_path)
        s = BookingService(c, clock=clock)
        barrier.wait()
        try:
            s.create(uid, req(data["room"]))
            results.append("ok")
        except BookingError:
            results.append("refused")
        except sqlite3.OperationalError as e:
            results.append(f"locked:{e}")
        finally:
            c.close()

    uids = [data["alice"], data["bob"], data["carol"]] * 3
    threads = [threading.Thread(target=worker, args=(u,)) for u in uids[:8]]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1, results
    assert all(r in ("ok", "refused") for r in results), results


# ------------------------------------------------------------------ devices
@pytest.fixture
def devices(conn, data):
    res = ResourceRepository(conn)
    types = {t["name"]: t for t in res.types()}
    return {"laptop1": res.create("Laptop 01", types["Computer"]["type_id"], "IT", capacity=1,
                                  device_number=1),
            "cam1": res.create("Camera 01", types["Camera"]["type_id"], "Desk", capacity=1,
                               device_number=1)}


def test_both_roles_borrow_devices_and_computers_are_requests(service, data, devices):
    a = service.create(data["alice"], req(devices["laptop1"], reason="Coursework or assignment"))
    assert service.bookings.get(a)["status_id"] == Status.PENDING_APPROVAL
    service.create(data["staff"], req(devices["cam1"], reason="Coursework or assignment"),
                   role="staff")


def test_overlapping_computer_requests_are_refused(service, data, devices):
    service.create(data["alice"], req(devices["laptop1"], reason="Coursework or assignment"))
    with pytest.raises(BookingError):
        service.create(data["bob"], req(devices["laptop1"], start="10:30", end="11:30",
                                        reason="Coursework or assignment"))


# ------------------------------------------------------------------- events
def test_event_limits_and_no_duplicate_sign_ups(service, conn, data, clock):
    ev = service.create(data["staff"], lab_req(data["lab"], booking_type="staff_event",
                                               event_capacity=1, event_title="T"), role="staff")
    events = EventService(conn, clock)
    u1, u2 = linked(conn, "3456789", "new@uni.ac.uk"), linked(conn, "7654321", "gina@uni.ac.uk")
    events.register(ev, u1)
    with pytest.raises(BookingError):
        events.register(ev, u1)       # duplicate
    with pytest.raises(BookingError):
        events.register(ev, u2)       # full
    assert service.attendees.confirmed_count(ev) == 1


def test_staff_cannot_sign_up_to_events(service, conn, data, clock):
    ev = service.create(data["staff"], lab_req(data["lab"], booking_type="staff_event",
                                               event_capacity=5, event_title="T"), role="staff")
    with pytest.raises(BookingError):
        EventService(conn, clock).register(ev, data["staff"])


def test_an_event_place_cannot_clash_with_a_room(service, conn, data, clock):
    ev = service.create(data["staff"], lab_req(data["lab"], booking_type="staff_event",
                                               event_capacity=5, event_title="T"), role="staff")
    u = linked(conn, "3456789", "new@uni.ac.uk")
    service.create(u, req(data["room"]))
    with pytest.raises(BookingError):
        EventService(conn, clock).register(ev, u)


# ----------------------------------------------- guests and registration
def _guest(client, rid, role, gid, email, reason="Individual study"):
    return client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                                      "duration": "60", "attendees": "1", "resource_id": rid,
                                      "reason": reason, "guest_role": role, "guest_id": gid,
                                      "email": email, "privacy": "1"})


def _verify(client, conn, email):
    return client.post("/book/verify", data={"code": code_from_email(conn, email) or "000000"})


def test_a_guest_student_with_good_details_books(client, conn, data):
    _guest(client, data["room"], "student", "3456789", "new@uni.ac.uk")
    before = count_bookings(conn)
    _verify(client, conn, "new@uni.ac.uk")
    assert count_bookings(conn) == before + 1


@pytest.mark.parametrize("role,gid,email", [
    ("student", "3456789", "wrong@uni.ac.uk"),      # email doesn't match the record
    ("staff", "3456789", "new@uni.ac.uk"),          # a student claiming to be staff
    ("student", "0000000", "nobody@uni.ac.uk"),     # not on the records
])
def test_a_guest_with_bad_details_never_books(client, conn, data, role, gid, email):
    before = count_bookings(conn)
    _guest(client, data["room"], role, gid, email)
    _verify(client, conn, email)
    assert count_bookings(conn) == before


def test_a_guest_member_of_staff_cannot_book_a_study_room(client, conn, data):
    DirectoryRepository(conn).add("staff", "S900001", "st@uni.ac.uk", "Guest Staff", "WMG")
    before = count_bookings(conn)
    _guest(client, data["room"], "staff", "S900001", "st@uni.ac.uk")
    _verify(client, conn, "st@uni.ac.uk")
    assert count_bookings(conn) == before


def test_a_guest_then_registers_and_sees_the_guest_booking(client, conn, data):
    _guest(client, data["room"], "student", "3456789", "new@uni.ac.uk")
    _verify(client, conn, "new@uni.ac.uk")
    client.post("/register", data={"role": "student", "institutional_id": "3456789",
                                   "email": "new@uni.ac.uk", "password": STRONG,
                                   "confirm_password": STRONG, "privacy": "1"})
    client.post("/register/verify", data={"code": code_from_email(conn, "new@uni.ac.uk")})
    client.post("/login", data={"email": "new@uni.ac.uk", "password": STRONG})
    assert "Study Room 1" in client.get("/account/").get_data(as_text=True)


@pytest.mark.parametrize("role,iid,email", [
    ("student", "3456789", "wrong@uni.ac.uk"),
    ("staff", "3456789", "new@uni.ac.uk"),
    ("student", "0000000", "zzz@uni.ac.uk"),
])
def test_registration_with_bad_details_creates_nothing(client, conn, data, role, iid, email):
    n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    client.post("/register", data={"role": role, "institutional_id": iid, "email": email,
                                   "password": STRONG, "confirm_password": STRONG,
                                   "privacy": "1"})
    code = code_from_email(conn, email)
    if code:
        client.post("/register/verify", data={"code": code})
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == n


# --------------------------------------------- duplicates and access control
def test_a_double_submit_makes_one_booking(client, conn, data, login):
    login("alice@uni.ac.uk")
    form = {"date": THURSDAY.isoformat(), "start": "10:00", "duration": "60", "attendees": "1",
            "resource_id": data["room"], "reason": "Individual study",
            "form_token": "abcdefghijklmnopqrstuv"}
    before = count_bookings(conn)
    client.post("/book", data=form)
    client.post("/book", data=form)
    assert count_bookings(conn) == before + 1


def test_a_student_cannot_cancel_someone_elses_booking(client, service, data, login):
    bid = service.create(data["bob"], req(data["room"]))
    login("alice@uni.ac.uk")
    client.post(f"/book/{bid}/cancel")
    assert service.bookings.get(bid)["status_id"] == Status.CONFIRMED


def test_students_cannot_open_admin_pages(client, data, login):
    login("alice@uni.ac.uk")
    assert client.get("/admin/").status_code in (302, 403)


# ------------------------------------------------------- resource changes
def test_a_resource_in_use_cannot_be_changed(service, data, clock):
    service.create(data["alice"], req(data["room"]))
    clock.now = datetime.combine(THURSDAY, datetime.min.time()) + timedelta(hours=10, minutes=15)
    with pytest.raises(BookingError):
        set_active(service, data["room"], False, data["admin"], confirm=True)


def test_closing_a_resource_cancels_and_tells_future_bookers(service, conn, data):
    bid = service.create(data["alice"], req(data["room"]))
    set_active(service, data["room"], False, data["admin"], confirm=True)
    assert service.bookings.get(bid)["status_id"] == Status.CANCELLED
    assert conn.execute("SELECT COUNT(*) FROM notification_logs WHERE recipient_email ="
                        " 'alice@uni.ac.uk' AND booking_id = ?", (bid,)).fetchone()[0] >= 1
