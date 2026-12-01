# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Phase 4, integrity: the races, rollbacks and whole journeys the brief lists
that earlier files don't already cover (see docs/TEST_REPORT.md for the map)."""

from datetime import datetime, timedelta

import pytest

from booking_system.db import Status, transaction
from booking_system.repositories import (
    AttendeeRepository,
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
)
from booking_system.services import BookingError, BookingService
from booking_system.services.appeals import AppealService
from booking_system.services.events import EventService
from booking_system.services.scheduler import run_scheduled_checks

from .conftest import THURSDAY, TODAY
from .test_phase1_concurrency import req, run_together, students  # noqa: F401
from .test_phase1_identity import guest_book
from .test_phase1_pages import as_user, book_form, linked  # noqa: F401


@pytest.fixture
def laptop(conn, data):
    return ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])


@pytest.fixture
def camera(conn, data):
    return ResourceRepository(conn).create("Cam 9", data["types"]["Camera"])


def status(conn, bid):
    return BookingRepository(conn).get(bid)["status_id"]


def no_shows(conn, number="0000301"):
    return DirectoryRepository(conn).get("student", number)["no_show_count"]


# ------------------------------------------------------------------ races
def test_simultaneous_computer_requests_reserve_it_once(db_path, clock, data, students,
                                                        laptop):
    results = run_together(db_path, clock, lambda c, i: BookingService(c, clock).create(
        students[i], req(laptop)), 4)
    assert sum(r[0] == "ok" for r in results) == 1


def test_a_booking_racing_a_closure_never_survives_on_a_closed_day(db_path, conn, clock, data,
                                                                    students):
    def work(c, i):
        service = BookingService(c, clock)
        if i == 0:
            return service.add_closure(THURSDAY, data["room"], "Leak", actor_id=data["admin"],
                                       confirm=True)
        return service.create(students[i], req(data["room"], start=f"{9 + i}:00",
                                               end=f"{10 + i}:00"))
    run_together(db_path, clock, work, 4)
    assert service_closed(conn, data)
    assert conn.execute("SELECT COUNT(*) FROM bookings WHERE resource_id = ? AND status_id = ?",
                        (data["room"], Status.CONFIRMED)).fetchone()[0] == 0


def service_closed(conn, data):
    return BookingService(conn).availability.closure_for(THURSDAY.isoformat(), data["room"])


def test_approval_racing_a_cancellation_ends_one_way(db_path, conn, clock, data, laptop):
    bid = BookingService(conn, clock).create(data["alice"], req(laptop))

    def work(c, i):
        service = BookingService(c, clock)
        if i == 0:
            return service.approve(bid, data["admin"])
        return service.cancel(bid, actor_id=data["alice"])
    results = run_together(db_path, clock, work, 2)
    final = status(conn, bid)
    assert final in (Status.CONFIRMED, Status.CANCELLED)
    if final == Status.CANCELLED:            # cancelled after approval, or approval refused
        assert results[1][0] == "ok"
    transitions = [e for e in BookingService(conn).events.for_booking(bid)
                   if e["action"] in ("status_changed", "cancelled")]
    assert len(transitions) <= 2


def test_a_hold_racing_the_48_hour_release_ends_one_way(db_path, conn, clock, data, camera):
    DirectoryRepository(conn).add("student", "0000777", "z@uni.ac.uk", "Zed", "")
    from booking_system.repositories import UserRepository
    zed = UserRepository(conn).create("0000777", "Zed", "z@uni.ac.uk", "",
                                      student_number="0000777", verified_at="x")
    bid = BookingService(conn, clock).create(zed, req(camera))
    clock.now = datetime(2026, 11, 21, 10, 0)                     # exactly 48 h

    def work(c, i):
        service = BookingService(c, clock)
        if i == 0:
            return service.hold_device(bid, 2, "ill", data["admin"])
        with transaction(c):
            return service.collection_checks()
    run_together(db_path, clock, work, 2)
    booking = BookingRepository(conn).get(bid)
    count = no_shows(conn, "0000777")
    if booking["status_id"] == Status.RELEASED:
        assert booking["hold_until"] is None and count == 1
    else:
        assert booking["status_id"] == Status.CONFIRMED and booking["hold_until"] and count == 0


def test_parallel_scheduled_runs_queue_each_reminder_once(db_path, conn, clock, data):
    BookingService(conn, clock).create(data["alice"], req(data["room"]))
    clock.now = datetime(2026, 11, 18, 12, 0)
    results = run_together(db_path, clock, lambda c, i: run_scheduled_checks(
        c, clock, trigger="test")["status"], 3)
    assert {r[1] for r in results} <= {"ok", "skipped"}
    assert conn.execute("SELECT COUNT(*) FROM notification_logs WHERE notification_type ="
                        " 'reminder'").fetchone()[0] == 1


# ------------------------------------------------------------------ rollbacks
def boom(*args, **kwargs):
    raise RuntimeError("down")


def test_a_failed_auto_release_changes_nothing(service, conn, clock, data, camera, monkeypatch):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 21, 10, 0)
    monkeypatch.setattr(service.notifier, "notify", boom)
    with pytest.raises(RuntimeError), transaction(conn):
        service.collection_checks()
    assert status(conn, bid) == Status.CONFIRMED
    assert conn.execute("SELECT COUNT(*) FROM no_show_events").fetchone()[0] == 0


def test_a_failed_appeal_approval_changes_nothing(conn, clock, data, linked, monkeypatch):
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
    appeal = appeals.submit(linked["lee"], "I was ill all week, letter attached.")
    monkeypatch.setattr(appeals.notifier, "notify", boom)
    with pytest.raises(RuntimeError):
        appeals.decide(appeal, data["admin"], True, "ok")
    assert appeals.appeals.get(appeal)["status"] == "pending"
    record = DirectoryRepository(conn).get("student", "0000301")
    assert (record["no_show_count"], record["is_restricted"]) == (3, 1)


def test_a_failed_return_leaves_the_device_out(service, conn, clock, data, camera,
                                               monkeypatch):
    bid = service.create(data["alice"], req(camera))
    clock.now = datetime(2026, 11, 19, 10, 0)
    service.check_out(bid, data["staff"])
    monkeypatch.setattr(service.events, "add", boom)
    with pytest.raises(RuntimeError):
        service.return_device(bid, data["staff"])
    booking = BookingRepository(conn).get(bid)
    assert booking["status_id"] == Status.CHECKED_OUT and booking["actual_return_at"] is None


def test_a_failed_event_cancellation_keeps_every_place(service, conn, clock, data, students,
                                                       monkeypatch):
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    for s in students[:3]:
        EventService(conn, clock).register(event, s)
    before = conn.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0]
    monkeypatch.setattr(AttendeeRepository, "cancel_all_for_event", boom)
    with pytest.raises(RuntimeError):
        service.cancel(event, actor_id=data["staff"])
    assert status(conn, event) == Status.CONFIRMED
    assert AttendeeRepository(conn).confirmed_count(event) == 3
    assert conn.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0] == before


# ------------------------------------------------------------------ journeys
def test_student_journey(app, conn, clock, data, linked):
    lee = as_user(app, "lee@uni.ac.uk")
    lee.post("/book", data=book_form(data["room"], reason="Individual study", start="10:00"))
    booking = BookingRepository(conn).search(user_id=linked["lee"])[0][0]
    assert booking["status_id"] == Status.CONFIRMED
    assert "Add to Google Calendar" in lee.get("/account/").get_data(as_text=True)
    assert lee.get(f"/account/bookings/{booking['booking_id']}/calendar.ics").status_code == 200
    clock.now = datetime(2026, 11, 19, 9, 50)
    lee.post(f"/book/{booking['booking_id']}/checkin")
    clock.now = datetime(2026, 11, 19, 11, 30)
    run_scheduled_checks(conn, clock, trigger="test")
    assert status(conn, booking["booking_id"]) == Status.COMPLETED


def test_computer_journey(app, conn, clock, data, linked, laptop):
    lee = as_user(app, "lee@uni.ac.uk")
    lee.post("/book", data=book_form(laptop, reason="Coursework or assignment"))
    bid = BookingRepository(conn).search(user_id=linked["lee"])[0][0]["booking_id"]
    assert status(conn, bid) == Status.PENDING_APPROVAL
    assert lee.get(f"/account/bookings/{bid}/calendar.ics").status_code == 404
    admin = as_user(app, "admin@uni.ac.uk")
    admin.post(f"/admin/loans/{bid}/approve")
    assert status(conn, bid) == Status.CONFIRMED
    clock.now = datetime(2026, 11, 19, 14, 0)
    admin.post(f"/admin/loans/{bid}/checkout")
    clock.now = datetime(2026, 11, 19, 14, 45)
    admin.post(f"/admin/loans/{bid}/return")
    booking = BookingRepository(conn).get(bid)
    assert (booking["status_id"], booking["days_late"]) == (Status.RETURNED, 0)
    sent = {r[0] for r in conn.execute("SELECT notification_type FROM notification_logs"
                                       " WHERE booking_id = ?", (bid,))}
    assert {"request_received", "request_approved"} <= sent


def test_restriction_journey(app, conn, clock, data, linked):
    service = BookingService(conn, clock)
    # two no-shows one day and one the next: the no-show rule suspends booking
    for day, start in ((TODAY, "09:00"), (TODAY, "11:00"), (TODAY + timedelta(days=1), "13:00")):
        bid = service.create(linked["lee"], req(data["room"], day=day, start=start,
                                                end=f"{int(start[:2]) + 1:02d}:00"),
                             enforce_policy=False)
        clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
        service.set_status(bid, Status.NO_SHOW)
        clock.now = datetime(2026, 11, 18, 9, 0)
    lee = as_user(app, "lee@uni.ac.uk")
    html = lee.post("/book", data=book_form(data["room2"], reason="Individual study"),
                    follow_redirects=True).get_data(as_text=True)
    assert "booking is suspended" in html
    lee.post("/account/appeal", data={"reason": "I was in hospital that week, sorry."})
    appeal = AppealService(conn, clock).appeals.list("pending")[0]["appeal_id"]
    as_user(app, "admin@uni.ac.uk").post(f"/admin/appeals/{appeal}/decide",
                                         data={"decision": "approve", "notes": "Seen"})
    lee.post("/book", data=book_form(data["room2"], reason="Individual study"))
    assert BookingRepository(conn).search(user_id=linked["lee"],
                                          status_id=Status.CONFIRMED)[1] == 1


def test_closure_journey(app, conn, clock, data, linked):
    bid = BookingService(conn, clock).create(linked["lee"], req(data["room"], start="14:00",
                                                                end="15:00"))
    admin = as_user(app, "admin@uni.ac.uk")
    form = {"closure_date": THURSDAY.isoformat(), "resource_id": data["room"], "reason": "Leak"}
    assert "Confirm" in admin.post("/admin/availability/closures", data=form
                                   ).get_data(as_text=True)
    assert status(conn, bid) == Status.CONFIRMED
    admin.post("/admin/availability/closures", data={**form, "confirm": "1"})
    assert status(conn, bid) == Status.CANCELLED and no_shows(conn) == 0
    lee = as_user(app, "lee@uni.ac.uk")
    assert "closed" in lee.get("/account/notifications").get_data(as_text=True)


def test_staff_event_journey(app, conn, clock, data, linked):
    kim = as_user(app, "kim@uni.ac.uk")
    kim.post("/book", data=book_form(data["lab"], booking_type="staff_event",
                                     event_capacity="10", event_title="Intro to Python"))
    event = BookingRepository(conn).search(user_id=linked["kim"])[0][0]["booking_id"]
    lee = as_user(app, "lee@uni.ac.uk")
    lee.post(f"/events/{event}/signup")
    assert "Lee Park" in kim.get("/staff/events").get_data(as_text=True)
    attendee = AttendeeRepository(conn).get(event, "0000301")["attendee_id"]
    clock.now = datetime(2026, 11, 19, 16, 0)
    kim.post(f"/staff/events/{event}/attendance/{attendee}", data={"attended": "0"})
    assert no_shows(conn) == 1


def test_guest_journey(app, conn, data):
    client = app.test_client()
    res = guest_book(client, conn, {"role": "student", "institutional_id": "7654321",
                                    "email": "gina@uni.ac.uk"}, data["room"])
    booking = BookingRepository(conn).search(text="gina@uni.ac.uk")[0][0]
    assert booking["status_id"] == Status.CONFIRMED and res.status_code in (200, 302)
    page = client.get(f"/booking/{booking['manage_token']}").get_data(as_text=True)
    assert "Download calendar file" in page
    assert client.get(f"/booking/{booking['manage_token']}/calendar.ics").status_code == 200


def test_refused_requests_do_not_change_status(service, conn, data):
    bid = service.create(data["alice"], req(data["room"]))
    with pytest.raises(BookingError):
        service.set_status(bid, Status.RETURNED, data["admin"])
    assert status(conn, bid) == Status.CONFIRMED
