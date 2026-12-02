"""Phase 1, pages and security: the new screens, role checks done on the
server, idempotency over HTTP, and production safety settings."""

import secrets
from datetime import datetime

import pytest

from booking_system import create_app
from booking_system.db import Status
from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    ResourceRepository,
    UserRepository,
)
from booking_system.services import BookingRequest

from .conftest import PASSWORD, PW_HASH, THURSDAY


@pytest.fixture
def linked(conn, data):
    """A verified student (with a password) and a verified member of staff."""
    d, users = DirectoryRepository(conn), UserRepository(conn)
    d.add("student", "0000301", "lee@uni.ac.uk", "Lee Park", "BSc CS")
    d.add("staff", "S000401", "kim@uni.ac.uk", "Kim Ng", "WMG")
    return {"lee": users.create("0000301", "Lee Park", "lee@uni.ac.uk", PW_HASH,
                                student_number="0000301", verified_at="2026-11-01"),
            "kim": users.create("S000401", "Kim Ng", "kim@uni.ac.uk", PW_HASH, role="staff",
                                staff_id="S000401", verified_at="2026-11-01",
                                department_id=data["wmg"])}


def as_user(app, email):
    client = app.test_client()
    assert client.post("/login", data={"email": email, "password": PASSWORD}).status_code == 302
    return client


def book_form(resource_id, **extra):
    return {"date": THURSDAY.isoformat(), "start": "14:00", "duration": "60",
            "attendees": "1", "resource_id": resource_id, "reason": "Teaching or workshop",
            **extra}


# --------------------------------------------------------------- events
def test_staff_create_events_and_students_sign_up(app, conn, data, linked):
    kim = as_user(app, "kim@uni.ac.uk")
    kim.post("/book", data=book_form(data["lab"], booking_type="staff_event",
                                     event_capacity="12", event_title="Intro to Python"))
    event = BookingRepository(conn).search()[0][0]
    assert (event["booking_type"], event["event_capacity"]) == ("staff_event", 12)
    lee = as_user(app, "lee@uni.ac.uk")
    assert "12 of 12" in lee.get("/events").get_data(as_text=True)
    lee.post(f"/events/{event['booking_id']}/signup")
    assert "11 of 12" in lee.get("/events").get_data(as_text=True)
    assert "Lee Park" in kim.get("/staff/events").get_data(as_text=True)
    lee.post(f"/events/{event['booking_id']}/leave")
    assert "12 of 12" in lee.get("/events").get_data(as_text=True)


def test_students_cannot_choose_a_staff_booking_type(app, conn, data, linked):
    lee = as_user(app, "lee@uni.ac.uk")
    res = lee.post("/book", data=book_form(data["lab"], booking_type="staff_private"),
                   follow_redirects=True)
    assert "Only staff" in res.get_data(as_text=True)
    assert BookingRepository(conn).search()[1] == 0


def test_signing_up_needs_a_login(client, conn, data):
    res = client.post("/events/1/signup")
    assert res.status_code == 302 and "/login" in res.headers["Location"]


# ------------------------------------------------------------ loans (admin)
def test_admin_handles_requests_and_loans(app, conn, clock, data, linked):
    laptop = ResourceRepository(conn).create("Laptop 7", data["types"]["Computer"], "IT desk")
    lee = as_user(app, "lee@uni.ac.uk")
    lee.post("/book", data=book_form(laptop, reason="Coursework or assignment"))
    request_row = BookingRepository(conn).search()[0][0]
    assert request_row["status_id"] == Status.PENDING_APPROVAL
    admin = as_user(app, "admin@uni.ac.uk")
    assert "Laptop 7" in admin.get("/admin/loans").get_data(as_text=True)
    admin.post(f"/admin/loans/{request_row['booking_id']}/approve")
    assert BookingRepository(conn).get(request_row["booking_id"])["status_id"] == Status.CONFIRMED
    clock.now = datetime(2026, 11, 19, 14, 0)
    admin.post(f"/admin/loans/{request_row['booking_id']}/checkout")
    admin.post(f"/admin/loans/{request_row['booking_id']}/return")
    assert BookingRepository(conn).get(request_row["booking_id"])["status_id"] == Status.RETURNED


def test_loans_and_appeals_pages_are_admin_only(app, data, linked):
    for email in ("lee@uni.ac.uk", "kim@uni.ac.uk"):
        client = as_user(app, email)
        for path in ("/admin/loans", "/admin/appeals"):
            assert client.get(path).status_code == 403
        assert client.post("/admin/loans/1/approve").status_code == 403


# ---------------------------------------------------------------- appeals
def test_appeal_from_account_and_decision_by_admin(app, conn, clock, data, linked, service):
    bid = service.create(linked["lee"], BookingRequest(data["room"], "2026-11-18", "09:00",
                                                       "10:00", "Other"), enforce_policy=False)
    clock.now = datetime(2026, 11, 18, 11, 0)
    service.set_status(bid, Status.NO_SHOW)
    lee = as_user(app, "lee@uni.ac.uk")
    page = lee.get("/account/").get_data(as_text=True)
    assert "Your university record" in page and "Send appeal" in page
    lee.post("/account/appeal", data={"reason": "I was ill and could not cancel in time."})
    admin = as_user(app, "admin@uni.ac.uk")
    assert "could not cancel" in admin.get("/admin/appeals").get_data(as_text=True)
    appeal_id = conn.execute("SELECT appeal_id FROM no_show_appeals").fetchone()[0]
    admin.post(f"/admin/appeals/{appeal_id}/decide", data={"decision": "approve",
                                                           "notes": "Get well soon"})
    assert DirectoryRepository(conn).get("student", "0000301")["no_show_count"] == 0
    assert "approved" in lee.get("/account/").get_data(as_text=True)


def test_admin_restricts_a_record(app, conn, data, linked):
    admin = as_user(app, "admin@uni.ac.uk")
    admin.post(f"/admin/users/{linked['lee']}/restriction",
               data={"restricted": "1", "reason": "Misuse of the lab"})
    assert DirectoryRepository(conn).get("student", "0000301")["is_restricted"] == 1
    lee = as_user(app, "lee@uni.ac.uk")
    res = lee.post("/book", data=book_form(data["room"], reason="Individual study"),
                   follow_redirects=True)
    assert "restricted" in res.get_data(as_text=True)
    assert BookingRepository(conn).search()[1] == 0


# ------------------------------------------------------ idempotency over HTTP
def test_booking_forms_need_a_valid_one_time_key(app, conn, data):
    alice = as_user(app, "alice@uni.ac.uk")
    for key in ("", "short", "x" * 65, "bad key with spaces!"):
        alice.post("/book", data=book_form(data["room"], reason="Individual study",
                                           form_token=key))
    assert BookingRepository(conn).search()[1] == 0


def test_a_reused_key_with_different_content_is_refused(app, conn, data):
    alice = as_user(app, "alice@uni.ac.uk")
    key = "same-key-1234567890ab"
    alice.post("/book", data=book_form(data["room"], reason="Individual study",
                                       form_token=key))
    res = alice.post("/book", data=book_form(data["room"], reason="Individual study",
                                             start="16:00", form_token=key),
                     follow_redirects=True)
    assert "already used" in res.get_data(as_text=True)
    assert BookingRepository(conn).search()[1] == 1


def test_a_key_cannot_be_replayed_by_someone_else(app, conn, data):
    key = "shared-key-1234567890"
    as_user(app, "alice@uni.ac.uk").post("/book", data=book_form(
        data["room"], reason="Individual study", form_token=key))
    bob = as_user(app, "bob@uni.ac.uk")
    res = bob.post("/book", data=book_form(data["room"], reason="Individual study",
                                           form_token=key), follow_redirects=True)
    assert "already used" in res.get_data(as_text=True)
    rows = BookingRepository(conn).search()[0]
    assert len(rows) == 1 and rows[0]["user_id"] == data["alice"]


# ------------------------------------------------------------ server-side roles
def test_students_cannot_call_staff_or_admin_actions(app, conn, data, linked, service,
                                                     make_request):
    bid = service.create(data["bob"], make_request(data["room"]))
    lee = as_user(app, "lee@uni.ac.uk")
    for path in (f"/staff/bookings/{bid}/attendance", f"/admin/bookings/{bid}/cancel",
                 f"/admin/bookings/{bid}/delete", f"/admin/users/{data['bob']}/role",
                 f"/admin/users/{data['bob']}/restriction"):
        assert lee.post(path, data={"attended": "0", "role": "admin"}).status_code == 403
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED
    assert UserRepository(conn).get(data["bob"])["role"] == "student"


def test_people_cannot_act_on_other_peoples_bookings(app, conn, data, service, make_request):
    bid = service.create(data["bob"], make_request(data["room"]))
    alice = as_user(app, "alice@uni.ac.uk")
    alice.post(f"/book/{bid}/cancel")
    alice.post(f"/book/{bid}/checkin")
    assert alice.get(f"/account/bookings/{bid}/change").status_code == 404
    assert BookingRepository(conn).get(bid)["status_id"] == Status.CONFIRMED


def test_hsts_only_over_https(app, client, db_path, clock):
    assert "Strict-Transport-Security" not in client.get("/").headers
    secure = create_app({"DATABASE": db_path, "TESTING": True, "CLOCK": clock,
                         "SECRET_KEY": "t", "SESSION_COOKIE_SECURE": True,
                         "HOUSEKEEPING_ON_REQUEST": False})
    assert "max-age" in secure.test_client().get("/").headers["Strict-Transport-Security"]


def test_production_refuses_demo_settings(db_path, monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError, match="Unsafe production configuration"):
        create_app({"DATABASE": db_path, "APP_ENV": "production"})


@pytest.mark.parametrize(("name", "value", "message"), [
    ("SECRET_KEY", "short", "SECRET_KEY"),
    ("BASE_URL", "http://bookings.example", "HTTPS"),
    ("DEBUG", True, "FLASK_DEBUG"),
    ("SMTP_SECURE", "none", "SMTP_SECURE"),
    ("RESET_REDIS_URL", "", "RESET_REDIS_URL"),
])
def test_production_rejects_individual_unsafe_settings(db_path, name, value, message):
    config = {"DATABASE": db_path, "APP_ENV": "production", "SECRET_KEY": secrets.token_hex(32),
              "BASE_URL": "https://bookings.example", "SESSION_COOKIE_SECURE": True,
              "MAIL_BACKEND": "smtp", "SMTP_SECURE": "starttls",
              "RESET_REDIS_URL": "rediss://redis.example:6379/0"}
    with pytest.raises(RuntimeError, match=message):
        create_app({**config, name: value})


def test_audit_entries_carry_the_request_id(app, conn, data):
    alice = as_user(app, "alice@uni.ac.uk")
    alice.post("/book", data=book_form(data["room"], reason="Individual study"))
    row = conn.execute("SELECT request_id, actor_role FROM audit_logs"
                       " WHERE action = 'created'").fetchone()
    assert row["request_id"] and len(row["request_id"]) == 8 and row["actor_role"] == "student"


# ------------------------------------------------------------- accountability
def test_admin_actions_are_audited(app, conn, data, linked):
    admin = as_user(app, "admin@uni.ac.uk")
    admin.post(f"/admin/users/{data['bob']}/role", data={"role": "staff"})
    admin.post(f"/admin/users/{data['bob']}/suspend", data={"until": "2026-12-01",
                                                            "reason": "Misuse"})
    admin.post(f"/admin/users/{data['bob']}/no-shows/exempt", data={"exempt": "1"})
    admin.post("/admin/resources/new", data={"name": "Room Z", "type_id": "1", "capacity": "2",
                                             "location": "", "accessible": "1", "active": "1",
                                             "department_id": ""})
    admin.post("/admin/settings", data={"max_advance_days": "10"})
    actions = {r["action"] for r in conn.execute("SELECT action FROM audit_logs")}
    assert {"role_changed", "suspended", "no_show_exemption", "resource_created",
            "settings_changed"} <= actions
    row = conn.execute("SELECT * FROM audit_logs WHERE action = 'role_changed'").fetchone()
    assert '"to": "staff"' in row["metadata"] and row["actor_role"] == "admin"


def test_a_busy_database_gets_a_retry_page_not_a_crash(app, client, monkeypatch):
    import sqlite3

    from booking_system.web import public

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(public, "booking_service", locked)
    res = client.get("/")
    assert res.status_code == 503 and res.headers.get("Retry-After")
    assert "busy" in res.get_data(as_text=True).lower()


def test_admin_books_for_someone_with_a_staff_id(app, conn, data, linked):
    admin = as_user(app, "admin@uni.ac.uk")
    admin.post("/admin/bookings/new", data={
        "university_id": "S000401", "resource_id": data["lab"], "booking_date": "2026-11-19",
        "start_time": "09:00", "end_time": "10:00", "reason": "Other", "attendees": 1})
    rows = BookingRepository(conn).search()[0]
    assert len(rows) == 1 and rows[0]["user_id"] == linked["kim"]


def test_admin_books_a_series_for_a_staff_id(app, conn, data, linked):
    admin = as_user(app, "admin@uni.ac.uk")
    admin.post("/staff/recurring", data={
        "university_id": "S000401", "resource_id": data["lab"], "first_date": "2026-11-19",
        "start_time": "09:00", "end_time": "10:00", "occurrences": "2", "interval_weeks": "1",
        "reason": "Other", "attendees": "1"})
    rows = BookingRepository(conn).search()[0]
    assert len(rows) == 2 and {r["user_id"] for r in rows} == {linked["kim"]}


def test_rate_limits_see_the_real_client_behind_a_trusted_proxy(db_path, clock, data):
    from flask import request as flask_request
    proxied = create_app({"DATABASE": db_path, "TESTING": True, "CLOCK": clock,
                          "SECRET_KEY": "t", "HOUSEKEEPING_ON_REQUEST": False,
                          "TRUST_PROXY_HOPS": 1})
    seen = []
    proxied.before_request(lambda: seen.append(flask_request.remote_addr))
    proxied.test_client().get("/", headers={"X-Forwarded-For": "203.0.113.9"},
                              environ_base={"REMOTE_ADDR": "10.0.0.1"})
    assert seen == ["203.0.113.9"]
    direct = []
    plain = create_app({"DATABASE": db_path, "TESTING": True, "CLOCK": clock,
                        "SECRET_KEY": "t", "HOUSEKEEPING_ON_REQUEST": False})
    plain.before_request(lambda: direct.append(flask_request.remote_addr))
    plain.test_client().get("/", headers={"X-Forwarded-For": "203.0.113.9"},
                            environ_base={"REMOTE_ADDR": "10.0.0.1"})
    assert direct == ["10.0.0.1"]                    # never trusted unless configured
