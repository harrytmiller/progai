"""Regression tests for the final review: "Problems with the review" (P1-P5),
the QA report (QA-01 to QA-03) and the screenshot findings. Each test fails on
the code before its fix."""

import re

import pytest

from booking_system.repositories import (
    BookingRepository,
    DirectoryRepository,
    UserRepository,
)
from booking_system.services import BookingRequest
from booking_system.services.events import EventService

from .conftest import THURSDAY


@pytest.fixture
def stu(conn, data):
    DirectoryRepository(conn).add("student", "0000901", "kai@uni.ac.uk", "Kai Lee", "")
    return UserRepository(conn).create("0000901", "Kai Lee", "kai@uni.ac.uk", "",
                                       student_number="0000901", verified_at="x")


def _event(service, data):
    return service.create(data["staff"], BookingRequest(
        data["lab"], THURSDAY, "10:00", "11:00", "Teaching or workshop",
        booking_type="staff_event", event_capacity=5, event_title="Lab intro"))


def _places(conn, event):
    return [r["status"] for r in conn.execute(
        "SELECT status FROM event_attendees WHERE booking_id = ?", (event,))]


# ------------------------------------------------------------------ P1
def test_moving_an_event_to_the_same_slot_keeps_its_sign_ups(client, login, service, conn,
                                                            clock, data, stu):
    event = _event(service, data)
    EventService(conn, clock).register(event, stu)
    login("staff@uni.ac.uk")
    client.post(f"/account/bookings/{event}/change",
                data={"date": THURSDAY.isoformat(), "start": "10:00", "duration": "60"})
    assert _places(conn, event) == ["confirmed"]
    assert BookingRepository(conn).get(event)["sequence"] in (0, None)


def test_moving_an_event_to_a_new_time_still_releases_places(client, login, service, conn,
                                                            clock, data, stu):
    event = _event(service, data)
    EventService(conn, clock).register(event, stu)
    login("staff@uni.ac.uk")
    client.post(f"/account/bookings/{event}/change",
                data={"date": THURSDAY.isoformat(), "start": "14:00", "duration": "60"})
    assert _places(conn, event) == ["cancelled"]


# ------------------------------------------------------------------ P2 / P3
def _book_lab(client, data, **fields):
    return client.post("/book", data={
        "date": THURSDAY.isoformat(), "start": "10:00", "duration": "60", "attendees": "1",
        "category": "lab_classroom", "resource_id": data["lab"],
        "reason": "Teaching or workshop", **fields})


def test_a_private_booking_ignores_a_leftover_event_capacity(client, login, conn, data):
    login("staff@uni.ac.uk")
    _book_lab(client, data, booking_type="", event_capacity="0", event_title="")
    row = conn.execute("SELECT booking_type FROM bookings WHERE resource_id = ?",
                       (data["lab"],)).fetchone()
    assert row and row["booking_type"] == "staff_private"


def test_a_refused_event_keeps_its_title_and_description(client, login, data):
    login("staff@uni.ac.uk")
    res = _book_lab(client, data, booking_type="staff_event", event_capacity="999",
                    event_title="Robotics taster", event_description="Bring a laptop")
    page = client.get(res.location).get_data(as_text=True)
    assert 'value="Robotics taster"' in page and "Bring a laptop</textarea>" in page
    assert re.search(r'value="staff_event"\s+checked', page)


def test_the_results_page_renders_without_a_failed_form(client, login, data):
    login("staff@uni.ac.uk")
    res = client.get(f"/book?date={THURSDAY.isoformat()}&category=lab_classroom&start=10:00"
                     "&duration=60")
    assert res.status_code == 200 and b"Lab 1" in res.data


# ------------------------------------------------------------------ P4
def test_clearing_days_asks_for_confirmation(client, login, data):
    login("admin@uni.ac.uk")
    page = client.get(f"/admin/resources/{data['room']}").get_data(as_text=True)
    button = re.search(r'<button[^>]*value="clear"[^>]*>', page).group(0)
    assert "data-confirm=" in button


# ------------------------------------------------------------------ QA-01
def test_a_guest_switching_role_keeps_a_device_search(client):
    page = client.get("/book?as=student&category=physical_device&date=2026-11-23&start=10:00"
                      "&return_date=2026-11-23&return_time=12:00&choose_device=1"
                      ).get_data(as_text=True)
    link = re.search(r'Booking as a student · <a href="([^"]+)">change</a>', page).group(1)
    link = link.replace("&amp;", "&")
    for part in ("as=staff", "category=physical_device", "date=2026-11-23",
                 "return_time=12:00"):
        assert part in link


def test_a_guest_switching_role_drops_a_category_the_new_role_cannot_book(client):
    page = client.get("/book?as=student&category=study_room&date=2026-11-23"
                      ).get_data(as_text=True)
    link = re.search(r'Booking as a student · <a href="([^"]+)">change</a>', page).group(1)
    assert "category=study_room" not in link and "date=2026-11-23" in link


# ------------------------------------------------------------------ QA-03
def test_reset_page_says_when_recovery_is_unavailable(client):
    page = client.get("/login/forgot").get_data(as_text=True)
    assert "isn't available on this server" in page


# ------------------------------------------------------------------ P5: retention
def test_the_scheduled_command_applies_retention_with_no_web_traffic(app, conn, data):
    from booking_system.repositories import EmailRepository
    conn.execute("UPDATE users SET created_at = '2023-01-01 00:00:00' WHERE user_id = ?",
                 (data["alice"],))
    old = conn.execute("INSERT INTO audit_logs (actor_role, action, target_type, created_at)"
                       " VALUES ('system', 'old_entry', 'settings', '2018-01-01T00:00:00Z')"
                       ).lastrowid
    recent = conn.execute("INSERT INTO audit_logs (actor_role, action, target_type)"
                          " VALUES ('system', 'recent_entry', 'settings')").lastrowid
    failed = EmailRepository(conn).queue("gone@uni.ac.uk", "Subject", "Body")
    conn.execute("UPDATE notification_logs SET status = 'failed',"
                 " created_at = '2020-01-01T00:00:00Z' WHERE log_id = ?", (failed,))
    assert app.config["HOUSEKEEPING_ON_REQUEST"] is False      # nothing runs it from a page
    result = app.test_cli_runner().invoke(args=["housekeeping"])
    assert result.exit_code == 0, result.output
    assert UserRepository(conn).get(data["alice"])["anonymised_at"]
    ids = {r[0] for r in conn.execute("SELECT audit_id FROM audit_logs")}
    assert old not in ids and recent in ids
    assert conn.execute("SELECT 1 FROM notification_logs WHERE log_id = ?",
                        (failed,)).fetchone() is None


def test_recent_audit_records_can_never_be_deleted(conn, data):
    import sqlite3
    conn.execute("INSERT INTO audit_logs (actor_role, action, target_type)"
                 " VALUES ('system', 'recent_entry', 'settings')")
    with pytest.raises(sqlite3.IntegrityError, match="append_only"):
        conn.execute("DELETE FROM audit_logs WHERE action = 'recent_entry'")
    conn.execute("UPDATE settings SET value = '30' WHERE key = 'audit_retention_days'")
    conn.execute("INSERT INTO audit_logs (actor_role, action, target_type, created_at)"
                 " VALUES ('system', 'old_entry', 'settings', '2018-01-01T00:00:00Z')")
    with pytest.raises(sqlite3.IntegrityError, match="append_only"):  # below a year: refused
        conn.execute("DELETE FROM audit_logs WHERE action = 'old_entry'")
    with pytest.raises(sqlite3.IntegrityError, match="append_only"):
        conn.execute("UPDATE audit_logs SET action = 'changed'")


# ------------------------------------------------------- specialist equipment hours
@pytest.mark.parametrize("start,end,ok", [("09:00", "10:00", True), ("15:00", "16:00", True),
                                          ("08:00", "09:00", False), ("15:30", "16:30", False),
                                          ("16:00", "17:00", False)])
def test_specialist_equipment_is_collected_and_dropped_off_in_office_hours(service, data,
                                                                          start, end, ok):
    from booking_system import codes
    request = BookingRequest(data["gpu"], THURSDAY, start, end, "Individual study")
    problems = service.check(data["alice"], request)
    assert (codes.OUTSIDE_OPENING_HOURS not in {p.code for p in problems}) is ok
    free = [r["resource_id"] for r in service.find_available(THURSDAY, start, end)]
    assert (data["gpu"] in free) is ok


# ------------------------------------------------------- screenshot fixes (markup)
def test_my_account_is_split_into_sections(client, login, data):
    login("alice@uni.ac.uk")
    page = client.get("/account/").get_data(as_text=True)
    assert "<title>My account · Campus Resource Booking</title>" in page
    for panel in ('id="bookings"', 'id="settings"'):
        assert f'<div {panel} data-account-panel>' in page
    assert 'href="#bookings"' in page and 'href="#settings"' in page
    assert page.count("<div") == page.count("</div>")


def test_admin_booking_rows_carry_labels_for_phones(client, login, service, data):
    service.create(data["alice"], BookingRequest(data["room"], THURSDAY, "10:00", "11:00",
                                                 "Individual study"))
    login("admin@uni.ac.uk")
    page = client.get("/admin/bookings").get_data(as_text=True)
    assert 'class="data stack-mobile"' in page and 'data-label="Booked by"' in page


def test_home_names_each_device_in_the_equipment_view(client):
    page = client.get("/").get_data(as_text=True)
    for name in ("Camera", "Laptop", "Audio recorder"):
        assert f'aria-label="{name}: book a device"' in page


# ------------------------------------------------------- OWASP pass
def test_health_is_for_monitors_only(app, client):
    import ipaddress
    assert client.get("/healthz").status_code == 200                       # this machine
    away = {"REMOTE_ADDR": "203.0.113.9"}
    res = client.get("/healthz", environ_overrides=away)
    assert res.status_code == 404 and b"scheduled_checks" not in res.data
    app.config["HEALTH_NETWORKS"] = (ipaddress.ip_network("10.0.0.0/8"),)
    assert client.get("/healthz", environ_overrides={"REMOTE_ADDR": "10.1.2.3"}).status_code == 200
    app.config["HEALTH_TOKEN"] = "m" * 40
    assert client.get("/healthz", environ_overrides=away,
                      headers={"Authorization": "Bearer " + "m" * 40}).status_code == 200
    assert client.get("/healthz", environ_overrides=away,
                      headers={"Authorization": "Bearer wrong"}).status_code == 404


def test_too_many_requests_get_a_friendly_429(app, client):
    app.config.update(RATE_LIMIT_REQUESTS=3, RATE_LIMIT_WRITES=2, RATE_LIMIT_WINDOW=60)
    assert [client.get("/").status_code for _ in range(3)] == [200, 200, 200]
    res = client.get("/")
    assert res.status_code == 429 and int(res.headers["Retry-After"]) >= 1
    assert client.get("/", environ_overrides={"REMOTE_ADDR": "192.0.2.50"}).status_code == 200
    assert client.get("/healthz").status_code == 200                      # monitors exempt


def test_form_posts_have_a_lower_limit(app, client):
    app.config.update(RATE_LIMIT_REQUESTS=50, RATE_LIMIT_WRITES=2, RATE_LIMIT_WINDOW=60)
    seen = [client.post("/login", data={"email": "x@uni.ac.uk", "password": "p"}).status_code
            for _ in range(3)]
    assert seen[2] == 429


def test_user_text_cannot_forge_log_lines(app, client, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger="booking")
    client.post("/login", data={"email": "x@uni.ac.uk\nINFO forged entry", "password": "p"})
    messages = [r.getMessage() for r in caplog.records if "Failed login" in r.getMessage()]
    assert messages and all("\n" not in m for m in messages)
    assert any(r"\ninfo forged entry" in m for m in messages)   # written as \n, lower-cased


def test_authenticator_setup_shows_a_qr_code(client, login, conn, data):
    from .conftest import PASSWORD
    login("alice@uni.ac.uk")
    client.post("/account/mfa/start", data={"password": PASSWORD})
    page = client.get("/account/mfa").get_data(as_text=True)
    assert '<figure class="mfa-qr"' in page and "<svg" in page and "<path" in page
    assert UserRepository(conn).get(data["alice"])["mfa_secret"] in page   # typed key kept
