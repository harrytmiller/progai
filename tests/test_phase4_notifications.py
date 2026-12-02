"""Phase 4: notification delivery (outbox statuses, HTML + text, the required
types), calendar files and links, and the scheduled checks runner."""

import json
from datetime import datetime, timedelta

import pytest

from booking_system import create_app
from booking_system.calendar import google_calendar_url, ics_for
from booking_system.db import Status
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    EmailRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingRequest
from booking_system.services.appeals import AppealService
from booking_system.services.events import EventService
from booking_system.services.mail import deliver_pending
from booking_system.services.notifications import NOTIFICATION_TYPES
from booking_system.services.scheduler import run_scheduled_checks

from .conftest import THURSDAY, TODAY
from .test_features import FakeSMTP

SMTP = {"MAIL_BACKEND": "smtp", "SMTP_SECURE": "starttls", "SMTP_HOST": "mail", "SMTP_PORT": 25,
        "MAIL_SENDER": "bookings@uni.example"}


def req(resource_id, day=THURSDAY, start="10:00", end="11:00", **kw):
    return BookingRequest(resource_id, day, start, end, kw.pop("reason", "Other"), **kw)


def kinds(conn):
    return {r[0] for r in conn.execute("SELECT DISTINCT notification_type FROM notification_logs")}


@pytest.fixture
def stu(conn, data):
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "BSc")
    return UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                       student_number="0000901", verified_at="x")


# ------------------------------------------------------------------ delivery
def test_a_sent_email_has_its_attempt_time_and_message_id(conn):
    log_id = EmailRepository(conn).queue("x@uni.ac.uk", "Subject", "Body")
    assert deliver_pending(conn, {"MAIL_BACKEND": "console"}) == 1
    row = conn.execute("SELECT * FROM notification_logs WHERE log_id = ?", (log_id,)).fetchone()
    assert row["status"] == "sent" and row["attempted_at"] and row["provider_message_id"]


def test_a_failed_send_waits_for_a_retry_then_gives_up(conn, monkeypatch):
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail = [], True
    log_id = EmailRepository(conn).queue("x@uni.ac.uk", "Subject", "Body")
    deliver_pending(conn, SMTP)
    row = conn.execute("SELECT * FROM notification_logs WHERE log_id = ?", (log_id,)).fetchone()
    assert (row["status"], row["attempts"]) == ("retry_pending", 1)
    for _ in range(EmailRepository.MAX_ATTEMPTS):
        conn.execute("UPDATE notification_logs SET attempted_at ="
                     " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 hours')")   # each retry waits longer
        deliver_pending(conn, SMTP)
    row = conn.execute("SELECT * FROM notification_logs WHERE log_id = ?", (log_id,)).fetchone()
    assert (row["status"], row["attempts"]) == ("failed", EmailRepository.MAX_ATTEMPTS)


def test_an_email_another_worker_is_sending_is_not_sent_twice(conn):
    log_id = EmailRepository(conn).queue("x@uni.ac.uk", "Subject", "Body")
    conn.execute("UPDATE notification_logs SET status = 'processing',"
                 " attempted_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE log_id = ?",
                 (log_id,))
    assert deliver_pending(conn, {"MAIL_BACKEND": "console"}) == 0
    conn.execute("UPDATE notification_logs SET attempted_at ="
                 " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-20 minutes')"
                 " WHERE log_id = ?", (log_id,))                  # the worker died
    assert deliver_pending(conn, {"MAIL_BACKEND": "console"}) == 1


def test_emails_have_escaped_html_and_text_parts(service, conn, data, monkeypatch):
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.fail = [], False
    service.create(data["staff"], req(data["lab"], booking_type="staff_event", event_capacity=5,
                                      event_title="<script>alert(1)</script>"))
    deliver_pending(conn, SMTP)
    message = FakeSMTP.sent[0]
    html = message.get_body(("html",)).get_content()
    text = message.get_body(("plain",)).get_content()
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "Campus Resource Booking" in html and "Reference" in html and "Lab 1" in html
    assert "Lab 1" in text


def test_a_refused_change_queues_no_email(service, conn, data):
    service.create(data["alice"], req(data["room"]))
    before = conn.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0]
    with pytest.raises(Exception):  # noqa: B017 - any refusal
        service.create(data["bob"], req(data["room"]))
    assert conn.execute("SELECT COUNT(*) FROM notification_logs").fetchone()[0] == before


# ------------------------------------------------------------------ types
def test_every_notification_kind_is_catalogued(conn):
    """Each kind the code sends is in NOTIFICATION_TYPES, and each listed one is sent."""
    import ast
    import pathlib
    sent = set()
    for path in pathlib.Path(__file__).parent.parent.joinpath("booking_system").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and node.value in NOTIFICATION_TYPES:
                sent.add(node.value)
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in (
                    "notify", "notify_admins", "email"):
                kind = next((k.value for k in node.keywords if k.arg == "kind"), None)
                assert kind is not None, f"{path.name}:{node.lineno} sends without a kind"
                for value in (kind.body, kind.orelse) if isinstance(kind, ast.IfExp) else (kind,):
                    if isinstance(value, ast.Constant):
                        assert value.value in NOTIFICATION_TYPES, (path.name, value.value)
    dynamic = {f"{p}_{s}" for p in ("register", "guest", "reset") for s in ("code", "notice")}
    dynamic.add("login_code")
    dynamic |= {"appeal_approved", "appeal_rejected"}
    assert set(NOTIFICATION_TYPES) - sent - dynamic == set()


def test_requests_bookings_and_events_notify_each_step(service, conn, clock, data, stu):
    laptop = ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])
    ok = service.create(data["alice"], req(laptop))
    service.approve(ok, data["admin"])
    no = service.create(data["bob"], req(laptop, start="12:00", end="13:00"))
    service.reject(no, data["admin"], "Exam week")
    mine = service.create(stu, req(data["room"]))
    service.reschedule(mine, req(data["room"], start="12:00", end="13:00"), actor_id=stu)
    service.cancel(mine, actor_id=stu)
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    events = EventService(conn, clock)
    events.register(event, stu)
    events.cancel(event, stu)
    events.register(event, stu)
    service.reschedule(event, req(data["lab"], start="14:00", end="15:00"),
                       actor_id=data["staff"])
    expected = {"request_received", "request_approved", "request_rejected", "booking_confirmed",
                "booking_rescheduled", "booking_cancelled", "event_signup",
                "event_signup_cancelled", "event_update"}
    assert expected <= kinds(conn)


def test_appeals_and_closures_notify(service, conn, clock, data, stu):
    for day, start in ((TODAY, "09:00"), (TODAY, "11:00"), (TODAY + timedelta(days=1), "13:00")):
        bid = service.create(stu, req(data["room"], day=day, start=start,
                                      end=f"{int(start[:2]) + 1:02d}:00"), enforce_policy=False)
        clock.now = datetime.combine(day, datetime.min.time()).replace(hour=20)
        service.set_status(bid, Status.NO_SHOW)
        clock.now = datetime(2026, 11, 18, 9, 0)
    appeals = AppealService(conn, clock)
    first = appeals.submit(stu, "I was ill on all three days, sorry.")
    appeals.decide(first, data["admin"], False, "No evidence")
    second = appeals.submit(stu, "Here is the doctor's letter now.")
    appeals.decide(second, data["admin"], True, "Thanks")
    service.create(data["bob"], req(data["room2"]))
    service.add_closure(THURSDAY, data["room2"], "Leak", actor_id=data["admin"], confirm=True)
    assert {"no_show", "restriction_notice", "appeal_submitted", "appeal_rejected", "appeal_approved",
            "resource_closure"} <= kinds(conn)


def test_event_places_get_a_reminder_once(service, conn, clock, data, stu):
    from booking_system.services.housekeeping import Housekeeping
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    EventService(conn, clock).register(event, stu)
    clock.now = datetime(2026, 11, 18, 12, 0)                     # 22 h before
    Housekeeping(conn, clock).run()
    Housekeeping(conn, clock).run()
    assert conn.execute("SELECT COUNT(*) FROM notification_logs WHERE recipient_email ="
                        " 'kai@uni.ac.uk' AND notification_type = 'reminder'").fetchone()[0] == 1


# ------------------------------------------------------------------ calendar
def test_ics_is_rfc5545(service, conn, data):
    bid = service.create(data["alice"], req(data["room"], reason="Group project work"))
    booking = BookingRepository(conn).get(bid)
    body = ics_for(booking, "https://book.uni.example", datetime(2026, 11, 18, 9, 0))
    text = body.decode("utf-8")
    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:")
    assert text.endswith("END:VCALENDAR\r\n") and "\n" not in text.replace("\r\n", "")
    for line in ("BEGIN:VEVENT", "END:VEVENT", "DTSTART:20261119T100000Z",
                 "DTEND:20261119T110000Z", "STATUS:CONFIRMED", "SEQUENCE:0",
                 f"UID:booking-{bid}@book.uni.example", "DTSTAMP:20261118T090000Z"):
        assert line + "\r\n" in text, line
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    service.reschedule(bid, req(data["room"], start="12:00", end="13:00"), actor_id=data["alice"])
    moved = ics_for(BookingRepository(conn).get(bid), "https://book.uni.example",
                    datetime(2026, 11, 18, 9, 0)).decode()
    assert "SEQUENCE:1\r\n" in moved and f"UID:booking-{bid}@book.uni.example" in moved


def test_ics_escapes_and_folds_text(service, conn, data):
    bid = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                            event_capacity=5, event_title="Maths, stats; and R",
                                            event_description="Bring a laptop\n" + "é" * 60))
    text = ics_for(BookingRepository(conn).get(bid), "https://book.uni.example",
                   datetime(2026, 11, 18, 9, 0)).decode("utf-8")
    assert "SUMMARY:Maths\\, stats\\; and R" in text
    assert "Bring a laptop\\n" in text
    assert "\r\n " in text                                       # long line folded


def test_ics_across_the_clock_change_uses_utc(service, conn, data):
    booking = dict(BookingRepository(conn).get(service.create(data["alice"], req(data["room"]))))
    booking.update(booking_date="2026-07-02", end_date="2026-07-02")
    text = ics_for(booking, "https://book.uni.example", datetime(2026, 6, 1)).decode()
    assert "DTSTART:20260702T090000Z" in text                     # 10:00 BST


def test_google_link_is_encoded(service, conn, data):
    booking = BookingRepository(conn).get(service.create(data["alice"], req(data["room"])))
    url = google_calendar_url(booking)
    assert url.startswith("https://calendar.google.com/calendar/render?action=TEMPLATE&text=")
    assert "dates=20261119T100000Z%2F20261119T110000Z" in url and " " not in url


def test_calendar_downloads_are_for_the_booker_only(client, login, service, conn, data):
    bid = service.create(data["alice"], req(data["room"]))
    assert client.get(f"/account/bookings/{bid}/calendar.ics").status_code == 302   # log in
    login("bob@uni.ac.uk")
    assert client.get(f"/account/bookings/{bid}/calendar.ics").status_code == 404
    client.post("/logout")
    login("alice@uni.ac.uk")
    res = client.get(f"/account/bookings/{bid}/calendar.ics")
    assert res.status_code == 200 and res.mimetype == "text/calendar"
    assert b"BEGIN:VEVENT" in res.data
    assert "Add to Google Calendar" in client.get("/account/").get_data(as_text=True)


def test_a_pending_request_has_no_calendar_file(client, login, service, conn, data):
    laptop = ResourceRepository(conn).create("Laptop 9", data["types"]["Computer"])
    bid = service.create(data["alice"], req(laptop))
    login("alice@uni.ac.uk")
    assert client.get(f"/account/bookings/{bid}/calendar.ics").status_code == 404


def test_a_cancelled_booking_file_says_cancelled(client, login, service, conn, data):
    bid = service.create(data["alice"], req(data["room"]))
    service.cancel(bid, actor_id=data["alice"])
    login("alice@uni.ac.uk")
    assert b"STATUS:CANCELLED" in client.get(f"/account/bookings/{bid}/calendar.ics").data


def test_guests_and_attendees_get_their_own_files(client, login, service, conn, clock, data,
                                                   stu):
    bid = service.create(data["alice"], req(data["room"]))
    token = BookingRepository(conn).get(bid)["manage_token"]
    assert client.get(f"/booking/{token}/calendar.ics").status_code == 200
    assert client.get("/booking/not-a-token/calendar.ics").status_code == 404
    event = service.create(data["staff"], req(data["lab"], booking_type="staff_event",
                                              event_capacity=5, event_title="Lab intro"))
    EventService(conn, clock).register(event, stu)
    as_user(client, conn, stu)                  # Kai has no password: signed in directly
    assert client.get(f"/events/{event}/calendar.ics").status_code == 200
    as_user(client, conn, data["bob"])
    assert client.get(f"/events/{event}/calendar.ics").status_code == 404


def as_user(client, conn, user_id):
    with client.session_transaction() as s:
        s["user_id"] = user_id
        s["session_version"] = UserRepository(conn).get(user_id)["session_version"]
        s["mfa_verified"] = True


# ------------------------------------------------------------------ scheduler
def test_a_run_is_recorded_with_its_summary(conn, clock, data):
    summary = run_scheduled_checks(conn, clock, trigger="test")
    assert summary["status"] == "ok"
    for key in ("checks", "bookings_evaluated", "reminders_queued", "devices_released",
                "completed", "restrictions_applied", "errors"):
        assert key in summary, key
    row = conn.execute("SELECT * FROM scheduler_runs").fetchone()
    assert row["status"] == "ok" and row["finished_at"] and json.loads(row["summary"])


def test_a_second_run_while_one_is_running_is_skipped(conn, clock, data):
    conn.execute("INSERT INTO scheduler_runs (trigger, status, started_at) VALUES"
                 " ('cli', 'running', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))")
    assert run_scheduled_checks(conn, clock, trigger="test")["status"] == "skipped"
    conn.execute("UPDATE scheduler_runs SET started_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now',"
                 " '-30 minutes')")                               # crashed long ago
    assert run_scheduled_checks(conn, clock, trigger="test")["status"] == "ok"


def test_a_failing_check_is_recorded(conn, clock, data, monkeypatch):
    from booking_system.services.housekeeping import Housekeeping

    def boom(self):
        raise RuntimeError("disk full")
    monkeypatch.setattr(Housekeeping, "run", boom)
    summary = run_scheduled_checks(conn, clock, trigger="test")
    assert summary["status"] == "failed" and summary["errors"]
    assert conn.execute("SELECT status FROM scheduler_runs").fetchone()[0] == "failed"


def test_admins_can_run_the_checks_now(client, login, conn, data):
    login("bob@uni.ac.uk")
    assert client.post("/admin/scheduled-checks").status_code == 403
    client.post("/logout")
    login("admin@uni.ac.uk")
    html = client.post("/admin/scheduled-checks", follow_redirects=True).get_data(as_text=True)
    assert "Bookings evaluated" in html and "Reminders queued" in html
    assert conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'scheduled_checks_run'"
                        ).fetchone()[0] == 1


def test_environment_names_from_the_brief_are_honoured(monkeypatch, db_path):
    monkeypatch.setenv("APP_BASE_URL", "https://book.uni.example")
    monkeypatch.setenv("SMTP_FROM", "rooms@uni.example")
    monkeypatch.setenv("SMTP_SECURE", "ssl")
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Dublin")
    app = create_app({"DATABASE": db_path, "TESTING": True, "SECRET_KEY": "t"})
    assert (app.config["BASE_URL"], app.config["MAIL_SENDER"], app.config["SMTP_SECURE"],
            app.config["INSTITUTION_TZ"]) == ("https://book.uni.example", "rooms@uni.example",
                                             "ssl", "Europe/Dublin")


def test_reminder_bursts_are_not_sent_after_a_missed_run(service, conn, clock, data):
    from booking_system.services.housekeeping import Housekeeping
    service.create(data["alice"], req(data["room"], day=TODAY, start="10:00", end="11:00"),
                   enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 12, 0) + timedelta(days=3)  # nothing ran meanwhile
    Housekeeping(conn, clock).run()
    assert conn.execute("SELECT COUNT(*) FROM notification_logs WHERE notification_type ="
                        " 'reminder'").fetchone()[0] == 0
