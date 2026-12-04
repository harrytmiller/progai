"""Round 5: one owner for each permission rule, safe exports, account closure,
and the real-world risks - held and late devices, mail and scheduler outages,
overnight bookings, people whose university record changes, event clashes and
the single writer under an exam-week burst."""

import importlib.util
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from booking_system import codes, db
from booking_system.db import Status, transaction
from booking_system.permissions import can_record_attendance, role_can
from booking_system.repositories import (
    AvailabilityRepository,
    BookingRepository,
    DirectoryRepository,
    EmailRepository,
    ResourceRepository,
    UserRepository,
    VerificationCodeRepository,
)
from booking_system.security import CODE_LIFETIME
from booking_system.services import BookingError, BookingRequest
from booking_system.services.accounts import AccountService
from booking_system.services.events import EventService
from booking_system.services.housekeeping import Housekeeping
from booking_system.services.mail import deliver_pending
from booking_system.services.scheduler import run_scheduled_checks
from booking_system.timeutil import utc_stamp

from .conftest import THURSDAY, TODAY

FRIDAY = "2026-11-20"


def req(resource_id, day=THURSDAY, start="10:00", end="11:00", **kw):
    return BookingRequest(resource_id, day, start, end, kw.pop("reason", "Other"), **kw)


def book(client, resource_id, start, duration, day=THURSDAY):
    return client.post("/book", data={"date": day.isoformat(), "start": start,
                                      "duration": duration, "attendees": "1",
                                      "resource_id": resource_id, "reason": "Individual study"})


@pytest.fixture
def stu(conn, data):
    """A directory-linked student (no-shows land on institutional_students)."""
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "")
    return UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                       student_number="0000901", verified_at="x")


def no_shows(conn):
    return DirectoryRepository(conn).get("student", "0000901")["no_show_count"]


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Cam 7", data["types"]["Camera"])


# ------------------------------------------------------------ permissions
def test_attendance_is_one_rule_for_the_page_and_the_service(service, conn, clock, data):
    conn.execute("UPDATE resources SET department_id = ? WHERE resource_id = ?",
                 (data["cs"], data["room"]))                       # Sam Staff is WMG
    bid = service.create(data["alice"], req(data["room"]))
    booking, users = BookingRepository(conn).get(bid), UserRepository(conn)
    assert not can_record_attendance(users.get(data["staff"]), booking)
    assert not can_record_attendance(users.get(data["alice"]), booking)
    assert can_record_attendance(users.get(data["admin"]), booking)
    clock.now = datetime(2026, 11, 19, 10, 30)
    with pytest.raises(BookingError) as err:
        service.mark_attendance(bid, True, data["staff"])
    assert err.value.code == codes.PERMISSION_DENIED
    conn.execute("UPDATE resources SET department_id = ? WHERE resource_id = ?",
                 (data["wmg"], data["room"]))
    assert can_record_attendance(users.get(data["staff"]), BookingRepository(conn).get(bid))


def test_admin_is_not_a_role_anyone_can_hold():
    assert role_can("student", "book") and role_can("staff", "book")
    assert not role_can("admin", "book") and not role_can("admin", "manage_bookings")


def test_admins_book_as_staff_and_are_shown_where_to_book_for_others(client, login, data):
    login("admin@uni.ac.uk")
    page = client.get("/book?date=2026-11-19&start=10:00&duration=60").get_data(as_text=True)
    assert "staff limits apply" in page and "To book for someone else" in page
    assert "category=lab_classroom" in page and "category=study_room" not in page  # staff tabs


# ----------------------------------------------------------------- exports
def test_exports_are_streamed_and_formulas_neutralised(client, login, service, conn, data):
    conn.execute("UPDATE users SET full_name = '=HYPERLINK(1)' WHERE user_id = ?",
                 (data["alice"],))
    service.create(data["alice"], req(data["room"]))
    login("admin@uni.ac.uk")
    res = client.get("/admin/bookings/export.csv")
    assert res.status_code == 200 and res.is_streamed
    assert "'=HYPERLINK(1)" in res.get_data(as_text=True)


def test_an_export_over_the_cap_asks_for_a_narrower_range(client, login, service, data,
                                                           monkeypatch):
    from booking_system.web.admin import bookings as admin_bookings
    monkeypatch.setattr(admin_bookings, "EXPORT_MAX_ROWS", 1)
    service.create(data["alice"], req(data["room"]))
    service.create(data["bob"], req(data["room2"]))
    login("admin@uni.ac.uk")
    res = client.get("/admin/bookings/export.csv", follow_redirects=True)
    assert "would have 2 rows; the most in one file is 1" in res.get_data(as_text=True)


# ---------------------------------------------------------- account closure
def test_closing_an_account_cancels_only_what_is_still_to_come(service, conn, clock, data):
    finished = BookingRepository(conn).create(data["alice"], data["room"], TODAY.isoformat(),
                                              "07:00", "08:00", "Other")
    upcoming = service.create(data["alice"], req(data["room"]))
    AccountService(conn, clock).anonymise(data["alice"], data["admin"])
    repo = BookingRepository(conn)
    assert repo.get(upcoming)["status_id"] == Status.CANCELLED
    assert repo.get(finished)["status_id"] == Status.CONFIRMED     # history, untouched


# ------------------------------------------- a hold asked for after 48 hours
def test_a_hold_after_the_automatic_release_restores_the_booking(service, conn, clock, data,
                                                                camera, stu):
    bid = service.create(stu, req(camera))
    clock.now = datetime(2026, 11, 21, 10, 0)                      # 48 h: released
    Housekeeping(conn, clock).run()
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED
    assert no_shows(conn) == 1
    clock.now = datetime(2026, 11, 21, 10, 5)                      # the student phones in
    service.hold_device(bid, 2, "Student is ill", data["admin"])
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.CONFIRMED and booking["released_at"] is None
    assert booking["hold_until"] == "2026-11-23T10:05"
    assert no_shows(conn) == 0                                     # the release is undone


def test_a_release_is_not_undone_over_a_new_booking_or_after_a_week(service, conn, clock, data,
                                                                   camera, stu):
    bid = service.create(stu, req(camera))
    clock.now = datetime(2026, 11, 21, 10, 0)
    Housekeeping(conn, clock).run()
    with pytest.raises(BookingError):                              # not by a status edit
        service.set_status(bid, Status.CONFIRMED, data["admin"])
    service.create(data["bob"], req(camera, day=date(2026, 11, 23)))
    with pytest.raises(BookingError, match="Make a new booking instead") as err:
        service.hold_device(bid, 3, "ill", data["admin"])
    assert err.value.code == codes.BOOKING_CONFLICT
    clock.now = datetime(2026, 11, 28, 10, 1)                      # 7 days and a minute
    with pytest.raises(BookingError) as err:
        service.hold_device(bid, 1, "ill", data["admin"])
    assert err.value.code == codes.INVALID_STATUS_TRANSITION
    assert BookingRepository(conn).get(bid)["status_id"] == Status.RELEASED


# -------------------------------------------------------------- late return
def test_a_late_return_is_solved_by_moving_the_next_booking(client, login, service, conn,
                                                            clock, data, camera):
    spare = ResourceRepository(conn).create("Cam 8", data["types"]["Camera"])
    laptop = ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])
    loan = service.create(data["alice"], req(camera))
    nxt = service.create(data["bob"], req(camera, day=date(2026, 11, 20)))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(loan, data["staff"])
    clock.now = datetime(2026, 11, 20, 9, 0)                       # still not back
    units = service.devices.free_units_for(BookingRepository(conn).get(nxt))
    assert [u["resource_id"] for u in units] == [spare]
    with pytest.raises(BookingError):                              # not another type
        service.devices.move_to_unit(nxt, laptop, data["admin"])
    login("admin@uni.ac.uk")
    page = client.get("/admin/loans").get_data(as_text=True)
    assert "At risk" in page and "Move to this unit" in page and "Cam 8" in page
    client.post(f"/admin/loans/{nxt}/move-unit", data={"resource_id": spare})
    assert BookingRepository(conn).get(nxt)["resource_id"] == spare


# -------------------------------------------------- mail and scheduler outages
def test_a_code_sent_late_is_valid_for_its_full_lifetime(app, conn, clock):
    stamp = utc_stamp(clock())                   # codes are stored in UTC (v12)
    codes_repo = VerificationCodeRepository(conn)
    codes_repo.add("late@uni.ac.uk", "register", "x",
                   utc_stamp(clock() + timedelta(minutes=10)), stamp)
    EmailRepository(conn).queue("late@uni.ac.uk", "Your code", "123456", "register_code")
    clock.advance(minutes=40)                    # the mail relay was down; it has expired
    deliver_pending(conn, app.config)
    row = codes_repo.active("late@uni.ac.uk", "register", utc_stamp(clock()))
    assert row["expires_at"] == utc_stamp(clock() + CODE_LIFETIME)


def test_a_code_email_a_day_old_is_never_sent(app, conn):
    log_id = EmailRepository(conn).queue("old@uni.ac.uk", "Your code", "123456", "register_code")
    conn.execute("UPDATE notification_logs SET created_at ="
                 " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-25 hours')"
                 " WHERE log_id = ?", (log_id,))
    deliver_pending(conn, app.config)
    row = conn.execute("SELECT status, last_error FROM notification_logs WHERE log_id = ?",
                       (log_id,)).fetchone()
    assert row["status"] == "failed" and "too old" in row["last_error"]


def test_a_mail_outage_does_not_use_up_the_retries_in_seconds(app, client, conn,
                                                              monkeypatch):
    from booking_system.services import mail
    tried = []

    def relay_down(config, message):
        tried.append(message["To"])
        raise ConnectionRefusedError("relay unreachable")

    monkeypatch.setattr(mail, "_send_smtp", relay_down)
    app.config["MAIL_BACKEND"] = "smtp"
    app.config["DELIVER_EMAIL_AFTER_REQUEST"] = True
    repo = EmailRepository(conn)
    first = repo.queue("a@uni.ac.uk", "Your code", "123456", "register_code")
    repo.queue("b@uni.ac.uk", "Subject", "Body")

    def state():
        return tuple(conn.execute("SELECT status, attempts FROM notification_logs"
                                  " WHERE log_id = ?", (first,)).fetchone())

    for _ in range(6):                           # people keep using the site meanwhile
        client.get("/")
    assert state() == ("retry_pending", 1)       # tried once, then waits its turn
    assert tried[:2] == ["a@uni.ac.uk", "b@uni.ac.uk"] and len(tried) == 2  # one try per pass
    conn.execute("UPDATE notification_logs SET attempted_at ="
                 " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-6 minutes')"
                 " WHERE log_id = ?", (first,))
    client.get("/")
    assert state() == ("retry_pending", 2)       # the next try after 5 minutes


def test_people_waiting_for_a_code_are_told_when_email_is_slow(client, conn):
    from .conftest import STRONG
    form = {"role": "student", "institutional_id": "3456789", "email": "new@uni.ac.uk",
            "password": STRONG, "confirm_password": STRONG, "privacy": "1"}
    page = client.post("/register", data=form, follow_redirects=True).get_data(as_text=True)
    assert "Email is slower than usual" not in page
    log_id = EmailRepository(conn).queue("x@uni.ac.uk", "Subject", "Body")
    conn.execute("UPDATE notification_logs SET status = 'failed' WHERE log_id = ?", (log_id,))
    page = client.get("/register/verify").get_data(as_text=True)
    assert "Email is slower than usual" in page and "x@uni" not in page


def test_health_shows_late_checks_and_delayed_email_without_personal_data(client, conn,
                                                                          clock):
    assert client.get("/healthz").get_json()["scheduled_checks"]["late"]   # never run
    run_scheduled_checks(conn, clock)
    assert client.get("/healthz").get_json()["status"] == "ok"
    log_id = EmailRepository(conn).queue("x@uni.ac.uk", "Subject", "Body")
    conn.execute("UPDATE notification_logs SET created_at ="
                 " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-10 minutes')"
                 " WHERE log_id = ?", (log_id,))
    res = client.get("/healthz")
    assert res.get_json()["status"] == "degraded" and res.get_json()["email"]["waiting"] == 1
    assert "x@uni" not in res.get_data(as_text=True)


def test_admins_see_outages_and_can_retry_failed_email(client, login, conn):
    log_id = EmailRepository(conn).queue("x@uni.ac.uk", "Subject", "Body")
    conn.execute("UPDATE notification_logs SET status = 'failed', attempts = 5"
                 " WHERE log_id = ?", (log_id,))
    login("admin@uni.ac.uk")
    page = client.get("/admin/").get_data(as_text=True)
    assert "Scheduled checks are late" in page and "Email is delayed" in page
    client.post("/admin/outbox/retry")
    row = conn.execute("SELECT status FROM notification_logs WHERE log_id = ?",
                       (log_id,)).fetchone()
    assert row["status"] in ("retry_pending", "sent")              # sent after the request


# ------------------------------------------------------------------ overnight
@pytest.fixture
def night_rooms(conn, data):
    """Equipment open round the clock (its own opening hours). Study rooms, labs
    and classrooms never run past 20:00, so they can't be booked overnight."""
    resources, hours = ResourceRepository(conn), AvailabilityRepository(conn)
    kit = [resources.create(f"24-hour Workstation {i}", data["types"]["Specialist equipment"],
                            "Library", capacity=1) for i in (1, 2)]
    for item in kit:
        for dow in range(7):
            hours.set_resource_hours(item, dow, "00:00", "24:00", False)
    return kit


def test_rooms_are_never_booked_overnight_or_after_8pm(service, data):
    for start, end, end_date in (("20:00", "21:00", None), ("19:00", "21:00", None),
                                 ("23:00", "01:00", FRIDAY)):
        problems = service.check(data["alice"], req(data["room"], start=start, end=end,
                                                    end_date=end_date))
        assert codes.OUTSIDE_OPENING_HOURS in [p.code for p in problems], (start, end)


def test_equipment_open_round_the_clock_is_still_collected_in_office_hours(client, login,
                                                                           conn, night_rooms):
    # Specialist equipment is collected and returned at the office, 09:00-16:00, even
    # when it is open all night: a 23:00 collection is refused.
    login("alice@uni.ac.uk")
    page = client.post("/book", data={
        "date": "2026-11-19", "start": "23:00", "duration": "120", "attendees": "1",
        "resource_id": night_rooms[0], "reason": "Individual study"}, follow_redirects=True)
    assert "between 09:00 and 16:00" in page.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0


def test_an_overnight_booking_holds_the_room_and_the_person_after_midnight(service, data,
                                                                           night_rooms):
    # collected 15:00, returned 10:00 next morning (office hours at both ends); longer
    # than a student's limit, so booked as an admin would book it
    first, second = night_rooms
    service.create(data["alice"], req(first, start="15:00", end="10:00", end_date=FRIDAY),
                   enforce_policy=False)
    free = [r["resource_id"] for r in service.find_available(FRIDAY, "09:00", "09:30")]
    assert first not in free and second in free
    with pytest.raises(BookingError) as err:                       # the room, next morning
        service.create(data["bob"], req(first, day=date(2026, 11, 20), start="09:00",
                                        end="10:00"), enforce_policy=False)
    assert err.value.code == codes.BOOKING_CONFLICT
    with pytest.raises(BookingError) as err:                       # the person, next morning
        service.create(data["alice"], req(second, day=date(2026, 11, 20), start="09:00",
                                          end="09:30"), enforce_policy=False)
    assert err.value.code == codes.BOOKING_CONFLICT


# --------------------------------------------------- changed university records
def test_import_update_corrects_records_and_reports_clashes(app, conn, data, tmp_path):
    DirectoryRepository(conn).add("student", "0000777", "old@uni.ac.uk", "Old Name", "MSc AI")
    kim = UserRepository(conn).create("0000777", "Old Name", "old@uni.ac.uk", "",
                                      student_number="0000777", verified_at="x")
    csv_file = tmp_path / "students.csv"
    csv_file.write_text("institutional_id,email,full_name,course\n"
                        "0000777,kim.ng@uni.ac.uk,Kim Ng,MSc AI\n"
                        "1111111,new@uni.ac.uk,Alice Student,MSc AI\n",   # New Person's email
                        encoding="utf-8")
    result = app.test_cli_runner().invoke(args=["import-directory", str(csv_file),
                                                "--role", "student", "--update"])
    assert result.exit_code == 0 and "1 updated, 1 to check by hand" in result.output
    user = UserRepository(conn).get(kim)
    assert (user["email"], user["full_name"]) == ("kim.ng@uni.ac.uk", "Kim Ng")
    assert DirectoryRepository(conn).get("student", "1111111")["email"] == "alice@uni.ac.uk"


def test_a_student_who_becomes_staff_keeps_their_account(service, conn, clock, data):
    directory = DirectoryRepository(conn)
    directory.add("student", "0000777", "kim@uni.ac.uk", "Kim Ng", "MSc AI")
    directory.add("staff", "S12345", "k.ng@uni.ac.uk", "Kim Ng", "WMG")
    kim = UserRepository(conn).create("0000777", "Kim Ng", "kim@uni.ac.uk", "",
                                      student_number="0000777", verified_at="x")
    bid = service.create(kim, req(data["room"]))
    accounts = AccountService(conn, clock)
    accounts.move_to_record(kim, "staff", "s12345", data["admin"])
    user = UserRepository(conn).get(kim)
    assert (user["role"], user["staff_id"], user["student_number"], user["email"]) == (
        "staff", "S12345", None, "k.ng@uni.ac.uk")
    assert BookingRepository(conn).get(bid)["user_id"] == kim
    with pytest.raises(BookingError) as err:                       # already someone's
        accounts.move_to_record(data["bob"], "staff", "S12345", data["admin"])
    assert err.value.code == codes.ACCOUNT_ALREADY_EXISTS


# ------------------------------------------- an event place during a booking
@pytest.fixture
def signed_up(service, conn, clock, data, stu):
    event = service.create(data["staff"], req(data["lab"], start="10:00", end="12:00",
                                              booking_type="staff_event", event_capacity=5,
                                              event_title="Workshop"))
    EventService(conn, clock).register(event, stu)
    return stu


def test_an_event_place_blocks_a_reschedule_into_it(service, data, signed_up):
    bid = service.create(signed_up, req(data["room"], start="14:00", end="15:00"))
    with pytest.raises(BookingError) as err:
        service.reschedule(bid, req(data["room"], start="11:00", end="12:00"),
                           actor_id=signed_up)
    assert err.value.code == codes.BOOKING_CONFLICT


def test_an_event_place_blocks_a_booking_an_admin_makes_for_them(service, data, signed_up):
    with pytest.raises(BookingError) as err:
        service.create(signed_up, req(data["room"], start="11:00", end="12:00"),
                       actor_id=data["admin"])
    assert err.value.code == codes.BOOKING_CONFLICT


# ------------------------------------------------------- the single writer
def test_writers_queue_then_get_the_busy_answer(db_path, conn, monkeypatch):
    monkeypatch.setattr(db, "LOCK_WAIT_SECONDS", 0.2)
    holding, finish = threading.Event(), threading.Event()

    def long_writer():
        other = db.connect(db_path)
        with transaction(other):
            holding.set()
            finish.wait(5)
        other.close()

    thread = threading.Thread(target=long_writer)
    thread.start()
    assert holding.wait(5)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"), transaction(conn):
            pass
    finally:
        finish.set()
        thread.join()
    with transaction(conn):                                        # free again
        conn.execute("SELECT 1")


def test_the_exam_week_burst_gets_everyone_an_answer():
    path = Path(__file__).resolve().parent.parent / "scripts" / "load_test.py"
    spec = importlib.util.spec_from_file_location("load_test", path)
    load_test = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(load_test)
    result = load_test.run(students=60, workers=12, rooms=4, slots=2)
    assert result["error"] == 0 and result["booked"] + result["refused"] == 60
