"""Check-in, no-shows and booking restrictions, status rules, audit trail, housekeeping."""

from datetime import date

import pytest

from booking_system.db import Status
from booking_system.repositories import (
    BookingRepository,
    EventRepository,
    NotificationRepository,
    SettingsRepository,
    UserRepository,
)
from booking_system.services import BookingError, BookingService
from booking_system.services.appeals import AppealService
from booking_system.services.housekeeping import Housekeeping

from .conftest import NOW, THURSDAY, TODAY


def booking_at(conn, data, start, end, day=TODAY, user="alice", resource="room",
               status=Status.CONFIRMED, checked_in=None):
    return BookingRepository(conn).create(data[user], data[resource], day.isoformat(), start, end,
                                          "Individual study", status_id=status,
                                          checked_in_at=checked_in)


# ------------------------------------------------------------------ check-in
def test_check_in_opens_15_minutes_before_and_closes_15_after(service, conn, data, clock):
    bid = booking_at(conn, data, "09:30", "10:30")
    with pytest.raises(BookingError, match="opens at 09:15"):
        service.check_in(bid, actor_id=data["alice"])          # 09:00 is too early
    clock.now = NOW.replace(hour=9, minute=20)
    service.check_in(bid, actor_id=data["alice"])
    assert BookingRepository(conn).get(bid)["checked_in_at"]
    assert [e["action"] for e in EventRepository(conn).for_booking(bid)] == ["checked_in"]


def test_check_in_closes_after_the_grace_period(service, conn, data):
    bid = booking_at(conn, data, "08:30", "10:00")
    with pytest.raises(BookingError, match="closed at 08:45"):
        service.check_in(bid, actor_id=data["alice"])


def test_people_can_only_check_in_to_their_own_booking(service, conn, data):
    bid = booking_at(conn, data, "09:00", "10:00")
    with pytest.raises(BookingError):
        service.check_in(bid, actor_id=data["bob"])


def test_check_in_button_on_account_page(client, login, conn, data):
    bid = booking_at(conn, data, "09:00", "10:00")
    login("alice@uni.ac.uk")
    assert "Check in" in client.get("/account/").get_data(as_text=True)
    res = client.post(f"/book/{bid}/checkin", follow_redirects=True)
    assert "checked in" in res.get_data(as_text=True).lower()


def test_guest_checks_in_from_their_link(client, conn, data):
    bid = booking_at(conn, data, "09:00", "10:00")
    # a guest is always linked to their university record (v12)
    conn.execute("UPDATE users SET is_guest = 1, password_hash = '', student_number = '1111111',"
                 " local_id = NULL, identity_verified_at = '2026-09-01T09:00:00'"
                 " WHERE user_id = ?", (data["alice"],))
    token = BookingRepository(conn).get(bid)["manage_token"]
    client.post(f"/booking/{token}/checkin")
    assert BookingRepository(conn).get(bid)["checked_in_at"]


def test_staff_mark_attendance(service, conn, data):
    conn.execute("UPDATE resources SET department_id = ? WHERE resource_id = ?",
                 (data["wmg"], data["room"]))                      # Sam's department
    came = booking_at(conn, data, "08:00", "08:30")
    missed = booking_at(conn, data, "08:30", "09:00", user="bob")
    service.mark_attendance(came, attended=True, actor_id=data["staff"])
    service.mark_attendance(missed, attended=False, actor_id=data["staff"])
    assert BookingRepository(conn).get(came)["status_id"] == Status.COMPLETED
    assert BookingRepository(conn).get(missed)["status_id"] == Status.NO_SHOW
    future = booking_at(conn, data, "11:00", "12:00")
    with pytest.raises(BookingError, match="hasn't started"):
        service.mark_attendance(future, attended=False, actor_id=data["staff"])


# --------------------------------------------------------------- housekeeping
def test_housekeeping_marks_no_shows_and_completions(conn, data, clock):
    missed = booking_at(conn, data, "08:00", "08:30")
    attended = booking_at(conn, data, "08:00", "08:30", resource="lab",
                          checked_in="2026-11-18T08:01")
    in_progress = booking_at(conn, data, "08:30", "09:30", resource="gpu",
                             checked_in="2026-11-18T08:31")
    not_late_yet = booking_at(conn, data, "08:50", "09:30", user="bob")
    summary = Housekeeping(conn, clock).run()
    statuses = {b: BookingRepository(conn).get(b)["status_id"]
                for b in (missed, attended, in_progress, not_late_yet)}
    assert statuses == {missed: Status.NO_SHOW, attended: Status.COMPLETED,
                        in_progress: Status.CONFIRMED, not_late_yet: Status.CONFIRMED}
    assert summary["no_shows"] == 1 and summary["completed"] == 1
    subjects = [n["subject"] for n in NotificationRepository(conn).for_user(data["alice"])]
    assert any("missed" in s.lower() for s in subjects)


def test_without_check_in_finished_bookings_are_completed(conn, data, clock):
    SettingsRepository(conn).set("checkin_required", False)
    missed = booking_at(conn, data, "08:00", "08:30")
    Housekeeping(conn, clock).run()
    assert BookingRepository(conn).get(missed)["status_id"] == Status.COMPLETED


def test_viewing_admin_bookings_changes_nothing(client, login, conn, data):
    past = booking_at(conn, data, "10:00", "11:00", day=date(2026, 11, 10))
    login("admin@uni.ac.uk")
    client.get("/admin/bookings")
    assert BookingRepository(conn).get(past)["status_id"] == Status.CONFIRMED


def test_reminders_are_sent_once(conn, data, clock):
    booking_at(conn, data, "08:30", "09:30", day=THURSDAY)     # within 24 h
    booking_at(conn, data, "10:00", "11:00", day=THURSDAY)     # 25 h away
    assert Housekeeping(conn, clock).run()["reminders"] == 1
    assert Housekeeping(conn, clock).run()["reminders"] == 0
    assert any("Reminder" in n["subject"]
               for n in NotificationRepository(conn).for_user(data["alice"]))


def test_retention_anonymises_people_inactive_for_two_years(conn, data, clock):
    conn.execute("UPDATE users SET created_at = '2023-01-01 00:00:00' WHERE user_id IN (?, ?)",
                 (data["alice"], data["bob"]))
    booking_at(conn, data, "10:00", "11:00", day=date(2023, 6, 1), status=Status.COMPLETED)
    booking_at(conn, data, "10:00", "11:00", day=date(2026, 11, 2), user="bob",
               status=Status.COMPLETED)
    assert Housekeeping(conn, clock).run()["anonymised"] == 1
    assert UserRepository(conn).get(data["alice"])["anonymised_at"]
    assert UserRepository(conn).get(data["bob"])["anonymised_at"] is None
    assert BookingRepository(conn).search()[1] == 2          # history kept


def test_housekeeping_runs_from_requests_at_most_every_few_minutes(app, conn, data, clock):
    app.config["HOUSEKEEPING_ON_REQUEST"] = True
    missed = booking_at(conn, data, "08:00", "08:30")
    app.test_client().get("/")
    assert BookingRepository(conn).get(missed)["status_id"] == Status.NO_SHOW
    first = SettingsRepository(conn).get("last_housekeeping")
    clock.advance(minutes=1)
    app.test_client().get("/")
    assert SettingsRepository(conn).get("last_housekeeping") == first
    clock.advance(minutes=5)
    app.test_client().get("/")
    assert SettingsRepository(conn).get("last_housekeeping") != first


def test_housekeeping_command(app, data):
    result = app.test_cli_runner().invoke(args=["housekeeping"])
    assert result.exit_code == 0 and "Housekeeping" in result.output


# ------------------------------------------------------- no-show restriction
def add_no_shows(conn, data, days, user="alice", start="10:00", end="11:00"):
    """Past bookings recorded as no-shows the way an admin does it (the service
    records each penalty; a raw status change would not count)."""
    service = BookingService(conn)
    for d in days:
        bid = booking_at(conn, data, start, end, day=d, user=user)
        service.set_status(bid, Status.NO_SHOW)


def test_no_shows_on_two_different_days_suspend_booking(service, conn, data, make_request):
    """The no-show rule: an account without a university record gets the same
    rule, worked out from its own no-shows."""
    add_no_shows(conn, data, [date(2026, 11, 3), date(2026, 11, 4)])
    problems = service.check(data["alice"], make_request(data["room"]))
    assert any("two different days" in p and p.code == "BOOKER_RESTRICTED" for p in problems)


def test_one_no_show_or_several_on_one_day_only_warn(service, conn, data, make_request):
    add_no_shows(conn, data, [date(2026, 11, 3)])
    add_no_shows(conn, data, [date(2026, 11, 3)], start="14:00", end="15:00")
    assert service.check(data["alice"], make_request(data["room"])) == []
    warnings = conn.execute("SELECT body FROM notification_logs WHERE recipient_email ="
                            " 'alice@uni.ac.uk' AND subject = 'You missed a booking'").fetchall()
    assert len(warnings) == 2 and all("Warning" in w[0] for w in warnings)


def test_cancellations_do_not_count(service, conn, data, make_request):
    add_no_shows(conn, data, [date(2026, 11, 2)])
    booking_at(conn, data, "10:00", "11:00", day=date(2026, 11, 4), status=Status.CANCELLED)
    assert service.check(data["alice"], make_request(data["room"])) == []


def test_admin_can_forgive_no_shows_or_exempt_someone(service, conn, data, make_request,
                                                       clock):
    add_no_shows(conn, data, [date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)])
    users = UserRepository(conn)
    users.set_no_show_exempt(data["alice"], True)
    assert service.check(data["alice"], make_request(data["room"])) == []
    users.set_no_show_exempt(data["alice"], False)
    AppealService(conn, clock).forgive_no_shows(data["alice"], data["admin"])
    assert service.check(data["alice"], make_request(data["room"])) == []


def test_admins_cannot_book_around_a_restriction(service, conn, data, make_request):
    """Phase 2: an on-behalf booking follows the person's restrictions too."""
    add_no_shows(conn, data, [date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4)])
    with pytest.raises(BookingError):
        service.create(data["alice"], make_request(data["room"]), enforce_policy=False)


def test_suspended_people_cannot_book(service, conn, data, make_request):
    UserRepository(conn).set_suspension(data["alice"], "2026-12-01", "Misuse of room")
    problems = service.check(data["alice"], make_request(data["room"]))
    assert any("suspended until" in p.lower() for p in problems)


def test_account_page_shows_missed_bookings(client, login, conn, data):
    add_no_shows(conn, data, [date(2026, 11, 2), date(2026, 11, 3)])
    login("alice@uni.ac.uk")
    html = client.get("/account/").get_data(as_text=True)
    assert "2 no-shows</strong> counted, on 2 days" in html
    assert "Booking is suspended" in html


# --------------------------------------------------------------- status rules
def test_future_booking_cannot_be_completed_or_no_show(service, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    for status in (Status.COMPLETED, Status.NO_SHOW):
        with pytest.raises(BookingError, match="hasn't started"):
            service.set_status(bid, status)


def test_past_booking_status_can_be_corrected(service, conn, data):
    bid = booking_at(conn, data, "10:00", "11:00", day=date(2026, 11, 10))
    service.set_status(bid, Status.NO_SHOW)
    service.set_status(bid, Status.COMPLETED)        # an admin correction
    assert BookingRepository(conn).get(bid)["status_id"] == Status.COMPLETED


def test_admin_edit_is_all_or_nothing(client, login, conn, data, service, make_request):
    a = service.create(data["alice"], make_request(data["room"], start="10:00", end="11:00"))
    service.create(data["bob"], make_request(data["room"], start="12:00", end="13:00"))
    login("admin@uni.ac.uk")
    res = client.post(f"/admin/bookings/{a}", data={
        "resource_id": data["room"], "booking_date": THURSDAY.isoformat(),
        "start_time": "12:00", "end_time": "13:00", "reason": "Group project work",
        "attendees": 2, "status_id": Status.CONFIRMED})
    assert "already booked" in res.get_data(as_text=True)
    booking = BookingRepository(conn).get(a)                                 # unchanged
    assert (booking["start_time"], booking["reason"], booking["attendees"]) == \
        ("10:00", "Individual study", 1)


# ---------------------------------------------------------------- audit trail
def test_every_change_is_recorded(service, conn, data, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    service.reschedule(bid, make_request(data["room"], start="12:00", end="13:00"),
                       actor_id=data["admin"])
    service.cancel(bid, actor_id=data["alice"])
    events = EventRepository(conn).for_booking(bid)
    assert [e["action"] for e in events] == ["created", "rescheduled", "cancelled"]
    assert events[0]["actor_id"] == data["alice"] and events[1]["actor_id"] == data["admin"]
    assert "10:00" in events[1]["details"] and "12:00" in events[1]["details"]


def test_deleting_a_booking_leaves_an_audit_record(client, login, conn, data, service,
                                                   make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    login("admin@uni.ac.uk")
    client.post(f"/admin/bookings/{bid}/delete")
    assert BookingRepository(conn).get(bid) is None
    assert EventRepository(conn).for_booking(bid)[-1]["action"] == "deleted"


def test_admin_booking_page_shows_history(client, login, data, service, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    login("admin@uni.ac.uk")
    html = client.get(f"/admin/bookings/{bid}").get_data(as_text=True)
    assert "History" in html and "created" in html.lower()
