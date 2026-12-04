"""Round 2: availability slots, study-room allowance and extra-appointment
requests, the no-show rule, hosting an event after booking a lab, 7-day device
loans with extension requests, the Requests page, role-aware booking pages and
the version 7 database (no stored copies of derivable values)."""

import json
import shutil
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from booking_system import codes
from booking_system.db import SCHEMA_VERSION, Status, connect, init_db
from booking_system.repositories import (
    AttendeeRepository,
    AvailabilityRepository,
    BookingRepository,
    DirectoryRepository,
    ExtensionRepository,
    ResourceRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest
from booking_system.services.events import EventService
from booking_system.services.housekeeping import Housekeeping

from .conftest import PASSWORD, PW_HASH, THURSDAY, TODAY, code_from_email

FIXTURES = Path(__file__).parent / "fixtures"
WEDNESDAY, FRIDAY, SATURDAY = TODAY, date(2026, 11, 20), date(2026, 11, 21)


def req(rid, day=THURSDAY, start="10:00", end="11:00", reason="Individual study", **kw):
    return BookingRequest(rid, day, start, end, reason, **kw)


def linked(conn, number, email, role="student", password=PW_HASH):
    """A directory record with an account linked to it."""
    DirectoryRepository(conn).add(role, number, email, f"Person {number}",
                                  "MSc AI" if role == "student" else "WMG")
    return UserRepository(conn).create(
        number, f"Person {number}", email, password, role=role,
        student_number=number if role == "student" else None,
        staff_id=number if role == "staff" else None, verified_at="2026-11-01T00:00:00")


@pytest.fixture
def stu(conn, data):
    return linked(conn, "0000801", "ria@uni.ac.uk")


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Camera 01", data["types"]["Camera"],
                                           device_number=1)


def emails(conn, kind):
    return conn.execute("SELECT COUNT(*) FROM notification_logs WHERE notification_type = ?",
                        (kind,)).fetchone()[0]


def status(conn, bid):
    return BookingRepository(conn).get(bid)["status_id"]


def hourly_slots(conn, rid, days=range(7), first=9, last=17):
    """What an admin sets: these one-hour slots, instead of any the room had."""
    repo = AvailabilityRepository(conn)
    repo.clear_slots(rid)
    for dow in days:
        for hour in range(first, last):
            repo.add_slot(rid, dow, f"{hour:02d}:00", f"{hour + 1:02d}:00")


# =================================================================== database
def test_v7_stores_no_derivable_copies(conn):
    columns = {t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
               for t in ("bookings", "event_attendees", "institutional_students",
                         "institutional_staff")}
    assert not {"days_late", "expected_return_at", "guest_name", "guest_email",
                "guest_institutional_id"} & columns["bookings"]
    assert not {"student_email", "student_name"} & columns["event_attendees"]
    assert "no_show_count" not in columns["institutional_students"]
    assert "department" not in columns["institutional_staff"]
    assert "department_id" in columns["institutional_staff"]
    views = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")}
    assert {"student_records", "staff_records"} <= views


def test_v6_upgrade_keeps_every_row_and_moves_the_copies(tmp_path):
    path = tmp_path / "v6.db"
    shutil.copy(FIXTURES / "seeded_v6.db", path)
    c = connect(str(path))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 6
    tables = ("users", "bookings", "event_attendees", "no_show_events", "no_show_appeals",
              "audit_logs", "notification_logs", "resources", "institutional_students",
              "institutional_staff")
    before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    guests = c.execute("SELECT COUNT(*) FROM bookings WHERE guest_email IS NOT NULL"
                       ).fetchone()[0]
    stored = dict(c.execute("SELECT student_number, no_show_count FROM institutional_students"))
    staff_dept = dict(c.execute("SELECT staff_id, department FROM institutional_staff"))
    restricted = c.execute("SELECT COUNT(*) FROM institutional_students WHERE is_restricted = 1"
                           ).fetchone()[0]
    late = dict(c.execute("SELECT booking_id, days_late FROM bookings WHERE status_id = 7"))
    init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables} == before
    assert c.execute("SELECT COUNT(*) FROM migration_quarantine").fetchone()[0] == 0
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("SELECT COUNT(*) FROM bookings WHERE booked_as_guest = 1"
                     ).fetchone()[0] == guests > 0
    # counted, not stored, and the same numbers as before
    assert dict(c.execute("SELECT student_number, no_show_count FROM student_records")) == stored
    assert dict(c.execute("SELECT staff_id, department FROM staff_records")) == staff_dept
    assert c.execute("SELECT COUNT(*) FROM institutional_students WHERE is_restricted = 1"
                     ).fetchone()[0] == restricted
    assert c.execute("SELECT COUNT(*) FROM institutional_students WHERE restricted_by"
                     " = 'three_strike'").fetchone()[0] == 0
    for bid, days in late.items():
        assert BookingRepository(c).get(bid)["days_late"] == days
    settings = SettingsRepository(c)
    assert settings.get_int("max_loan_days") == 7 and settings.get("max_no_shows") is None
    assert Path(f"{path}.bak-v6").exists()
    c.close()


def test_slots_cannot_overlap_or_leave_8_to_8_in_the_database(conn, data):
    repo = AvailabilityRepository(conn)
    repo.clear_slots(data["room"])
    repo.add_slot(data["room"], 3, "10:00", "11:00")
    with pytest.raises(sqlite3.IntegrityError, match="slot_overlap"):
        repo.add_slot(data["room"], 3, "10:30", "11:30")
    with pytest.raises(sqlite3.IntegrityError):
        repo.add_slot(data["room"], 3, "12:00", "11:00")
    for start, end in (("07:00", "08:00"), ("19:30", "20:30"), ("20:00", "21:00")):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):   # rooms: 08:00-20:00
            repo.add_slot(data["room"], 4, start, end)
    repo.add_slot(data["room"], 4, "08:00", "09:00")
    repo.add_slot(data["room"], 4, "19:00", "20:00")


def test_extension_rows_follow_their_kind(conn, data, camera):
    bid = BookingRepository(conn).create(data["alice"], camera, "2026-11-19", "10:00", "11:00",
                                         "Other")
    repo = ExtensionRepository(conn)
    with pytest.raises(sqlite3.IntegrityError):           # open-ended needs its end condition
        repo.add(bid, data["alice"], "open_ended", None, None, "Long enough reason",
                 "2026-11-19T11:00")
    with pytest.raises(sqlite3.IntegrityError):           # a new time needs the time
        repo.add(bid, data["alice"], "until", None, None, "Long enough reason",
                 "2026-11-19T11:00")
    repo.add(bid, data["alice"], "until", "2026-11-22T11:00", None, "Long enough reason",
             "2026-11-19T11:00")
    with pytest.raises(sqlite3.IntegrityError):           # one pending request per loan
        repo.add(bid, data["alice"], "until", "2026-11-23T11:00", None, "Long enough reason",
                 "2026-11-19T11:00")


# ========================================================= availability slots
def test_a_booking_is_one_slot_or_back_to_back_slots(service, conn, data, stu):
    hourly_slots(conn, data["room"], days=[THURSDAY.weekday()])
    assert service.check(stu, req(data["room"], start="10:00", end="11:00")) == []
    assert service.check(stu, req(data["room"], start="10:00", end="12:00")) == []
    for start, end in (("10:30", "11:30"), ("10:00", "10:30"), ("16:00", "18:00")):
        problems = service.check(stu, req(data["room"], start=start, end=end))
        assert codes.OUTSIDE_OPENING_HOURS in [p.code for p in problems], (start, end)
    friday = service.check(stu, req(data["room"], day=FRIDAY))          # no slots that day
    assert any("not available on Fridays" in p for p in friday)
    AvailabilityRepository(conn).clear_slots(data["room2"])             # no slots at all
    assert any("no availability set yet" in p for p in service.check(
        stu, req(data["room2"], start="10:00", end="11:00")))


def test_slots_with_a_gap_are_not_back_to_back(service, conn, data):
    repo = AvailabilityRepository(conn)
    repo.clear_slots(data["lab"])
    repo.add_slot(data["lab"], 3, "09:00", "11:00")
    repo.add_slot(data["lab"], 3, "11:15", "13:15")
    assert service.check(data["staff"], req(data["lab"], start="09:00", end="11:00",
                                            reason="Teaching or workshop"), role="staff") == []
    assert service.check(data["staff"], req(data["lab"], start="09:00", end="13:15",
                                            reason="Teaching or workshop"), role="staff")


def test_admin_sets_slots_and_sees_what_they_break_first(client, login, service, conn, data):
    bid = service.create(data["alice"], req(data["room"], start="10:30", end="11:30"))
    login("admin@uni.ac.uk")
    form = {"days": ["3"], "start": "09:00", "end": "17:00", "length": "60", "gap": "0",
            "mode": "generate"}
    before = [tuple(s) for s in AvailabilityRepository(conn).slots(data["room"], 3)]
    page = client.post(f"/admin/resources/{data['room']}/slots", data=form)
    assert page.status_code == 200 and f"#{bid}" in page.get_data(as_text=True)   # preview
    assert [tuple(s) for s in AvailabilityRepository(conn).slots(data["room"], 3)] == before
    client.post(f"/admin/resources/{data['room']}/slots", data={**form, "confirm": "1"})
    assert len(AvailabilityRepository(conn).slots(data["room"], 3)) == 8
    assert status(conn, bid) == Status.CANCELLED
    assert emails(conn, "resource_closure") == 1
    html = client.get(f"/admin/resources/{data['room']}").get_data(as_text=True)
    assert "Availability slots" in html and "09:00–10:00" in html


def test_admin_adds_and_removes_single_slots(client, login, conn, data):
    AvailabilityRepository(conn).clear_slots(data["lab"])
    login("admin@uni.ac.uk")
    client.post(f"/admin/resources/{data['lab']}/slots",
                data={"days": ["0", "2"], "start": "14:00", "end": "16:00", "mode": "single"})
    slots = AvailabilityRepository(conn).slots(data["lab"])
    assert [(s["day_of_week"], s["start_time"]) for s in slots] == [(0, "14:00"), (2, "14:00")]
    res = client.post(f"/admin/resources/{data['lab']}/slots",
                      data={"days": ["0"], "start": "15:00", "end": "16:00", "mode": "single"},
                      follow_redirects=True)
    assert "overlaps a slot" in res.get_data(as_text=True)
    client.post(f"/admin/resources/{data['lab']}/slots/{slots[0]['slot_id']}/delete")
    assert len(AvailabilityRepository(conn).slots(data["lab"])) == 1


def test_devices_have_no_slots(client, login, conn, data, camera):
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/resources/{camera}/slots",
                      data={"days": ["0"], "start": "09:00", "end": "10:00", "mode": "single"},
                      follow_redirects=True)
    assert "Only labs, classrooms and study rooms" in res.get_data(as_text=True)


def test_the_search_offers_slot_starts_only(client, login, conn, data):
    hourly_slots(conn, data["room"], first=9, last=12)
    hourly_slots(conn, data["room2"], first=13, last=15)
    login("alice@uni.ac.uk")
    html = client.get(f"/book?date={THURSDAY}&category=study_room").get_data(as_text=True)
    assert 'value="09:00"' in html and 'value="13:00"' in html
    assert 'value="09:30"' not in html and 'value="16:00"' not in html


# =================================================== study-room allowance
def test_study_rooms_are_one_or_two_hours(service, data, stu):
    for start, end in (("10:00", "10:30"), ("10:00", "11:30"), ("10:00", "13:00")):
        assert codes.POLICY_LIMIT in [p.code for p in service.check(
            stu, req(data["room"], start=start, end=end))], (start, end)
    assert service.check(stu, req(data["room"], start="10:00", end="12:00")) == []


def test_two_hours_a_day_back_to_back_then_a_request(service, conn, data, stu):
    service.create(stu, req(data["room"], start="10:00", end="11:00"))
    service.create(stu, req(data["room2"], start="11:00", end="12:00"))     # back to back
    with pytest.raises(BookingError) as err:
        service.create(stu, req(data["room"], start="14:00", end="15:00"))
    assert err.value.code == codes.STUDY_ROOM_ALLOWANCE
    assert "ask for an extra appointment" in str(err.value)
    bid = service.create(stu, req(data["room"], start="14:00", end="15:00"),
                         request_note="Exam tomorrow, need to revise")
    assert status(conn, bid) == Status.PENDING_APPROVAL
    assert emails(conn, "request_received") == 1


def test_seven_hours_a_week(service, data, stu):
    for day in (WEDNESDAY, THURSDAY, FRIDAY):
        service.create(stu, req(data["room"], day=day, start="13:00", end="15:00"))
    with pytest.raises(BookingError) as err:                          # 6 h + 2 h > 7 h
        service.create(stu, req(data["room"], day=SATURDAY, start="13:00", end="15:00"))
    assert err.value.code == codes.STUDY_ROOM_ALLOWANCE and "a week" in str(err.value)
    assert service.create(stu, req(data["room"], day=SATURDAY, start="13:00", end="14:00"))
    next_week = SATURDAY + timedelta(days=2)
    assert service.create(stu, req(data["room"], day=next_week, start="13:00", end="15:00"))


def test_cancelled_time_frees_the_allowance(service, data, stu):
    bid = service.create(stu, req(data["room"], start="10:00", end="12:00"))
    service.cancel(bid, stu)
    assert service.create(stu, req(data["room"], start="13:00", end="15:00"))


def test_admins_booking_for_someone_skip_the_allowance(service, data, stu):
    service.create(stu, req(data["room"], start="10:00", end="12:00"))
    assert service.create(stu, req(data["room2"], start="13:00", end="15:00"),
                          enforce_policy=False, actor_id=data["admin"])


def test_admin_approves_or_declines_extra_appointments(service, conn, data, stu):
    service.create(stu, req(data["room"], start="10:00", end="12:00"))
    first = service.create(stu, req(data["room"], start="13:00", end="14:00"),
                           request_note="Group deadline on Friday")
    second = service.create(stu, req(data["room2"], start="15:00", end="16:00"),
                            request_note="Group deadline on Friday")
    service.approve(first, data["admin"])
    service.reject(second, data["admin"], "Try the library cafe")
    assert (status(conn, first), status(conn, second)) == (Status.CONFIRMED, Status.REJECTED)
    assert service.create(data["bob"], req(data["room2"], start="15:00", end="16:00"))


def test_only_study_rooms_and_devices_can_be_requested_beyond_an_allowance(service, data,
                                                                           camera, stu):
    with pytest.raises(BookingError, match="Only study-room appointments and devices"):
        service.create(stu, req(data["gpu"]), request_note="I need it for longer please")
    with pytest.raises(BookingError, match="why you need"):
        service.create(stu, req(data["room"]), request_note="short")
    # within the allowance after all: simply booked, not a request
    bid = service.create(stu, req(camera), request_note="I need it for my project please")
    booking = BookingRepository(service.conn).get(bid)
    assert booking["status_id"] == Status.CONFIRMED and booking["request_note"] is None


def test_the_booking_page_offers_a_request_when_over(client, conn, data, stu):
    client.post("/login", data={"email": "ria@uni.ac.uk", "password": PASSWORD})
    form = {"date": THURSDAY.isoformat(), "start": "10:00", "duration": "120",
            "attendees": "1", "resource_id": data["room"], "reason": "Individual study"}
    client.post("/book", data=form)
    res = client.post("/book", data={**form, "start": "14:00", "duration": "60"})
    assert "request_extra=" in res.headers["Location"]
    page = client.get(res.headers["Location"]).get_data(as_text=True)
    assert "Ask for an extra study-room appointment" in page
    client.post("/book", data={**form, "start": "14:00", "duration": "60",
                               "request_extra": "1", "request_note": "Exam revision, please"})
    pending = [b for b in BookingRepository(conn).for_user(stu)
               if b["status_id"] == Status.PENDING_APPROVAL]
    assert len(pending) == 1 and pending[0]["request_note"] == "Exam revision, please"


def test_the_booking_page_shows_the_allowance(client, conn, data, stu, service):
    service.create(stu, req(data["room"], start="10:00", end="11:00"))
    client.post("/login", data={"email": "ria@uni.ac.uk", "password": PASSWORD})
    html = client.get(f"/book?date={THURSDAY}&category=study_room").get_data(as_text=True)
    assert "1h of 2h" in html and "of 7h" in html
    durations = html.split('name="duration"')[1].split("</select>")[0]
    assert 'value="60"' in durations and 'value="120"' in durations
    assert 'value="90"' not in durations and 'value="180"' not in durations


# ====================================================== hosting an event later
def test_staff_turn_a_private_lab_booking_into_an_event(service, conn, clock, data, stu):
    bid = service.create(data["staff"], req(data["lab"], reason="Teaching or workshop"),
                         role="staff")
    assert BookingRepository(conn).get(bid)["booking_type"] == "staff_private"
    with pytest.raises(BookingError) as err:
        service.host_event(bid, data["staff"], 31, "Python 101")          # lab holds 30
    assert err.value.code == codes.CAPACITY_EXCEEDED
    with pytest.raises(BookingError) as err:
        service.host_event(bid, data["alice"], 10, "Python 101")          # not theirs
    assert err.value.code == codes.PERMISSION_DENIED
    service.host_event(bid, data["staff"], 2, "Python 101", "Bring a laptop")
    event = BookingRepository(conn).get(bid)
    assert (event["booking_type"], event["event_capacity"], event["event_title"]) == \
        ("staff_event", 2, "Python 101")
    EventService(conn, clock).register(bid, stu)
    assert service.attendees.confirmed_count(bid) == 1


def test_event_places_stay_below_the_room_capacity_as_the_host_is_there(service, conn,
                                                                        data):
    """Lab 1 holds 30: an event there has at most 29 places, booked directly or hosted
    later, so a full event fills the room exactly."""
    event = {"booking_type": "staff_event", "event_title": "Python 101",
             "reason": "Teaching or workshop"}
    with pytest.raises(BookingError, match="at most 29 places") as err:
        service.create(data["staff"], req(data["lab"], event_capacity=30, **event),
                       role="staff")
    assert err.value.code == codes.CAPACITY_EXCEEDED
    full = service.create(data["staff"], req(data["lab"], event_capacity=29, **event),
                          role="staff")
    assert BookingRepository(conn).get(full)["event_capacity"] == 29
    later = service.create(data["staff"], req(data["lab"], start="12:00", end="13:00",
                                              reason="Teaching or workshop"), role="staff")
    with pytest.raises(BookingError, match="the host is one of them"):
        service.host_event(later, data["staff"], 30, "Python 102")
    service.host_event(later, data["staff"], 29, "Python 102")
    assert BookingRepository(conn).get(later)["event_capacity"] == 29


def test_a_started_or_event_booking_cannot_be_hosted_again(service, clock, data):
    bid = service.create(data["staff"], req(data["lab"], reason="Teaching or workshop"),
                         role="staff")
    service.host_event(bid, data["staff"], 5, "First")
    with pytest.raises(BookingError):
        service.host_event(bid, data["staff"], 5, "Again")
    other = service.create(data["staff"], req(data["lab"], start="12:00", end="13:00",
                                              reason="Teaching or workshop"), role="staff")
    clock.now = datetime(2026, 11, 19, 12, 30)
    with pytest.raises(BookingError, match="already started"):
        service.host_event(other, data["staff"], 5, "Late")


def test_host_an_event_from_the_account_page(client, login, service, conn, data):
    bid = service.create(data["staff"], req(data["lab"], reason="Teaching or workshop"),
                         role="staff")
    login("staff@uni.ac.uk")
    assert "Host an event" in client.get("/account/").get_data(as_text=True)
    client.post(f"/account/bookings/{bid}/host-event",
                data={"event_title": "Git basics", "event_capacity": "12"})
    assert BookingRepository(conn).get(bid)["event_title"] == "Git basics"
    assert "Git basics" in client.get("/events").get_data(as_text=True)


# ================================================================= no-show rule
def test_a_suspension_cancels_upcoming_event_places(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], day=SATURDAY,
                                              reason="Teaching or workshop",
                                              booking_type="staff_event", event_capacity=5,
                                              event_title="Workshop"), role="staff")
    EventService(conn, clock).register(event, stu)
    for day in (WEDNESDAY, THURSDAY):
        bid = service.create(stu, req(data["room"], day=day, start="13:00", end="14:00"))
        clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
        service.record_no_show(service.bookings.get(bid))
    place = conn.execute("SELECT status FROM event_attendees WHERE booking_id = ?",
                         (event,)).fetchone()[0]
    assert place == "cancelled"
    assert DirectoryRepository(conn).get("student", "0000801")["restricted_until"] == \
        (THURSDAY + timedelta(days=14)).isoformat()


def test_a_suspended_guest_is_refused_too(service, conn, clock, data):
    """The suspension is on the university record, so booking as a guest doesn't
    get round it."""
    DirectoryRepository(conn).add("student", "0000802", "gus@uni.ac.uk", "Gus", "")
    DirectoryRepository(conn).set_restricted("student", "0000802", True, by="no_show_rule",
                                             until="2026-12-01")
    from booking_system.services.accounts import AccountService
    guest_id, _ = AccountService(conn, clock).guest_identity("student", "0000802",
                                                             "gus@uni.ac.uk")
    with pytest.raises(BookingError) as err:
        service.create(guest_id, req(data["room"]), guest=True)
    assert err.value.code == codes.BOOKER_RESTRICTED


# ============================================================== device loans
def test_device_loans_run_up_to_seven_days(service, conn, data, camera):
    week = req(camera, day=THURSDAY, start="10:00", end="16:00",
               end_date=THURSDAY + timedelta(days=7), reason="Other")
    bid = service.create(data["alice"], week)
    loan = BookingRepository(conn).get(bid)
    assert loan["expected_return_at"] == "2026-11-26T16:00" and loan["open_ended"] == 0
    too_long = req(camera, day=THURSDAY + timedelta(days=8), start="10:00", end="10:00",
                   end_date=THURSDAY + timedelta(days=16), reason="Other")
    assert codes.POLICY_LIMIT in [p.code for p in service.check(data["bob"], too_long)]


def test_devices_are_collected_and_returned_9_to_4_on_their_days(service, conn, data, camera):
    """Collected and returned between 09:00 and 16:00 (both ends included) on the
    device's collection days (this fixture camera has every day). Campus opening
    hours don't apply to devices; closures do."""
    def problems(day, start, end, end_date=None):
        return [p.code for p in service.check(data["alice"], req(
            camera, day=day, start=start, end=end, end_date=end_date, reason="Other"))]
    sunday = date(2026, 11, 22)
    assert problems(sunday, "09:00", "16:00") == []                     # any day, inclusive
    assert problems(THURSDAY, "10:00", "12:00", end_date=sunday) == []
    for start, end, end_date in (("08:30", "12:00", None), ("10:00", "16:30", None),
                                 ("16:30", "10:00", FRIDAY), ("10:00", "17:00", FRIDAY)):
        assert codes.OUTSIDE_OPENING_HOURS in problems(THURSDAY, start, end, end_date), \
            (start, end)
    AvailabilityRepository(conn).set_hours(6, "10:00", "17:00", True)   # campus hours: no effect
    assert problems(sunday, "10:00", "11:00") == []
    service.availability.add_closure(sunday.isoformat(), "Stocktake", camera)
    assert codes.OUTSIDE_OPENING_HOURS in problems(sunday, "10:00", "11:00")


def _collected_loan(service, clock, data, camera, user=None):
    bid = service.create(user or data["alice"], req(camera, start="10:00", end="16:00",
                                                    end_date=SATURDAY, reason="Other"))
    clock.now = datetime(2026, 11, 19, 9, 50)
    service.check_out(bid, data["staff"])
    clock.now = datetime(2026, 11, 19, 12, 0)
    return bid


def test_an_extension_to_a_new_time(service, conn, clock, data, camera):
    bid = _collected_loan(service, clock, data, camera)
    with pytest.raises(BookingError, match="after the current one"):
        service.request_extension(bid, data["alice"], "until", "Filming moved by a week.",
                                  until="2026-11-21T12:00")
    with pytest.raises(BookingError) as err:
        service.request_extension(bid, data["bob"], "until", "Filming moved by a week.",
                                  until="2026-11-24T16:00")
    assert err.value.code == codes.PERMISSION_DENIED
    ext = service.request_extension(bid, data["alice"], "until", "Filming moved by a week.",
                                    until="2026-11-24T16:00")
    with pytest.raises(BookingError, match="already have"):
        service.request_extension(bid, data["alice"], "open_ended", "And another one please",
                                  end_condition="never")
    assert BookingRepository(conn).get(bid)["expected_return_at"] == "2026-11-21T16:00"
    with pytest.raises(BookingError, match="Say why"):
        service.decide_extension(ext, data["admin"], False, "")
    service.decide_extension(ext, data["admin"], True)
    loan = BookingRepository(conn).get(bid)
    assert (loan["end_date"], loan["expected_return_at"]) == ("2026-11-24", "2026-11-24T16:00")
    assert ExtensionRepository(conn).get(ext)["status"] == "approved"
    assert {"extension_requested", "extension_approved"} <= {
        r[0] for r in conn.execute("SELECT notification_type FROM notification_logs")}


def test_an_extension_into_someone_elses_booking_is_refused(service, conn, clock, data,
                                                            camera):
    bid = _collected_loan(service, clock, data, camera)
    later = service.create(data["bob"], req(camera, day=date(2026, 11, 23), start="10:00",
                                            end="12:00", reason="Other"))
    ext = service.request_extension(bid, data["alice"], "until", "Filming moved by a week.",
                                    until="2026-11-24T16:00")
    with pytest.raises(BookingError) as err:
        service.decide_extension(ext, data["admin"], True)
    assert err.value.code == codes.BOOKING_CONFLICT and f"#{later}" in str(err.value)
    assert ExtensionRepository(conn).get(ext)["status"] == "pending"      # nothing changed
    assert BookingRepository(conn).get(bid)["end_date"] == "2026-11-21"


def test_an_open_ended_loan(service, conn, clock, data, camera):
    bid = _collected_loan(service, clock, data, camera)
    with pytest.raises(BookingError, match="what will end"):
        service.request_extension(bid, data["alice"], "open_ended", "Dissertation fieldwork.")
    ext = service.request_extension(bid, data["alice"], "open_ended",
                                    "Dissertation fieldwork all term.",
                                    end_condition="my dissertation is handed in")
    service.decide_extension(ext, data["admin"], True)
    loan = BookingRepository(conn).get(bid)
    assert loan["open_ended"] == 1 and loan["expected_return_at"] is None
    # nobody else can book the unit while it's out, and no "overdue" reminders
    assert service.check(data["bob"], req(camera, day=date(2026, 12, 10), reason="Other"))
    clock.now = datetime(2026, 12, 20, 9, 0)
    Housekeeping(conn, clock).run()
    assert emails(conn, "overdue_reminder") == 0
    service.return_device(bid, data["staff"])
    returned = BookingRepository(conn).get(bid)
    assert returned["status_id"] == Status.RETURNED and returned["days_late"] == 0
    assert returned["end_date"] == "2026-12-20"                       # the unit is free again
    assert service.check(data["bob"], req(camera, day=date(2026, 12, 22), reason="Other")) == []


def test_room_bookings_cannot_be_extended(service, data):
    bid = service.create(data["alice"], req(data["room"]))
    with pytest.raises(BookingError, match="device loan"):
        service.request_extension(bid, data["alice"], "until", "I want it longer please",
                                  until="2026-11-19T15:00")


def test_extensions_through_the_pages(client, login, service, conn, clock, data, camera):
    bid = _collected_loan(service, clock, data, camera)
    login("alice@uni.ac.uk")
    assert "Keep it longer" in client.get("/account/").get_data(as_text=True)
    client.post(f"/account/bookings/{bid}/extend",
                data={"kind": "until", "until_date": "2026-11-23", "until_time": "16:00",
                      "reason": "Our filming day was moved."})
    ext = ExtensionRepository(conn).pending_for(bid)
    assert ext is not None and ext["requested_until"] == "2026-11-23T16:00"
    client.post("/logout")
    login("admin@uni.ac.uk")
    page = client.get("/admin/requests").get_data(as_text=True)
    assert "Device loan extensions (1)" in page and "Our filming day was moved." in page
    decision_url = f"/admin/extensions/{ext['extension_id']}/decide"
    form = page.split(f'action="{decision_url}"', 1)[1].split("</form>", 1)[0]
    assert 'name="notes"' in form
    assert 'name="decision" value="approve" formnovalidate' in form
    note = "Agreed with the equipment desk."
    client.post(decision_url, data={"decision": "approve", "notes": note, "back": "/admin/requests"})
    assert BookingRepository(conn).get(bid)["end_date"] == "2026-11-23"
    assert ExtensionRepository(conn).get(ext["extension_id"])["admin_notes"] == note


# ============================================================== requests page
def test_the_requests_page_has_every_kind_of_request(client, login, service, conn, clock,
                                                     data, stu, camera):
    laptop = ResourceRepository(conn).create("Laptop 01", data["types"]["Computer"],
                                             device_number=1)
    service.create(data["bob"], req(laptop, reason="Other"))
    service.create(stu, req(data["room"], start="10:00", end="12:00"))
    service.create(stu, req(data["room2"], start="13:00", end="14:00"),
                   request_note="Revision before my viva")
    bid = _collected_loan(service, clock, data, camera)
    service.request_extension(bid, data["alice"], "open_ended", "Fieldwork for the project.",
                              end_condition="the project ends")
    login("admin@uni.ac.uk")
    html = client.get("/admin/requests").get_data(as_text=True)
    for text in ("Extra study-room appointments (1)", "Revision before my viva",
                 "2h 00m", "Computer requests (1)", "Device loan extensions (1)",
                 "Open-ended", "the project ends", "No-show appeals (0)"):
        assert text in html, text
    assert 'popovertarget="admin-request-summary"' in html
    assert 'aria-label="Show 3 pending requests and appeals">3</button>' in html
    assert "Pending requests and appeals (3)" in html
    assert "<dt>Booking requests</dt><dd>2</dd>" in html
    assert "<dt>Loan extensions</dt><dd>1</dd>" in html
    assert "<dt>No-show appeals</dt><dd>0</dd>" in html


def test_decisions_from_the_requests_page_come_back_to_it(client, login, service, data, stu):
    service.create(stu, req(data["room"], start="10:00", end="12:00"))
    bid = service.create(stu, req(data["room2"], start="13:00", end="14:00"),
                         request_note="Revision before my viva")
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/loans/{bid}/approve", data={"back": "/admin/requests"})
    assert res.headers["Location"].endswith("/admin/requests")
    res = client.post(f"/admin/loans/{bid}/approve", data={"back": "https://evil.example/"})
    assert res.headers["Location"].endswith("/admin/loans")           # never off-site


# =========================================================== booking page
def test_devices_are_chosen_by_type_then_numbered_unit_with_specs(client, login, conn, data):
    repo = ResourceRepository(conn)
    for n in (2, 1, 3):
        rid = repo.create(f"Camera {n:02d}", data["types"]["Camera"], device_number=n)
        conn.execute("UPDATE resources SET attributes = ? WHERE resource_id = ?",
                     (json.dumps({"Lens": f"{n}0 mm"}), rid))
    login("alice@uni.ac.uk")
    html = client.get(f"/book?category=physical_device&date={THURSDAY}").get_data(as_text=True)
    assert 'name="type_id" required' in html and 'name="return_date"' in html
    missing = client.get(f"/book?category=physical_device&date={THURSDAY}&start=10:00"
                         "&return_date=2026-11-21&return_time=16:00").get_data(as_text=True)
    assert "Choose the kind of device first" in missing
    html = client.get(f"/book?category=physical_device&date={THURSDAY}&start=10:00"
                      f"&type_id={data['types']['Camera']}&return_date=2026-11-21"
                      "&return_time=16:00").get_data(as_text=True)
    order = [html.index(f"Camera #{n}") for n in (1, 2, 3)]
    assert order == sorted(order) and "Lens: 10 mm" in html
    assert "Choose a unit (3 available)" in html


def test_a_multi_day_loan_is_booked_from_the_page(client, login, conn, data, camera):
    login("alice@uni.ac.uk")
    client.post("/book", data={"date": THURSDAY.isoformat(), "start": "10:00",
                               "return_date": "2026-11-25", "return_time": "16:00",
                               "resource_id": camera, "reason": "Other",
                               "category": "physical_device"})
    loan = BookingRepository(conn).for_user(data["alice"])[0]
    assert (loan["booking_date"], loan["end_date"], loan["end_time"]) == \
        ("2026-11-19", "2026-11-25", "16:00")


def test_labs_and_classrooms_say_which_they_are(client, login, service, conn, data):
    classroom = ResourceRepository(conn).create("Room C1", data["types"]["Classroom"],
                                                capacity=20)
    hourly_slots(conn, classroom)
    service.create(data["staff"], req(data["lab"], reason="Teaching or workshop"), role="staff")
    service.create(data["staff"], req(classroom, start="12:00", end="13:00",
                                      reason="Teaching or workshop"), role="staff")
    login("admin@uni.ac.uk")
    html = client.get("/admin/bookings").get_data(as_text=True)
    assert "Labs and Classrooms · Lab" in html and "Labs and Classrooms · Classroom" in html
    client.post("/logout")
    login("staff@uni.ac.uk")
    html = client.get(f"/book?date={THURSDAY}&start=14:00&duration=60").get_data(as_text=True)
    assert "Labs and Classrooms · Lab" in html


def test_registration_asks_for_a_staff_id_for_staff(client, data):
    assert "Student number" in client.get("/register").get_data(as_text=True)
    html = client.get("/register?as=staff").get_data(as_text=True)
    assert "<span data-id-label-text>Staff ID</span>" in html


def test_guest_staff_are_checked_against_the_staff_records(client, conn, data):
    DirectoryRepository(conn).add("staff", "S700001", "lee@uni.ac.uk", "Dr Lee", "WMG")
    form = {"date": THURSDAY.isoformat(), "start": "10:00", "duration": "60",
            "attendees": "1", "resource_id": data["lab"], "reason": "Teaching or workshop",
            "guest_role": "staff", "guest_id": "S700001", "email": "lee@uni.ac.uk",
            "privacy": "1", "as": "staff"}
    client.post("/book", data=form)
    client.post("/book/verify", data={"code": code_from_email(conn, "lee@uni.ac.uk")})
    booking = BookingRepository(conn).search()[0][0]
    assert (booking["booker_role"], booking["booked_as_guest"], booking["booking_type"]) == \
        ("staff", 1, "staff_private")


def test_an_open_ended_loan_shows_everywhere_without_its_placeholder_date(
        client, login, service, conn, clock, data, camera):
    bid = _collected_loan(service, clock, data, camera)
    ext = service.request_extension(bid, data["alice"], "open_ended", "Fieldwork all term.",
                                    end_condition="fieldwork ends")
    service.decide_extension(ext, data["admin"], True)
    loan = BookingRepository(conn).get(bid)
    from booking_system.calendar import ics_for
    from booking_system.services.booking import short_slot
    assert "open-ended" in short_slot(loan) and "9999" not in short_slot(loan)
    assert b"9999" not in ics_for(loan, "", datetime(2026, 11, 19, 12, 0))
    login("admin@uni.ac.uk")
    for url in ("/admin/loans", "/admin/analytics", "/admin/bookings",
                "/admin/analytics/export/peak_times.csv"):
        res = client.get(url)
        assert res.status_code == 200 and "9999" not in res.get_data(as_text=True), url
    # the edit form keeps the loan open-ended when other details are saved, and says so
    assert "means open-ended" in client.get(f"/admin/bookings/{bid}").get_data(as_text=True)
    assert "Open-ended" in client.get("/admin/loans").get_data(as_text=True)
    client.post("/logout")
    login("alice@uni.ac.uk")
    assert "open-ended" in client.get("/account/").get_data(as_text=True)


# ======================================================= schema version 8
def _generated(conn, table):
    """Columns of a table that are generated (hidden 2 or 3 in table_xinfo)."""
    return {r[1] for r in conn.execute(f"PRAGMA table_xinfo({table})") if r[6] in (2, 3)}


def test_v8_derives_every_role_and_id_pair(conn):
    assert {"university_id", "institutional_id"} <= _generated(conn, "users")
    assert {"role", "institutional_id"} <= _generated(conn, "no_show_events")
    assert {"applicant_role", "institutional_id"} <= _generated(conn, "no_show_appeals")
    stored = {t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
              for t in ("event_attendees", "no_show_appeals")}
    assert "user_id" not in stored["event_attendees"]          # the account comes from the record
    assert "applicant_email" not in stored["no_show_appeals"]  # the email is the record's


def test_a_no_show_can_only_point_at_a_real_record(conn, data):
    missed = BookingRepository(conn).create(data["alice"], data["room"], "2026-11-10", "10:00",
                                            "11:00", "Other", status_id=Status.NO_SHOW)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("INSERT INTO no_show_events (student_number, booking_id)"
                     " VALUES ('0999999', ?)", (missed,))
    with pytest.raises(sqlite3.IntegrityError):              # never both kinds of record
        conn.execute("INSERT INTO no_show_events (student_number, staff_id, booking_id)"
                     " VALUES ('1111111', 'S1', ?)", (missed,))


def test_v7_upgrade_keeps_every_row_and_every_identity(tmp_path):
    path = tmp_path / "v7.db"
    shutil.copy(FIXTURES / "seeded_v7.db", path)
    c = connect(str(path))
    assert c.execute("PRAGMA user_version").fetchone()[0] == 7
    tables = ("users", "bookings", "event_attendees", "no_show_events", "no_show_appeals",
              "loan_extensions", "resource_slots", "audit_logs", "notification_logs")
    before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    # v10: rooms are available 08:00-20:00 only; v7 slots outside that are kept aside
    outside = c.execute("SELECT COUNT(*) FROM resource_slots WHERE start_time < '08:00'"
                        " OR end_time > '20:00'").fetchone()[0]
    before["resource_slots"] -= outside
    ids = dict(c.execute("SELECT user_id, university_id FROM users"))
    counts = dict(c.execute("SELECT student_number, no_show_count FROM student_records"))
    identities = dict(c.execute("SELECT no_show_id, role || ':' || institutional_id"
                                " FROM no_show_events"))
    appeals = dict(c.execute("SELECT appeal_id, applicant_role || ':' || institutional_id"
                             " FROM no_show_appeals"))
    accounts = dict(c.execute("SELECT attendee_id, user_id FROM event_attendees"
                              " WHERE user_id IS NOT NULL"))
    init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables} == before
    assert dict(c.execute("SELECT table_name, COUNT(*) FROM migration_quarantine"
                          " GROUP BY table_name")) == ({"resource_slots": outside} if outside
                                                      else {})
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert dict(c.execute("SELECT user_id, university_id FROM users")) == ids
    assert dict(c.execute("SELECT student_number, no_show_count FROM student_records")) == counts
    assert dict(c.execute("SELECT no_show_id, role || ':' || institutional_id"
                          " FROM no_show_events")) == identities
    assert dict(c.execute("SELECT appeal_id, applicant_role || ':' || institutional_id"
                          " FROM no_show_appeals")) == appeals
    derived = {a["attendee_id"]: a["user_id"]
               for a in (AttendeeRepository(c).get_by_id(i) for i in accounts)}
    assert derived == accounts                       # the account worked out = the one stored
    assert Path(f"{path}.bak-v7").exists()
    c.close()


# ====================================================== loose ends closed
def test_an_undecided_study_room_request_is_declined_when_it_starts(service, conn, clock,
                                                                     data, stu):
    service.create(stu, req(data["room"], start="10:00", end="12:00"))
    bid = service.create(stu, req(data["room2"], start="13:00", end="14:00"),
                         request_note="Revision before my viva")
    clock.now = datetime(2026, 11, 19, 12, 59)
    Housekeeping(conn, clock).run()
    assert status(conn, bid) == Status.PENDING_APPROVAL              # not started yet
    clock.now = datetime(2026, 11, 19, 13, 1)
    Housekeeping(conn, clock).run()
    assert status(conn, bid) == Status.REJECTED                      # freed, no penalty
    assert conn.execute("SELECT COUNT(*) FROM no_show_events WHERE source_id = ?",
                        (bid,)).fetchone()[0] == 0
    assert emails(conn, "request_rejected") == 1


def test_a_returned_loan_withdraws_its_pending_extension(service, conn, clock, data, camera):
    bid = _collected_loan(service, clock, data, camera)
    ext = service.request_extension(bid, data["alice"], "until", "Filming moved by a week.",
                                    until="2026-11-24T16:00")
    service.return_device(bid, data["staff"])
    assert ExtensionRepository(conn).get(ext)["status"] == "withdrawn"
    with pytest.raises(BookingError, match="isn't waiting"):
        service.decide_extension(ext, data["admin"], True)


def test_moving_a_study_room_offers_only_allowed_lengths(client, conn, service, data, stu):
    bid = service.create(stu, req(data["room"], start="10:00", end="11:00"))
    client.post("/login", data={"email": "ria@uni.ac.uk", "password": PASSWORD})
    page = client.get(f"/account/bookings/{bid}/change").get_data(as_text=True)
    lengths = page.split('name="duration"')[1].split("</select>")[0]
    assert 'value="60"' in lengths and 'value="120"' in lengths
    assert 'value="30"' not in lengths and 'value="90"' not in lengths


def test_a_multi_day_loan_can_be_moved_from_the_account_page(client, login, service, conn,
                                                            data, camera):
    bid = service.create(data["alice"], req(camera, start="10:00", end="16:00",
                                            end_date=SATURDAY, reason="Other"))
    login("alice@uni.ac.uk")
    page = client.get(f"/account/bookings/{bid}/change").get_data(as_text=True)
    assert 'name="return_date"' in page and "min (current)" not in page
    client.post(f"/account/bookings/{bid}/change",
                data={"date": "2026-11-20", "start": "11:00", "return_date": "2026-11-24",
                      "return_time": "15:00"})
    loan = BookingRepository(conn).get(bid)
    assert (loan["booking_date"], loan["start_time"], loan["end_date"], loan["end_time"]) == \
        ("2026-11-20", "11:00", "2026-11-24", "15:00")
    res = client.post(f"/account/bookings/{bid}/change",           # past the 7-day limit
                      data={"date": "2026-11-20", "start": "11:00",
                            "return_date": "2026-11-30", "return_time": "15:00"},
                      follow_redirects=True)
    assert "within 7 days" in res.get_data(as_text=True)
    assert BookingRepository(conn).get(bid)["end_date"] == "2026-11-24"


def test_an_overnight_booking_keeps_its_real_length_when_moved(client, conn, service, data, stu):
    for dow in range(7):                       # equipment open round the clock (rooms never are)
        AvailabilityRepository(conn).set_resource_hours(data["gpu"], dow, "00:00", "24:00",
                                                        False)
    # collected 15:00, returned 10:00 next day: office hours at both ends (19 hours)
    bid = service.create(stu, req(data["gpu"], start="15:00", end="10:00",
                                  end_date=FRIDAY), enforce_policy=False)
    service.approve(bid, data["admin"])
    client.post("/login", data={"email": "ria@uni.ac.uk", "password": PASSWORD})
    page = client.get(f"/account/bookings/{bid}/change").get_data(as_text=True)
    lengths = page.split('name="duration"')[1].split("</select>")[0]
    assert '<option value="1140" selected>' in lengths and 'value="-' not in lengths
