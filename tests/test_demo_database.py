"""Functional tests against the demo database itself (seed.py): the dummy
university records of students and staff, the demo accounts and every demo
scenario. Each test works on its own copy, so they can't affect each other.

They prove, on the data people will see in a demo:
* the dummy records are consistent (every account matches its record);
* registration and guest booking accept exactly the right student / staff
  identities and refuse everything else;
* what each role may book, on the real resources;
* the demo accounts work as documented, and every page renders for them;
* every demo scenario can be completed by an admin from the Requests page.
"""

import shutil
from datetime import date, datetime

import pytest

import seed
from booking_system import create_app
from booking_system.db import POST_MIGRATION_CHECKS, Status, connect
from booking_system.permissions import is_admin
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingRequest, BookingService

from .conftest import BrowserLikeClient, code_from_email

SEED_DAY = date(2026, 11, 18)                 # a Wednesday
SEED_NOW = datetime(2026, 11, 18, 9, 0)
NEXT_WEEK = date(2026, 11, 24)                # a Tuesday


@pytest.fixture(scope="module")
def seeded_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("demo") / "demo.db"
    seed.seed(db_path=path, today=SEED_DAY)
    return path


@pytest.fixture
def demo(seeded_file, tmp_path):
    """A private copy of the demo database, with the app and a fixed clock."""
    path = tmp_path / "copy.db"
    shutil.copy(seeded_file, path)
    conn = connect(str(path))
    app = create_app({"DATABASE": str(path), "TESTING": True, "CSRF_ENABLED": False,
                      "CLOCK": lambda: SEED_NOW, "SECRET_KEY": "test",
                      "HOUSEKEEPING_ON_REQUEST": False, "DELIVER_EMAIL_AFTER_REQUEST": False})
    app.test_client_class = BrowserLikeClient
    yield {"conn": conn, "app": app, "service": BookingService(conn, clock=lambda: SEED_NOW)}
    conn.close()


def client_for(demo, email=None, password=None):
    client = demo["app"].test_client()
    if email:
        res = client.post("/login", data={"email": email, "password": password})
        assert res.status_code == 302, email
    return client


ADMIN = ("admin@uni.ac.uk", seed.ADMIN_PASSWORD)
STAFF = ("staff@uni.ac.uk", seed.STAFF_PASSWORD)
STUDENT = ("student@uni.ac.uk", seed.STUDENT_PASSWORD)


def rid(conn, name):
    return conn.execute("SELECT resource_id FROM resources WHERE name = ?", (name,)).fetchone()[0]


def user_id(conn, email):
    return conn.execute("SELECT user_id FROM users WHERE email = ?", (email,)).fetchone()[0]


def free_run(service, resource, day, slots_needed, who, role="student", skip=()):
    """The first run of back-to-back slots on that resource and day that the
    person could book (the demo history has booked plenty already)."""
    slots = service.availability.slots(resource, day.weekday())
    for i in range(len(slots) - slots_needed + 1):
        run = slots[i:i + slots_needed]
        if run[0]["start_time"] in skip:
            continue
        request = BookingRequest(resource, day, run[0]["start_time"], run[-1]["end_time"],
                                 "Coursework or assignment")
        if not service.check(who, request, role=role):
            return run[0]["start_time"], run[-1]["end_time"]
    raise AssertionError("no free run of slots")


# ===================================================== the dummy records
def test_the_demo_records_are_a_realistic_university(demo):
    conn = demo["conn"]
    students = conn.execute("SELECT COUNT(*) FROM institutional_students").fetchone()[0]
    staff = conn.execute("SELECT COUNT(*) FROM institutional_staff").fetchone()[0]
    assert students >= 160 and staff >= 14
    # every account linked to a record has exactly that record's ID, email and role
    mismatched = conn.execute("""
        SELECT COUNT(*) FROM users u
        LEFT JOIN institutional_students s ON s.student_number = u.student_number
        LEFT JOIN institutional_staff f ON f.staff_id = u.staff_id
        WHERE (u.student_number IS NOT NULL AND (u.role != 'student'
                  OR u.email != s.email OR u.university_id != s.student_number))
           OR (u.staff_id IS NOT NULL AND (u.role != 'staff'
                  OR u.email != f.email OR u.university_id != f.staff_id))""").fetchone()[0]
    assert mismatched == 0
    # every account has a record - the admin too: a member of staff that
    # ADMIN_EMAILS lists
    assert conn.execute("SELECT COUNT(*) FROM users WHERE student_number IS NULL"
                        " AND staff_id IS NULL").fetchone()[0] == 0
    admin = UserRepository(conn).get_by_email("admin@uni.ac.uk")
    assert admin["staff_id"] == "S800000" and is_admin(admin)


def test_the_demo_database_is_internally_consistent(demo):
    conn = demo["conn"]
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    for label, sql in POST_MIGRATION_CHECKS.items():
        assert conn.execute(sql).fetchone()[0] == 0, label
    # the counted no-shows in the views match the events they come from
    for view, role, key in (("student_records", "student", "student_number"),
                            ("staff_records", "staff", "staff_id")):
        wrong = conn.execute(f"""
            SELECT COUNT(*) FROM {view} v WHERE v.no_show_count != (
                SELECT COUNT(*) FROM no_show_events e WHERE e.role = '{role}'
                  AND e.institutional_id = v.{key}
                  AND e.voided_at IS NULL AND e.forgiven_at IS NULL)""").fetchone()[0]
        assert wrong == 0, view


def test_devices_are_four_types_numbered_from_one(demo):
    rows = demo["conn"].execute("""
        SELECT sub_type, COUNT(*), MIN(device_number), MAX(device_number) FROM resources
        WHERE category = 'physical_device' GROUP BY sub_type""").fetchall()
    assert len(rows) == 4        # laptops, cameras, audio kits, phone recording kits
    for sub_type, count, low, high in rows:
        assert 5 <= count <= 12 and low == 1 and high == count, sub_type   # 1..n, no gaps
    unspecified = demo["conn"].execute("SELECT COUNT(*) FROM resources WHERE category ="
                                       " 'physical_device' AND attributes = '{}'").fetchone()[0]
    assert unspecified == 0                                     # every unit has its specs


def test_every_lab_classroom_and_study_room_has_slots(demo):
    missing = demo["conn"].execute("""
        SELECT name FROM resources r WHERE category IN ('lab_classroom', 'study_room')
          AND active = 1 AND NOT EXISTS (SELECT 1 FROM resource_slots s
                                         WHERE s.resource_id = r.resource_id)""").fetchall()
    assert missing == []


# ==================================== identity: registration against the records
def _register(client, conn, role, number, email):
    client.post("/register", data={"role": role, "institutional_id": number, "email": email,
                                   "password": "Long-enough-pass-1", "privacy": "1",
                                   "confirm_password": "Long-enough-pass-1"})
    code = code_from_email(conn, email)
    if code:
        client.post("/register/verify", data={"code": code})
    return conn.execute("SELECT * FROM users WHERE email = ? AND is_guest = 0",
                        (email,)).fetchone()


def test_a_student_on_the_records_can_register(demo):
    user = _register(client_for(demo), demo["conn"], "student", "1000003", "tom.reed@uni.ac.uk")
    assert user is not None and (user["role"], user["student_number"]) == ("student", "1000003")
    assert user["full_name"] == "Tom Reed"                     # from the record


def test_a_member_of_staff_on_the_records_can_register_as_staff(demo):
    user = _register(client_for(demo), demo["conn"], "staff", "S800002",
                     "dr.lena.fox@uni.ac.uk")
    assert user is not None and (user["role"], user["staff_id"]) == ("staff", "S800002")


@pytest.mark.parametrize("role,number,email,why", [
    ("student", "1000003", "priya.shah@uni.ac.uk", "someone else's email"),
    ("staff", "1000003", "tom.reed@uni.ac.uk", "a student claiming to be staff"),
    ("student", "S800002", "dr.lena.fox@uni.ac.uk", "staff claiming to be a student"),
    ("student", "9999999", "tom.reed@uni.ac.uk", "an ID not on the records"),
    ("student", "1000003", "TOM.REED@uni.ac.uk.evil.example", "a look-alike email"),
    ("staff", "S800001", "staff@uni.ac.uk", "already has an account"),
])
def test_registration_refuses_anything_but_an_exact_record(demo, role, number, email, why):
    conn = demo["conn"]
    users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    _register(client_for(demo), conn, role, number, email)
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == users, why


def test_registering_links_the_guest_bookings_already_made(demo):
    conn = demo["conn"]
    guest = conn.execute("SELECT user_id FROM users WHERE student_number = '1000002'"
                         ).fetchone()[0]
    made = conn.execute("SELECT COUNT(*) FROM bookings WHERE user_id = ? AND booked_as_guest = 1",
                        (guest,)).fetchone()[0]
    assert made == 2
    user = _register(client_for(demo), conn, "student", "1000002", "priya.shah@uni.ac.uk")
    assert user["user_id"] == guest and not user["is_guest"]
    client = client_for(demo, "priya.shah@uni.ac.uk", "Long-enough-pass-1")
    assert client.get("/account/").get_data(as_text=True).count("Library Study Room 3") >= 1


# ======================================== identity: guest bookings against the records
def _guest_book(demo, role, number, email, resource, start="10:00", duration="60",
                day=NEXT_WEEK, reason="Individual study"):
    client = client_for(demo)
    conn = demo["conn"]
    before = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    client.get(f"/book?as={role}")
    client.post("/book", data={"date": day.isoformat(), "start": start, "duration": duration,
                               "attendees": "1", "resource_id": rid(conn, resource),
                               "reason": reason, "guest_role": role, "guest_id": number,
                               "email": email, "privacy": "1", "as": role})
    code = code_from_email(conn, email)
    if code:
        client.post("/book/verify", data={"code": code})
    return conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] - before


def _free_hour(demo, resource):
    """An hour next week when the demo room is still free (the seeded demo
    bookings depend on the rules, so no fixed hour is guaranteed free)."""
    room = rid(demo["conn"], resource)
    for hour in range(8, 20):
        start, end = f"{hour:02d}:00", f"{hour + 1:02d}:00"
        if room in [r["resource_id"] for r in demo["service"].find_available(NEXT_WEEK, start,
                                                                              end)]:
            return start, end
    raise AssertionError(f"{resource} has no free hour next week in the demo")


def test_a_student_on_the_records_books_a_study_room_as_a_guest(demo):
    start, _ = _free_hour(demo, "Library Study Room 1")
    assert _guest_book(demo, "student", "1000003", "tom.reed@uni.ac.uk",
                       "Library Study Room 1", start=start) == 1


def test_staff_on_the_records_book_a_lab_slot_as_a_guest(demo):
    assert _guest_book(demo, "staff", "S800002", "dr.lena.fox@uni.ac.uk", "CS Lab 0.03",
                       start="09:00", duration="120", reason="Teaching or workshop") == 1


@pytest.mark.parametrize("role,number,email,resource,why", [
    ("staff", "S800002", "dr.lena.fox@uni.ac.uk", "Library Study Room 1", "staff: no study rooms"),
    ("student", "1000003", "tom.reed@uni.ac.uk", "CS Lab 0.03", "students: no labs"),
    ("staff", "1000003", "tom.reed@uni.ac.uk", "CS Lab 0.03", "a student claiming staff"),
    ("student", "1000003", "priya.shah@uni.ac.uk", "Library Study Room 1", "wrong email"),
    ("student", "1000004", "max.cole@uni.ac.uk", "Library Study Room 1", "restricted record"),
    ("student", "1000001", "student@uni.ac.uk", "Library Study Room 1", "has an account"),
])
def test_guest_bookings_refuse_the_wrong_people(demo, role, number, email, resource, why):
    start, duration = ("09:00", "120") if "Lab" in resource else ("10:00", "60")
    assert _guest_book(demo, role, number, email, resource, start=start,
                       duration=duration) == 0, why


def test_a_suspended_student_cannot_book_any_way(demo):
    conn = demo["conn"]
    record = conn.execute("SELECT student_number, email FROM institutional_students"
                          " WHERE restricted_by = 'no_show_rule'").fetchone()
    assert record is not None                                  # the demo has one
    who = conn.execute("SELECT user_id FROM users WHERE student_number = ?",
                       (record["student_number"],)).fetchone()[0]
    start, end = _free_hour(demo, "Library Study Room 1")
    with pytest.raises(BookingError) as err:
        demo["service"].create(who, BookingRequest(rid(conn, "Library Study Room 1"),
                                                   NEXT_WEEK, start, end,
                                                   "Individual study"))
    assert err.value.code == "BOOKER_RESTRICTED"


# ============================================== the demo accounts and their pages
@pytest.mark.parametrize("account,landing", [(ADMIN, "/admin/bookings"), (STAFF, "/staff/"),
                                             (STUDENT, "/book")])
def test_the_documented_demo_accounts_log_in(demo, account, landing):
    res = demo["app"].test_client().post("/login", data={"email": account[0],
                                                         "password": account[1]})
    assert res.headers["Location"].endswith(landing)


PAGES = {
    None: ["/", "/book", "/book?as=student", "/book?as=staff&category=lab_classroom",
           "/events", "/login", "/register", "/register?as=staff", "/privacy-policy",
           "/terms-of-service"],
    STUDENT: ["/book", "/book?category=study_room&date=2026-11-24&start=10:00&duration=120",
              ("/book?category=physical_device&date=2026-11-24&start=10:00&type_id=8"
               "&return_date=2026-11-27&return_time=16:00"), "/account/", "/events",
              "/account/notifications", "/account/mfa"],
    STAFF: ["/book", "/book?category=lab_classroom&date=2026-11-24&start=09:00&duration=120",
            "/account/", "/staff/", "/staff/events", "/staff/analytics", "/staff/recurring"],
    ADMIN: ["/admin/", "/admin/requests", "/admin/loans", "/admin/bookings",
            "/admin/bookings?category=lab_classroom&status_id=5", "/admin/records",
            "/admin/records?kind=staff", "/admin/resources", "/admin/availability",
            "/admin/appeals", "/admin/users", "/admin/analytics", "/admin/settings",
            "/admin/activity", "/admin/scheduled-checks", "/admin/outbox",
            "/admin/bookings/new", "/admin/records/student/1000001",
            "/admin/analytics/export/utilisation.csv", "/admin/bookings/export.csv"],
}


@pytest.mark.parametrize("account", list(PAGES), ids=["visitor", "student", "staff", "admin"])
def test_every_page_works_on_the_demo_data(demo, account):
    client = client_for(demo, *account) if account else client_for(demo)
    for url in PAGES[account]:
        res = client.get(url)
        assert res.status_code == 200, (url, res.status_code)
    if account == ADMIN:   # every resource's page, every booking page of the first 40
        for (resource,) in demo["conn"].execute("SELECT resource_id FROM resources"):
            assert client.get(f"/admin/resources/{resource}").status_code == 200
        for (booking,) in demo["conn"].execute("SELECT booking_id FROM bookings"
                                               " ORDER BY booking_id DESC LIMIT 40"):
            assert client.get(f"/admin/bookings/{booking}").status_code == 200


# ============================================== role rules on the real resources
def test_who_books_what_on_the_real_resources(demo):
    conn, service = demo["conn"], demo["service"]
    student, staff, admin = (user_id(conn, e) for e in (STUDENT[0], STAFF[0], ADMIN[0]))
    lab, room = rid(conn, "IMC Computer Lab 1"), rid(conn, "Library Study Room 2")

    def problems(who, resource, start="13:00", end="14:00", role="student", **kw):
        return [p.code for p in service.check(who, BookingRequest(
            resource, NEXT_WEEK, start, end, "Coursework or assignment", **kw), role=role)]
    assert "UNAUTHORISED_BOOKING_TYPE" in problems(student, lab, "13:00", "15:00")
    assert "UNAUTHORISED_BOOKING_TYPE" in problems(staff, room, role="staff")
    assert "UNAUTHORISED_BOOKING_TYPE" in problems(admin, room, role=None)
    start, end = free_run(service, lab, NEXT_WEEK, 1, staff, role="staff")   # a 2-hour block
    assert problems(staff, lab, start, end, role="staff") == []
    off_grid = f"{start[:3]}30"
    assert "OUTSIDE_OPENING_HOURS" in problems(staff, lab, off_grid,
                                               f"{int(end[:2]):02d}:30", role="staff")
    free_camera = next(r["resource_id"] for r in service.resources.list(active_only=True)
                       if r["sub_type"] == "Camera" and not service.check(
                           student, BookingRequest(r["resource_id"], NEXT_WEEK, "10:00",
                                                   "16:00", "Other",
                                                   end_date=date(2026, 11, 27))))
    assert problems(student, free_camera, "10:00", "16:00",
                    end_date=date(2026, 11, 27)) == []                         # a 3-day loan


def test_the_demo_student_is_held_to_the_study_room_allowance(demo):
    conn, service = demo["conn"], demo["service"]
    student = user_id(conn, STUDENT[0])
    day = date(2026, 11, 26)
    assert service.study_room_usage(student, day)[0] == 0
    first, second = rid(conn, "Library Study Room 2"), rid(conn, "Library Study Room 3")
    start, end = free_run(service, first, day, 2, student)
    client = client_for(demo, *STUDENT)
    base = {"date": day.isoformat(), "attendees": "1", "reason": "Individual study"}
    client.post("/book", data={**base, "start": start, "duration": "120",
                               "resource_id": first})
    assert service.study_room_usage(student, day)[0] == 120
    later = next(s["start_time"] for s in service.availability.slots(second, day.weekday())
                 if s["start_time"] >= end and not service.bookings.overlapping(
                     second, day.isoformat(), s["start_time"], s["end_time"]))
    res = client.post("/book", data={**base, "start": later, "duration": "60",
                                     "resource_id": second})
    assert "request_extra=" in res.headers["Location"]          # over: offered a request
    held = conn.execute("SELECT COUNT(*) FROM bookings b JOIN resources r USING (resource_id)"
                        " WHERE b.user_id = ? AND b.booking_date = '2026-11-26'"
                        " AND r.category = 'study_room' AND b.status_id = 1",
                        (user_id(conn, STUDENT[0]),)).fetchone()[0]
    assert held == 1


# ============================== every demo scenario can be completed by an admin
def test_an_admin_clears_the_requests_page(demo):
    conn = demo["conn"]
    admin = client_for(demo, *ADMIN)
    html = admin.get("/admin/requests").get_data(as_text=True)
    for heading in ("Extra study-room appointments (1)", "Computer requests (1)",
                    "Device loan extensions (1)", "No-show appeals (1)"):
        assert heading in html, heading
    study = conn.execute("SELECT booking_id FROM bookings WHERE status_id = 5"
                         " AND booking_type = 'standard'").fetchone()[0]
    computer = conn.execute("SELECT booking_id FROM bookings WHERE status_id = 5"
                            " AND booking_type = 'computer_request'").fetchone()[0]
    extension = conn.execute("SELECT extension_id, booking_id FROM loan_extensions"
                             " WHERE status = 'pending'").fetchone()
    appeal = conn.execute("SELECT appeal_id FROM no_show_appeals WHERE status = 'pending'"
                          ).fetchone()[0]
    back = {"back": "/admin/requests"}
    admin.post(f"/admin/loans/{study}/approve", data=back)
    admin.post(f"/admin/loans/{computer}/reject", data={**back, "reason": "Exam week"})
    admin.post(f"/admin/extensions/{extension['extension_id']}/decide",
               data={**back, "decision": "approve"})
    admin.post(f"/admin/appeals/{appeal}/decide",
               data={**back, "decision": "approve", "notes": "Doctor's note seen"})
    repo = BookingRepository(conn)
    assert repo.get(study)["status_id"] == Status.CONFIRMED
    assert repo.get(computer)["status_id"] == Status.REJECTED
    assert conn.execute("SELECT status FROM loan_extensions WHERE extension_id = ?",
                        (extension["extension_id"],)).fetchone()[0] == "approved"
    applicant = conn.execute("SELECT student_number FROM no_show_appeals WHERE appeal_id = ?",
                             (appeal,)).fetchone()[0]
    assert DirectoryRepository(conn).get("student", applicant)["is_restricted"] == 0
    html = admin.get("/admin/requests").get_data(as_text=True)
    assert "Nothing waiting." in html and "No appeals waiting." in html
    kinds = {r[0] for r in conn.execute("SELECT notification_type FROM notification_logs")}
    assert {"request_approved", "request_rejected", "extension_approved",
            "appeal_approved"} <= kinds


def test_staff_host_an_event_from_the_demo_private_booking(demo):
    conn = demo["conn"]
    private = conn.execute("SELECT booking_id FROM bookings WHERE booking_type = 'staff_private'"
                           " AND user_id = ? AND status_id = 1 AND booking_date > ?"
                           " ORDER BY booking_date LIMIT 1",
                           (user_id(conn, STAFF[0]), SEED_DAY.isoformat())).fetchone()[0]
    staff = client_for(demo, *STAFF)
    assert "Host an event" in staff.get("/account/").get_data(as_text=True)
    staff.post(f"/account/bookings/{private}/host-event",
               data={"event_title": "Office hours", "event_capacity": "5"})
    assert BookingRepository(conn).get(private)["booking_type"] == "staff_event"
    student = client_for(demo, *STUDENT)
    assert "Office hours" in student.get("/events").get_data(as_text=True)
    student.post(f"/events/{private}/signup")
    assert conn.execute("SELECT COUNT(*) FROM event_attendees WHERE booking_id = ?"
                        " AND status = 'confirmed'", (private,)).fetchone()[0] == 1


def test_the_demo_open_ended_loan_ends_when_returned(demo):
    conn, service = demo["conn"], demo["service"]
    loan = conn.execute("SELECT booking_id, resource_id FROM bookings"
                        " WHERE end_date = '9999-12-31'").fetchone()
    admin = client_for(demo, *ADMIN)
    assert "Open-ended" in admin.get("/admin/loans").get_data(as_text=True)
    admin.post(f"/admin/loans/{loan['booking_id']}/return")
    returned = BookingRepository(conn).get(loan["booking_id"])
    assert returned["status_id"] == Status.RETURNED and returned["end_date"] == "2026-11-18"
    assert service.check(user_id(conn, STUDENT[0]), BookingRequest(
        loan["resource_id"], NEXT_WEEK, "10:00", "12:00", "Other")) == []


def test_the_scheduled_checks_run_cleanly_on_the_demo_data(demo):
    from booking_system.services.scheduler import run_scheduled_checks
    later = datetime(2026, 12, 10, 8, 0)
    summary = run_scheduled_checks(demo["conn"], lambda: later, trigger="test")
    assert summary["status"] == "ok" and not summary["errors"], summary
    assert demo["conn"].execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_demo_data_stores_every_record_keeping_time_in_utc(demo):
    """Version 12: one timestamp format, UTC 'YYYY-MM-DDTHH:MM:SSZ', in the demo data
    too (seed.py backdates when each booking was made)."""
    from booking_system.db import RECORD_TIMESTAMPS
    conn = demo["conn"]
    for table, columns in RECORD_TIMESTAMPS.items():
        for column in columns:
            odd = conn.execute(
                f"SELECT COUNT(*), MIN({column}) FROM {table} WHERE {column} IS NOT NULL"
                f" AND {column} != 'superseded' AND {column} NOT GLOB"
                " '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'"
            ).fetchone()
            assert odd[0] == 0, (table, column, odd[1])
    made = conn.execute("SELECT MIN(created_at) FROM bookings").fetchone()[0]
    assert made.endswith("Z") and made < "2026-11-18"
