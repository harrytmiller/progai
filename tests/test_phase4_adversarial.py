# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Independent audit: adversarial requests (directive section 21). Each test
tries to get round a rule from outside, the way an attacker or a confused
client would, and checks the system refuses without changing anything."""

from datetime import datetime, timedelta

import pytest

from booking_system.db import Status
from booking_system.repositories import BookingRepository, ResourceRepository
from booking_system.services import BookingError, BookingService
from booking_system.services.appeals import AppealService

from .conftest import THURSDAY, TODAY
from .test_phase1_concurrency import req, run_together
from .test_phase1_pages import as_user, book_form, linked  # noqa: F401


def bookings(conn):
    return conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]


# ------------------------------------------------------- direct requests
@pytest.mark.parametrize("path", [
    "/admin/bookings/1/hold", "/admin/bookings/1/release", "/admin/loans/1/approve",
    "/admin/loans/1/checkout", "/admin/availability/closures", "/admin/scheduled-checks",
    "/admin/records/student/0000301/restriction", "/admin/resources/1",
    "/admin/appeals/1/decide", "/admin/settings"])
def test_students_and_staff_cannot_post_to_admin_actions(app, data, linked, path):
    for email in ("lee@uni.ac.uk", "kim@uni.ac.uk"):
        assert as_user(app, email).post(path, data={"days": 3, "reason": "x",
                                                    "restricted": "1"}).status_code == 403


def test_a_student_cannot_mark_event_attendance(app, conn, clock, data, linked):
    event = BookingService(conn, clock).create(linked["kim"], req(
        data["lab"], booking_type="staff_event", event_capacity=5, event_title="Lab"))
    res = as_user(app, "lee@uni.ac.uk").post(f"/staff/events/{event}/attendance/1",
                                            data={"attended": "0"})
    assert res.status_code == 403


# ------------------------------------------------------- modified payloads
def test_a_student_cannot_choose_a_staff_booking_type(app, conn, data, linked):
    before = bookings(conn)
    lee = as_user(app, "lee@uni.ac.uk")
    lee.post("/book", data=book_form(data["lab"], booking_type="staff_event",
                                     event_capacity="5", event_title="Mine"))
    lee.post("/book", data=book_form(data["lab"], reason="Individual study"))
    lee.post("/book", data=book_form(data["room"], role="staff", booker_role="staff",
                                     reason="Individual study", start="16:00"))
    assert bookings(conn) == before + 1          # only the study room, as a student
    booking = BookingRepository(conn).search(user_id=linked["lee"])[0][0]
    assert (booking["resource_id"], booking["booker_role"]) == (data["room"], "student")


def test_admins_book_under_staff_rules_so_not_study_rooms(app, conn, data):
    """Admins are staff (ADMIN_EMAILS): a study room is refused to them as to any staff."""
    before = bookings(conn)
    as_user(app, "admin@uni.ac.uk").post("/book", data=book_form(data["room"],
                                                                 reason="Individual study"))
    assert bookings(conn) == before


# ------------------------------------------------------- other people's bookings
def test_another_users_booking_id_gets_nothing(app, conn, clock, data, linked):
    theirs = BookingService(conn, clock).create(data["alice"], req(data["room"]))
    lee = as_user(app, "lee@uni.ac.uk")
    lee.post(f"/book/{theirs}/cancel")
    lee.post(f"/account/bookings/{theirs}/change", data={"date": THURSDAY.isoformat(),
                                                         "start": "12:00", "duration": "60"})
    lee.post(f"/book/{theirs}/checkin")
    assert lee.get(f"/account/bookings/{theirs}/calendar.ics").status_code == 404
    assert lee.get(f"/account/bookings/{theirs}/change").status_code in (302, 404)
    booking = BookingRepository(conn).get(theirs)
    assert (booking["status_id"], booking["start_time"], booking["checked_in_at"]) == \
        (Status.CONFIRMED, "10:00", None)


# ------------------------------------------------------- stale / repeated actions
def test_a_stale_approval_is_refused(conn, clock, data):
    laptop = ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])
    service = BookingService(conn, clock)
    bid = service.create(data["alice"], req(laptop))
    service.approve(bid, data["admin"])
    with pytest.raises(BookingError):                    # approved twice (two tabs)
        service.approve(bid, data["admin"])
    other = service.create(data["bob"], req(laptop, start="12:00", end="13:00"))
    service.cancel(other, actor_id=data["bob"])
    with pytest.raises(BookingError):                    # withdrawn meanwhile
        service.approve(other, data["admin"])
    late = service.create(data["alice"], req(laptop, start="14:00", end="15:00"))
    clock.now = datetime(2026, 11, 19, 16, 0)
    with pytest.raises(BookingError):                    # its time has passed
        service.approve(late, data["admin"])


def test_repeated_appeal_decisions_do_not_flip_the_outcome(conn, clock, data, linked):
    service = BookingService(conn, clock)
    # two no-shows one day and one the next: the no-show rule suspends booking
    for day, start in ((TODAY, "09:00"), (TODAY, "11:00"), (TODAY + timedelta(days=1), "13:00")):
        bid = service.create(linked["lee"], req(data["room"], day=day, start=start,
                                                end=f"{int(start[:2]) + 1:02d}:00"),
                             enforce_policy=False)
        clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
        service.set_status(bid, Status.NO_SHOW)
        clock.now = datetime(2026, 11, 18, 9, 0)
    appeals = AppealService(conn, clock)
    appeal = appeals.submit(linked["lee"], "Please look at these three again.")
    appeals.decide(appeal, data["admin"], True, "ok")
    with pytest.raises(BookingError):
        appeals.decide(appeal, data["admin"], False, "changed my mind")
    assert appeals.appeals.get(appeal)["status"] == "approved"


def test_simultaneous_closures_of_one_resource_add_one(db_path, conn, clock, data):
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).add_closure(
        THURSDAY, data["room"], f"closure {i}", actor_id=data["admin"], confirm=True), 3)
    assert sum(r[0] == "ok" for r in results) == 1
    assert conn.execute("SELECT COUNT(*) FROM closures").fetchone()[0] == 1


# ------------------------------------------------------- malformed input
@pytest.mark.parametrize("field,value", [
    ("date", "2026-02-30"), ("date", "not-a-date"), ("date", "2026-11-19T10:00"),
    ("start", "25:00"), ("start", "10:7"), ("duration", "-60"), ("duration", "abc"),
    ("attendees", "0"), ("attendees", "100000"), ("resource_id", "1 OR 1=1")])
def test_malformed_booking_input_is_refused_cleanly(app, conn, data, linked, field, value):
    before = bookings(conn)
    res = as_user(app, "lee@uni.ac.uk").post(
        "/book", data={**book_form(data["room"], reason="Individual study"), field: value})
    assert res.status_code < 500
    assert bookings(conn) == before


@pytest.mark.parametrize("value", ["-1", "0", "abc", "100000", "31"])
def test_invalid_event_capacity_is_refused(app, conn, data, linked, value):
    before = bookings(conn)
    res = as_user(app, "kim@uni.ac.uk").post("/book", data=book_form(
        data["lab"], booking_type="staff_event", event_capacity=value, event_title="X"))
    assert res.status_code < 500 and bookings(conn) == before


def test_invalid_resource_values_are_refused(app, conn, data):
    admin = as_user(app, "admin@uni.ac.uk")
    for capacity in ("0", "-3", "abc", "100000"):
        res = admin.post(f"/admin/resources/{data['room']}", data={
            "name": "Study Room 1", "type_id": data["types"]["Study room"],
            "capacity": capacity, "active": "1"})
        assert res.status_code < 500
    assert ResourceRepository(conn).get(data["room"])["capacity"] == 4


def test_malformed_admin_filters_never_error(app, data):
    admin = as_user(app, "admin@uni.ac.uk")
    for url in ("/admin/bookings?from=31-12-2026&status_id=99&category=x&mode=';--",
                "/admin/records?kind=robot&registered=maybe&page=-4",
                "/admin/analytics?from=2026-13-01&to=yesterday&category=nope",
                "/admin/appeals?status=<script>"):
        assert admin.get(url).status_code == 200, url


# ------------------------------------------------------- audit regressions
def test_a_device_loan_without_a_stored_due_time_is_still_handled(app, conn, clock, data):
    """D15: the schema allows a device row with no expected_return_at (older or
    hand-made rows); housekeeping, returns and the admin pages must not crash."""
    from booking_system.services.housekeeping import Housekeeping
    camera = ResourceRepository(conn).create("Cam 9", data["types"]["Camera"])
    bid = BookingRepository(conn).create(data["alice"], camera, "2026-11-17", "10:00", "11:00",
                                         "Other", status_id=Status.CHECKED_OUT,
                                         booking_type="device_loan")
    Housekeeping(conn, clock).run()                               # overdue since Tuesday
    assert conn.execute("SELECT COUNT(*) FROM notification_logs WHERE notification_type ="
                        " 'overdue_reminder'").fetchone()[0] == 1
    admin = as_user(app, "admin@uni.ac.uk")
    assert admin.get("/admin/").status_code == 200 and admin.get("/admin/loans").status_code == 200
    BookingService(conn, clock).return_device(bid, data["staff"])
    assert BookingRepository(conn).get(bid)["days_late"] == 0     # 22 h late: 0 whole days


def test_device_reminders_say_collect_not_check_in(conn, clock, data):
    """D14: the upcoming reminder for a device tells people to collect it."""
    from booking_system.services.housekeeping import Housekeeping
    camera = ResourceRepository(conn).create("Cam 9", data["types"]["Camera"])
    BookingService(conn, clock).create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 18, 12, 0)
    Housekeeping(conn, clock).run()
    body = conn.execute("SELECT body FROM notification_logs WHERE notification_type ="
                        " 'reminder'").fetchone()[0]
    assert "Collect it from the desk" in body and "Check in" not in body


def test_old_scheduler_runs_are_cleared(conn, clock, data):
    """D16: a run is recorded every few minutes; old records don't pile up."""
    from booking_system.services.scheduler import run_scheduled_checks
    conn.execute("INSERT INTO scheduler_runs (trigger, started_at, finished_at, status)"
                 " VALUES ('request', '2026-01-01T00:00:00Z', '2026-01-01T00:00:01Z', 'ok')")
    run_scheduled_checks(conn, clock, trigger="test")
    assert conn.execute("SELECT COUNT(*) FROM scheduler_runs WHERE started_at < '2026-02-01'"
                        ).fetchone()[0] == 0


def test_device_units_are_listed_in_number_order(conn, data):
    """D18: units sort by their number (#2 before #10), not by name."""
    repo = ResourceRepository(conn)
    repo.create("Camera unit ten", data["types"]["Camera"], device_number=10)
    repo.create("Camera unit two", data["types"]["Camera"], device_number=2)
    numbers = [r["device_number"] for r in repo.list(type_id=data["types"]["Camera"])]
    assert numbers == sorted(numbers) == [2, 10]


def test_an_event_place_email_never_carries_the_hosts_private_link(conn, clock, data, linked):
    """Final review: attendees got the host booking's manage-token link."""
    from booking_system.services.events import EventService
    event = BookingService(conn, clock).create(linked["kim"], req(
        data["lab"], booking_type="staff_event", event_capacity=5, event_title="Lab"))
    token = BookingRepository(conn).get(event)["manage_token"]
    EventService(conn, clock).register(event, linked["lee"])
    to_lee = conn.execute("SELECT body || IFNULL(html_body, '') FROM notification_logs"
                          " WHERE recipient_email = 'lee@uni.ac.uk'").fetchall()
    assert to_lee and all(token not in row[0] for row in to_lee)
    assert any(f"/events/{event}/calendar.ics" in row[0] for row in to_lee)
    to_kim = conn.execute("SELECT body FROM notification_logs WHERE recipient_email ="
                          " 'kim@uni.ac.uk'").fetchall()
    assert any(token in row[0] for row in to_kim)               # the host's own link


def test_admins_can_create_and_keep_a_multi_day_loan(app, conn, clock, data):
    from booking_system.repositories import SettingsRepository
    SettingsRepository(conn).set("max_loan_days", 7)
    camera = ResourceRepository(conn).create("Cam 9", data["types"]["Camera"])
    admin = as_user(app, "admin@uni.ac.uk")
    form = {"university_id": "1111111", "resource_id": camera, "booking_date": "2026-11-19",
            "end_date": "2026-11-21", "start_time": "10:00", "end_time": "16:00",
            "reason": "Practical / lab work", "attendees": 1}
    admin.post("/admin/bookings/new", data=form)
    loan = BookingRepository(conn).search(resource_id=camera)[0][0]
    assert (loan["end_date"], loan["expected_return_at"]) == ("2026-11-21", "2026-11-21T16:00")
    admin.post(f"/admin/bookings/{loan['booking_id']}",
               data={**form, "reason": "Other", "status_id": Status.CONFIRMED})
    kept = BookingRepository(conn).get(loan["booking_id"])
    assert (kept["end_date"], kept["reason"]) == ("2026-11-21", "Other")
    assert 'name="end_date" value="2026-11-21"' in admin.get(
        f"/admin/bookings/{loan['booking_id']}").get_data(as_text=True)


def test_devices_are_chosen_by_type_then_unit(app, conn, data, linked):
    """3.5: pick the device type, then a unit from a list in #n order."""
    repo = ResourceRepository(conn)
    for n in (10, 2, 1):
        repo.create(f"Camera body {n}", data["types"]["Camera"], device_number=n)
    html = as_user(app, "lee@uni.ac.uk").get(
        f"/book?date={THURSDAY.isoformat()}&start=10:00&duration=60&attendees=1"
        f"&type_id={data['types']['Camera']}").get_data(as_text=True)
    positions = [html.index(f"Camera #{n} ") for n in (1, 2, 10)]
    assert positions == sorted(positions)
    assert "Study Room 1" not in html.split("Camera #1 ")[1]       # only cameras listed


def test_an_account_without_a_record_is_not_told_to_appeal(service, conn, clock, data):
    # two no-shows one day and one the next: the no-show rule suspends booking
    for day, start in ((TODAY, "09:00"), (TODAY, "11:00"), (TODAY + timedelta(days=1), "13:00")):
        bid = service.create(data["alice"], req(data["room"], day=day, start=start,
                                                end=f"{int(start[:2]) + 1:02d}:00"),
                             enforce_policy=False)
        clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
        service.set_status(bid, Status.NO_SHOW)
        clock.now = datetime(2026, 11, 18, 9, 0)
    problems = service.check(data["alice"], req(data["room2"]))
    assert any("Contact the Learning Resources team" in p for p in problems)
    assert not any("appeal" in p for p in problems)
