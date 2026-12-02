"""Notifications and email, waiting list, recurring bookings, closures,
per-resource opening hours and duplicate-submit protection."""

from datetime import date

import pytest

from booking_system.db import Status
from booking_system.repositories import (
    AvailabilityRepository,
    BookingRepository,
    EmailRepository,
    NotificationRepository,
    WaitlistRepository,
)
from booking_system.services import BookingError
from booking_system.services.mail import deliver_pending

from .conftest import THURSDAY, latest_email

NEXT_THURSDAYS = [date(2026, 11, 19), date(2026, 11, 26), date(2026, 12, 3), date(2026, 12, 10)]


def book(client, resource_id, start="10:00", duration="60", day=THURSDAY, **extra):
    return client.post("/book", data={"date": day.isoformat(), "start": start,
                                      "duration": duration, "attendees": "1",
                                      "resource_id": resource_id, "reason": "Individual study",
                                      **extra})


# -------------------------------------------------------------- notifications
def test_booking_sends_a_notification_and_an_email(app, client, login, conn, data):
    login("alice@uni.ac.uk")
    app.config["DELIVER_EMAIL_AFTER_REQUEST"] = True
    book(client, data["room"])
    assert NotificationRepository(conn).unread_count(data["alice"]) == 1
    email = latest_email(conn, "alice@uni.ac.uk")
    assert "Booking confirmed" in email["subject"] and "Study Room 1" in email["body"]
    assert email["sent_at"] is not None               # delivered after the request


def test_a_refused_booking_sends_nothing(client, login, conn, data, service, make_request):
    service.create(data["bob"], make_request(data["room"]))
    login("alice@uni.ac.uk")
    before = conn.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0]
    book(client, data["room"])                        # clashes
    assert conn.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0] == before


def test_admin_cancellation_is_notified(client, login, conn, data, service, make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    login("admin@uni.ac.uk")
    client.post(f"/admin/bookings/{bid}/cancel")
    subjects = [n["subject"] for n in NotificationRepository(conn).for_user(data["alice"])]
    assert any("cancelled" in s.lower() for s in subjects)


def test_notifications_page_and_mark_read(client, login, conn, data):
    NotificationRepository(conn).add(data["alice"], "Hello there", "Body text")
    login("alice@uni.ac.uk")
    assert "Notifications (1)" in client.get("/book").get_data(as_text=True)
    assert "Hello there" in client.get("/account/notifications").get_data(as_text=True)
    client.post("/account/notifications/read")
    assert NotificationRepository(conn).unread_count(data["alice"]) == 0


class FakeSMTP:
    sent, fail = [], False

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, *, context):
        assert context.check_hostname and context.verify_mode

    def login(self, user, password):
        pass

    def send_message(self, message):
        if FakeSMTP.fail:
            raise OSError("mail server down")
        FakeSMTP.sent.append(message)


def test_smtp_delivery_and_retry(conn, monkeypatch):
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail = [], True
    emails = EmailRepository(conn)
    eid = emails.queue("x@uni.ac.uk", "Subject", "Body")
    config = {"MAIL_BACKEND": "smtp", "SMTP_SECURE": "starttls", "SMTP_HOST": "mail", "SMTP_PORT": 25,
              "MAIL_SENDER": "bookings@uni.example"}
    assert deliver_pending(conn, config) == 0
    row = conn.execute("SELECT * FROM notification_logs WHERE log_id = ?", (eid,)).fetchone()
    assert row["sent_at"] is None and row["attempts"] == 1 and "down" in row["last_error"]
    FakeSMTP.fail = False
    assert deliver_pending(conn, config) == 0          # not yet: the retry waits 5 minutes
    conn.execute("UPDATE notification_logs SET attempted_at ="
                 " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 hours')")
    assert deliver_pending(conn, config) == 1
    assert FakeSMTP.sent[0]["To"] == "x@uni.ac.uk"


# ---------------------------------------------------------------- waiting list
def test_waitlisted_person_is_booked_when_the_slot_frees_up(client, login, conn, data,
                                                            service, make_request):
    bobs = service.create(data["bob"], make_request(data["room"]))
    login("alice@uni.ac.uk")
    res = client.post("/waitlist", data={"resource_id": data["room"], "date": THURSDAY.isoformat(),
                                         "start": "10:00", "duration": "60",
                                         "reason": "Individual study"}, follow_redirects=True)
    assert "waiting list" in res.get_data(as_text=True)
    service.cancel(bobs, actor_id=data["bob"])
    entry = WaitlistRepository(conn).for_user(data["alice"])[0]
    assert entry["status"] == "booked"
    booking = BookingRepository(conn).get(entry["booking_id"])
    assert booking["user_id"] == data["alice"] and booking["status_id"] == Status.CONFIRMED
    assert any("waiting for" in n["subject"].lower()
               for n in NotificationRepository(conn).for_user(data["alice"]))


def test_waitlist_skips_people_who_are_no_longer_eligible(conn, data, service, make_request):
    bobs = service.create(data["bob"], make_request(data["room"]))
    waitlist = WaitlistRepository(conn)
    service.join_waitlist(data["alice"], make_request(data["room"]))
    service.join_waitlist(data["carol"], make_request(data["room"]))
    service.create(data["alice"], make_request(data["room2"]))    # alice is now busy then
    service.cancel(bobs, actor_id=data["bob"])
    assert waitlist.for_user(data["alice"])[0]["status"] == "waiting"
    assert waitlist.for_user(data["carol"])[0]["status"] == "booked"


def test_cannot_join_waitlist_for_a_free_slot_or_twice(conn, data, service, make_request):
    with pytest.raises(BookingError, match="free"):
        service.join_waitlist(data["alice"], make_request(data["room"]))
    service.create(data["bob"], make_request(data["room"]))
    service.join_waitlist(data["alice"], make_request(data["room"]))
    with pytest.raises(BookingError, match="already on the waiting list"):
        service.join_waitlist(data["alice"], make_request(data["room"]))


def test_leaving_the_waitlist(client, login, conn, data, service, make_request):
    service.create(data["bob"], make_request(data["room"]))
    wid = service.join_waitlist(data["alice"], make_request(data["room"]))
    login("alice@uni.ac.uk")
    client.post(f"/waitlist/{wid}/leave")
    assert WaitlistRepository(conn).get(wid)["status"] == "left"


def test_booking_page_offers_the_waitlist_when_nothing_is_free(client, login, data, service,
                                                               make_request):
    service.create(data["bob"], make_request(data["gpu"]))
    login("alice@uni.ac.uk")
    html = client.get(f"/book?date={THURSDAY}&start=10:00&duration=60&type_id="
                      f"{data['types']['Specialist equipment']}").get_data(as_text=True)
    assert "Join the waiting list" in html


# ------------------------------------------------------------ recurring series
def test_staff_create_a_weekly_series_skipping_clashes(client, login, conn, data, service,
                                                       make_request):
    service.create(data["staff"], make_request(data["lab"], day=NEXT_THURSDAYS[1],
                                               reason="Teaching or workshop"),
                   enforce_policy=False)
    login("staff@uni.ac.uk")
    res = client.post("/staff/recurring", data={
        "resource_id": data["lab"], "first_date": THURSDAY.isoformat(), "start_time": "10:00",
        "end_time": "11:00", "occurrences": 4, "interval_weeks": 1,
        "reason": "Teaching or workshop", "attendees": 3}, follow_redirects=True)
    html = res.get_data(as_text=True)
    assert "3 of 4" in html and "Thu 26 Nov" in html
    rows, _total = BookingRepository(conn).search(user_id=data["staff"])
    series = [r for r in rows if r["series_id"]]          # not the blocking booking
    assert len(series) == 3 and len({r["series_id"] for r in series}) == 1


def test_students_cannot_create_series(client, login, data):
    login("alice@uni.ac.uk")
    assert client.get("/staff/recurring").status_code == 403


def test_cancel_the_rest_of_a_series(conn, data, service):
    result = service.create_series(data["staff"], data["lab"], THURSDAY, "10:00", "11:00",
                                   occurrences=4, interval_weeks=1, reason="Teaching or workshop",
                                   attendees=1, actor_id=data["staff"])
    cancelled = service.cancel_series(result["series_id"], from_date=NEXT_THURSDAYS[2],
                                      actor_id=data["admin"])
    assert cancelled == 2
    rows, _ = BookingRepository(conn).search(series_id=result["series_id"], order="oldest")
    assert [r["status_id"] for r in rows] == [1, 1, 2, 2]


# -------------------------------------------------------------------- closures
def test_closure_can_cancel_and_notify_affected_bookings(client, login, conn, data, service,
                                                         make_request):
    bid = service.create(data["alice"], make_request(data["room"]))
    login("admin@uni.ac.uk")
    res = client.post("/admin/availability/closures", follow_redirects=True, data={
        "closure_date": THURSDAY.isoformat(), "resource_id": data["room"],
        "reason": "Flood", "confirm": "1"})
    assert "1 booking" in res.get_data(as_text=True)
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CANCELLED
    note = NotificationRepository(conn).for_user(data["alice"])[0]
    assert "Flood" in note["body"]


def test_closures_in_the_past_or_duplicated_are_refused(client, login, conn, data):
    login("admin@uni.ac.uk")
    res = client.post("/admin/availability/closures", follow_redirects=True,
                      data={"closure_date": "2020-01-01"})
    assert "past" in res.get_data(as_text=True)
    client.post("/admin/availability/closures", data={"closure_date": "2026-12-02"})
    res = client.post("/admin/availability/closures", follow_redirects=True,
                      data={"closure_date": "2026-12-02"})
    assert "already" in res.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) FROM closures").fetchone()[0] == 1


def test_part_day_closure(service, conn, data, make_request):
    AvailabilityRepository(conn).add_closure(THURSDAY.isoformat(), "Fire drill", data["room"],
                                             "12:00", "14:00")
    assert any("Fire drill" in p for p in
               service.check(data["alice"], make_request(data["room"], start="13:00", end="14:00")))
    assert service.check(data["alice"], make_request(data["room"])) == []
    free = service.find_available(THURSDAY, "13:00", "14:00")
    assert data["room"] not in [r["resource_id"] for r in free]
    slots = {s["start"]: s["free"] for s in service.slots(data["room"], THURSDAY)}
    assert slots["12:30"] is False and slots["14:00"] is True


# ------------------------------------------------------- per-resource opening hours
def test_resource_hours_override_campus_hours(service, conn, data, make_request):
    AvailabilityRepository(conn).set_resource_hours(data["gpu"], THURSDAY.weekday(),
                                                    "10:00", "16:00", False)
    problems = service.check(data["alice"], make_request(data["gpu"], start="09:00", end="10:00"))
    assert any("between 10:00 and 16:00" in p for p in problems)
    assert service.check(data["alice"], make_request(data["room"], start="09:00",
                                                     end="10:00")) == []
    free = service.find_available(THURSDAY, "09:00", "10:00")
    assert data["gpu"] not in [r["resource_id"] for r in free]


def test_admin_sets_resource_hours(client, login, conn, data):
    login("admin@uni.ac.uk")
    form = {f"custom_{d}": "" for d in range(7)}
    form.update({"custom_3": "1", "open_3": "10:00", "close_3": "16:00"})
    client.post(f"/admin/resources/{data['gpu']}/hours", data=form)
    row = AvailabilityRepository(conn).resource_hours_for(data["gpu"], 3)
    assert (row["open_time"], row["close_time"]) == ("10:00", "16:00")


# ----------------------------------------------------------- duplicate submits
def test_double_submit_creates_one_booking(client, login, conn, data):
    login("alice@uni.ac.uk")
    first = book(client, data["room"], form_token="token-123-aaaaaaaaaaa")
    second = book(client, data["room"], form_token="token-123-aaaaaaaaaaa")
    assert BookingRepository(conn).search()[1] == 1
    assert second.headers["Location"] == first.headers["Location"]
    assert "already" in client.get(second.headers["Location"]).get_data(as_text=True)


def test_a_failed_submit_does_not_use_up_the_token(client, login, conn, data, service,
                                                   make_request):
    bobs = service.create(data["bob"], make_request(data["room"]))
    login("alice@uni.ac.uk")
    book(client, data["room"], form_token="token-456-bbbbbbbbbbb")          # refused: clash
    service.cancel(bobs, actor_id=data["bob"])
    book(client, data["room"], form_token="token-456-bbbbbbbbbbb")          # retry works
    assert BookingRepository(conn).search(user_id=data["alice"])[1] == 1
